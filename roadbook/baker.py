"""阶段 A 烘焙器：静态地图 + 物理底座 → 只读 `EdgeBook`（一次烘焙、运行期只读）。

为什么必须预烘焙而不是运行期现算：
1. 运行期是 60Hz 硬实时，任何 A* / 抛体解算都会把帧预算吃掉；
2. 烘焙产物必须可 diff、可复现：同样的 `(静态地图, 物理指纹)` 必须烘出**逐字节等价**的
   `EdgeBook`，否则 replay_v2 无法判断“这条边还是不是当初那条边”；
3. 物理参数一变（`physics_signature` 变化）就必须整本作废重烘（架构 §3.1 的三个触发条件），
   把物理量固化进边参数，是让“换移速/跳跃 %”这件事只在一处生效的唯一办法。

本模块的输入输出：
- 输入：`StaticMap`（平台/梯子/传送门）+ `physics`（已 resolved 的物理底座映射）+ 指纹；
- 输出：`EdgeBook`（目录面 `summary` 给决策层批量扫描、细则面 `specs` 给执行层）。

铁律：
- 零 IO、零时间、零随机：`built_at` 由调用方传入，本模块不读时钟；
- 物理字段缺失/非法一律抛 `BakeError`，**不猜默认值**（猜测值会污染记忆桶）；
- `teleport_dist` 未标定（`None`）时**一条传送边都不生成**，`teleport_edges()` 必为空（M2-4）。
"""

from __future__ import annotations

import math
from dataclasses import replace

from config.timing import DROP_TOTAL_SEC
from core.contracts import (
    EdgeBook,
    EdgeKind,
    EdgePrecondition,
    EdgeSpec,
    EdgeSummary,
    SafeRestSpot,
)
from memory.geom_bucket import (
    ACTION_CLIMB_UP,
    ACTION_JUMP_ACROSS,
    ACTION_JUMP_UP,
    GRID_H_PX,
    GRID_V_PX,
    TRIGGER_X_OFFSET_LIMIT,
    make_geom_key,
    px_bucket,
)
from roadbook import kinematics as K
from roadbook.static_map import Ladder, Platform, StaticMap

# --------------------------------------------------------------------------------------
# 分类阈值（px）：全部是“工程初值”，一旦实测必须同步到这里并写明来源
# --------------------------------------------------------------------------------------

# 同高判定容差：|dy| 不超过它就是“走过去”，与 static_map.platform_at 的默认容差对齐。
WALK_Y_TOLERANCE_PX = 8.0

# 下跳最小落差：低于它的“下方平台”直接从边上走过即可，不生成 drop_down。
DROP_MIN_DY_PX = 8.0

# 落地区间最小宽度：窄于它说明落点窗口已被几何吃光，该边不值得进路书。
MIN_LANDING_PX = 8.0

# 相邻平台“过渡窗口”的半宽（px）：贴边平台的交界处本身宽度为 0，必须给一段行走余量。
WALK_JUNCTION_HALF_PX = 8.0

# 攀爬梯子的水平触发容差：直接借记忆层同一个常量，避免出现第二套数字。
CLIMB_X_TOLERANCE_PX = TRIGGER_X_OFFSET_LIMIT

# 传送门最短距离下限（px）：贴脸的“传送”没有收益，只会把边表撑大。
TELEPORT_MIN_DIST_PX = 32.0

# 传送边的固定超时（秒）：瞬移不产生滞空，只留往返确认的时间。
TELEPORT_TIMEOUT_SEC = 0.5

# --------------------------------------------------------------------------------------
# 超时规划：timeout = 理论时长 * 安全系数 + 固定余量
# --------------------------------------------------------------------------------------

TIMEOUT_SAFETY_FACTOR = 1.5
TIMEOUT_MARGIN_SEC = 0.15

# --------------------------------------------------------------------------------------
# 动态敏感度（0=几乎不受扰动影响，1=扰动即失败）
#
# 这不是“成功率”，而是“执行这条边时如果世界里多了一帧噪声，它有多容易崩”。
# 决策层据此定价：敏感度越高越倾向绕路。数值为工程初值，M3 用实测样本校准。
# --------------------------------------------------------------------------------------

SENSITIVITY_WALK = 0.05
SENSITIVITY_DROP = 0.20
SENSITIVITY_CLIMB = 0.30
SENSITIVITY_JUMP_UP = 0.55
SENSITIVITY_JUMP_ACROSS = 0.70
SENSITIVITY_TELEPORT = 0.10

# --------------------------------------------------------------------------------------
# 前置条件 tag（只放符号名，具体数值放 details）
# --------------------------------------------------------------------------------------

PRECOND_WALK_CLEAR = "walk_clear"
PRECOND_DROP_THROUGH = "drop_through"
PRECOND_LADDER_MOUNT = "ladder_mount"
PRECOND_AIR_FULL_SPEED = "air_full_speed"
PRECOND_TELEPORT_CALIBRATED = "teleport_calibrated"

# 烘焙必需的物理字段：缺任何一项都无法解算边窗口，必须显式报错。
REQUIRED_PHYSICS_KEYS: tuple[str, ...] = (
    "max_speed",
    "jump_speed",
    "gravity",
    "climb_speed",
)


class BakeError(ValueError):
    """烘焙输入非法（物理缺项、指纹为空、几何自相矛盾）。"""


# 单边构造函数产出的临时 id：真正的 `edge_id` 由 `bake_edge_book` 内部的 `add()` 统一赋值
# （只有它知道该 id 是否已被占用），构造函数不参与命名，避免两处各自算 id 而错位。
DRAFT_EDGE_ID = ""


# --------------------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------------------


def _require_positive_physics(physics: dict[str, float]) -> dict[str, float]:
    """校验并取出必需物理字段；缺失或非正一律报错（绝不填默认值）。"""
    values: dict[str, float] = {}
    missing: list[str] = []
    for key in REQUIRED_PHYSICS_KEYS:
        raw = physics.get(key)
        if raw is None:
            missing.append(key)
            continue
        number = float(raw)
        if not math.isfinite(number) or number <= 0:
            raise BakeError(f"物理字段 {key} 必须是正有限数，实际 {raw!r}")
        values[key] = number
    if missing:
        raise BakeError(
            f"烘焙缺少必需物理字段 {missing}：物理未接线时不得烘焙路书"
            "（缺失项禁止用猜测值补齐）"
        )
    return values


def _timeout(theoretical_sec: float, floor_sec: float = 0.0) -> float:
    """按安全系数规划超时，且不得低于该动作的理论最短占用（floor）。"""
    planned = max(0.0, float(theoretical_sec)) * TIMEOUT_SAFETY_FACTOR + TIMEOUT_MARGIN_SEC
    return round(max(planned, float(floor_sec)), 6)


def _platform_span(platform: Platform) -> tuple[float, float]:
    """平台的水平区间。"""
    return platform.x1, platform.x2


def _center(platform: Platform) -> float:
    """平台水平中心（用于几何桶的水平偏移量）。"""
    return (platform.x1 + platform.x2) / 2.0


def _horizontal_gap(a: Platform, b: Platform) -> float:
    """两平台水平间距（有重叠返回 0，负值不出现）。"""
    if b.x1 > a.x2:
        return b.x1 - a.x2
    if a.x1 > b.x2:
        return a.x1 - b.x2
    return 0.0


def _overlap_span(a: Platform, b: Platform) -> tuple[float, float] | None:
    """两平台水平重叠区间；无重叠返回 None。"""
    return K.intersect_span(_platform_span(a), _platform_span(b))


def _details(**kwargs: str) -> tuple[tuple[str, str], ...]:
    """构造 details：键排序保证同输入必得同元组（可做烘焙等值断言）。"""
    return tuple((key, kwargs[key]) for key in sorted(kwargs))


def _geom_walk(width_px: float) -> str:
    """walk 的几何键：记忆层不支持 walk 动作，用本地编码（M3 债务）。"""
    return f"walk|w={px_bucket(width_px, GRID_H_PX)}"


def _geom_drop(drop_px: float) -> str:
    """drop_down 的几何键：本地编码 ``drop_down|dy=<64px 桶>``（M3 债务）。"""
    return f"drop_down|dy={px_bucket(drop_px, GRID_V_PX)}"


def _geom_teleport(dx: float, dy: float) -> str:
    """teleport 的几何键：水平 16px / 垂直 64px 桶。"""
    return (
        f"teleport|dx={px_bucket(dx, GRID_H_PX)}|dy={px_bucket(dy, GRID_V_PX)}"
    )


# --------------------------------------------------------------------------------------
# 单边烘焙：每种 kind 一个构造函数，返回 None 表示该几何不可达（禁止夹取）
# --------------------------------------------------------------------------------------


def _make_edge(
    *,
    edge_id: str,
    kind: EdgeKind,
    src: Platform,
    dst: Platform,
    takeoff_window: tuple[float, float],
    landing_range: tuple[float, float],
    airtime_sec: float,
    timeout_sec: float,
    sensitivity: float,
    geom_key: str,
    precondition: EdgePrecondition,
    can_drop_down: bool,
) -> tuple[EdgeSpec, EdgeSummary]:
    """边细则与目录面的唯一构造点：两者字段必须由同一份局部变量派生，禁止各写一遍。"""
    spec = EdgeSpec(
        edge_id=edge_id,
        kind=kind,
        src_platform=src.platform_id,
        dst_platform=dst.platform_id,
        takeoff_window=takeoff_window,
        precondition=precondition,
        expected_airtime_sec=round(float(airtime_sec), 6),
        landing_range=landing_range,
        timeout_sec=timeout_sec,
        dynamic_sensitivity=sensitivity,
        can_drop_down=can_drop_down,
        geom_key=geom_key,
    )
    summary = EdgeSummary(
        edge_id=edge_id,
        kind=kind,
        src_platform=src.platform_id,
        dst_platform=dst.platform_id,
        geom_key=geom_key,
        dynamic_sensitivity=sensitivity,
        can_drop_down=can_drop_down,
        timeout_sec=timeout_sec,
    )
    return spec, summary


def _bake_walk(
    src: Platform,
    dst: Platform,
    edge_id: str,
    physics: dict[str, float],
) -> tuple[EdgeSpec, EdgeSummary] | None:
    """同高且水平相接：走过去即可（不需要跳）。

    注意“相接”的两种形态：重叠（overlap 非空）与刚好贴边（gap=0，重叠宽度为 0）。
    贴边时窗口宽度为 0，若直接拿重叠区间当窗口，所有相邻平台都会被判不可通行——
    因此统一以“交界点 ± `WALK_JUNCTION_HALF_PX`”作为过渡窗口，再分别裁到两侧平台内。
    """
    if abs(src.y - dst.y) > WALK_Y_TOLERANCE_PX:
        return None
    if _horizontal_gap(src, dst) > 0.0:
        return None
    overlap = _overlap_span(src, dst)
    if overlap is not None:
        junction = (overlap[0] + overlap[1]) / 2.0
    else:
        # 无重叠但间距为 0 ⇒ 贴边，交界点就是相邻端点
        junction = src.x2 if dst.x1 >= src.x2 else src.x1
    band = (junction - WALK_JUNCTION_HALF_PX, junction + WALK_JUNCTION_HALF_PX)
    takeoff = K.intersect_span(_platform_span(src), band)
    landing = K.intersect_span(_platform_span(dst), band)
    if takeoff is None or landing is None:
        return None
    width = K.span_width(takeoff) + K.span_width(landing)
    if width <= 0.0:
        return None
    timeout = _timeout(K.walk_time(width, physics["max_speed"]))
    return _make_edge(
        edge_id=edge_id,
        kind=EdgeKind.WALK,
        src=src,
        dst=dst,
        takeoff_window=takeoff,
        landing_range=landing,
        airtime_sec=0.0,
        timeout_sec=timeout,
        sensitivity=SENSITIVITY_WALK,
        geom_key=_geom_walk(width),
        precondition=EdgePrecondition(
            tag=PRECOND_WALK_CLEAR, details=_details(width=f"{width:.1f}")
        ),
        can_drop_down=False,
    )


def _bake_drop_down(
    src: Platform,
    dst: Platform,
    edge_id: str,
    physics: dict[str, float],
) -> tuple[EdgeSpec, EdgeSummary] | None:
    """目标平台在正下方：下跳三段时序穿过去。

    滞空时长 = 三段动作本身占用的 `DROP_TOTAL_SEC` + 之后自由落体到目标平台的时间；
    自由落体按 `0.5*g*t^2 = drop` 反解，因此 `timeout_sec` 必然 >= `DROP_TOTAL_SEC`（FSM 下限）。
    """
    span = _overlap_span(src, dst)
    if span is None:
        return None
    if K.span_width(span) < MIN_LANDING_PX:
        return None
    drop_px = dst.y - src.y
    if drop_px < DROP_MIN_DY_PX:
        return None
    fall_sec = math.sqrt(2.0 * drop_px / physics["gravity"])
    timeout = _timeout(DROP_TOTAL_SEC + fall_sec, floor_sec=DROP_TOTAL_SEC)
    return _make_edge(
        edge_id=edge_id,
        kind=EdgeKind.DROP_DOWN,
        src=src,
        dst=dst,
        takeoff_window=span,
        landing_range=span,
        airtime_sec=DROP_TOTAL_SEC + fall_sec,
        timeout_sec=timeout,
        sensitivity=SENSITIVITY_DROP,
        geom_key=_geom_drop(drop_px),
        precondition=EdgePrecondition(
            tag=PRECOND_DROP_THROUGH, details=_details(drop=f"{drop_px:.1f}")
        ),
        can_drop_down=True,
    )


def _bake_jump_up(
    src: Platform,
    dst: Platform,
    edge_id: str,
    physics: dict[str, float],
) -> tuple[EdgeSpec, EdgeSummary] | None:
    """目标平台在正上方且水平有重叠：原地起跳爬升。

    起跳窗口 = 源平台 ∩ (目标平台水平区间按“滞空可达距离”双向膨胀)，再两端各收
    `TAKEOFF_MARGIN_PX`；落地区间 = 目标平台 ∩ 由起跳窗口推出的可达落点。
    """
    rise = src.y - dst.y
    if rise <= WALK_Y_TOLERANCE_PX:
        return None
    airtime = K.airtime_for_dy(rise, physics["jump_speed"], physics["gravity"])
    if airtime is None:
        return None
    reach = K.horizontal_reach(airtime, physics["max_speed"])
    window = K.intersect_span(
        _platform_span(src), (dst.x1 - reach, dst.x2 + reach)
    )
    if window is None:
        return None
    shrunk = K.shrink_span(window, K.TAKEOFF_MARGIN_PX)
    if shrunk is None:
        return None
    landing = K.intersect_span(
        _platform_span(dst), (shrunk[0] - reach, shrunk[1] + reach)
    )
    if landing is None or K.span_width(landing) < MIN_LANDING_PX:
        return None
    geom = make_geom_key(
        ACTION_JUMP_UP,
        dx=_center(dst) - _center(src),
        dy=dst.y - src.y,
    )
    return _make_edge(
        edge_id=edge_id,
        kind=EdgeKind.JUMP_UP,
        src=src,
        dst=dst,
        takeoff_window=shrunk,
        landing_range=landing,
        airtime_sec=airtime,
        timeout_sec=_timeout(airtime),
        sensitivity=SENSITIVITY_JUMP_UP,
        geom_key=geom,
        precondition=EdgePrecondition(
            tag=PRECOND_AIR_FULL_SPEED,
            details=_details(air="full_speed", reach=f"{reach:.1f}", rise=f"{rise:.1f}"),
        ),
        can_drop_down=False,
    )


def _bake_jump_across(
    src: Platform,
    dst: Platform,
    edge_id: str,
    physics: dict[str, float],
) -> tuple[EdgeSpec, EdgeSummary] | None:
    """水平有间距：助跑起跳越过去（高差可正可负，统一按抛体解算）。"""
    gap = _horizontal_gap(src, dst)
    if gap <= 0.0:
        return None
    direction = 1.0 if dst.x1 > src.x2 else -1.0
    dy = src.y - dst.y
    airtime = K.airtime_for_dy(dy, physics["jump_speed"], physics["gravity"])
    if airtime is None:
        return None
    reach = K.horizontal_reach(airtime, physics["max_speed"])
    if reach < gap + MIN_LANDING_PX:
        return None
    # 起跳点 x 必须满足 “x + dir*reach 落在目标平台内”
    takeoff_span = (dst.x1 - reach, dst.x2 - reach) if direction > 0 else (dst.x1 + reach, dst.x2 + reach)
    window = K.intersect_span(_platform_span(src), takeoff_span)
    if window is None:
        return None
    shrunk = K.shrink_span(window, K.TAKEOFF_MARGIN_PX)
    if shrunk is None:
        return None
    landing = K.intersect_span(
        _platform_span(dst), K.shift_span(shrunk, direction * reach)
    )
    if landing is None or K.span_width(landing) < MIN_LANDING_PX:
        return None
    geom = make_geom_key(ACTION_JUMP_ACROSS, gap=gap, dy=dst.y - src.y)
    return _make_edge(
        edge_id=edge_id,
        kind=EdgeKind.JUMP_ACROSS,
        src=src,
        dst=dst,
        takeoff_window=shrunk,
        landing_range=landing,
        airtime_sec=airtime,
        timeout_sec=_timeout(airtime),
        sensitivity=SENSITIVITY_JUMP_ACROSS,
        geom_key=geom,
        precondition=EdgePrecondition(
            tag=PRECOND_AIR_FULL_SPEED,
            details=_details(air="full_speed", gap=f"{gap:.1f}", reach=f"{reach:.1f}"),
        ),
        can_drop_down=False,
    )


def _bake_climb_up(
    static_map: StaticMap,
    ladder: Ladder,
    edge_id: str,
    physics: dict[str, float],
) -> tuple[EdgeSpec, EdgeSummary] | None:
    """梯子：从绳底平台上绳、爬到绳顶平台。

    绳底/绳顶各用 `platform_at` 归属，容差与 `world_model` 的平台归属口径一致；
    归属不上（梯子悬空）直接跳过该梯子，不猜最近的平台。
    """
    src = static_map.platform_at(ladder.x, ladder.y_bottom)
    dst = static_map.platform_at(ladder.x, ladder.y_top)
    if src is None or dst is None or src.platform_id == dst.platform_id:
        return None
    height = src.y - dst.y
    if height <= 0.0:
        return None
    airtime = K.climb_time(height, physics["climb_speed"])
    takeoff = K.intersect_span(
        _platform_span(src), (ladder.x - CLIMB_X_TOLERANCE_PX, ladder.x + CLIMB_X_TOLERANCE_PX)
    )
    landing = K.intersect_span(
        _platform_span(dst), (ladder.x - CLIMB_X_TOLERANCE_PX, ladder.x + CLIMB_X_TOLERANCE_PX)
    )
    if takeoff is None or landing is None:
        return None
    geom = make_geom_key(
        ACTION_CLIMB_UP, dx=ladder.x - _center(src), h=height
    )
    return _make_edge(
        edge_id=edge_id,
        kind=EdgeKind.CLIMB_UP,
        src=src,
        dst=dst,
        takeoff_window=takeoff,
        landing_range=landing,
        airtime_sec=airtime,
        timeout_sec=_timeout(airtime),
        sensitivity=SENSITIVITY_CLIMB,
        geom_key=geom,
        precondition=EdgePrecondition(
            tag=PRECOND_LADDER_MOUNT,
            details=_details(height=f"{height:.1f}", ladder=str(ladder.ladder_id)),
        ),
        can_drop_down=False,
    )


def _bake_teleport(
    src: Platform,
    dst: Platform,
    edge_id: str,
    teleport_dist: float,
) -> tuple[EdgeSpec, EdgeSummary] | None:
    """同图传送：只按“直线距离 <= teleport_dist”判定，不做角度猜测。"""
    gap = _horizontal_gap(src, dst)
    dy = dst.y - src.y
    distance = math.hypot(gap, dy)
    if distance < TELEPORT_MIN_DIST_PX or distance > teleport_dist:
        return None
    return _make_edge(
        edge_id=edge_id,
        kind=EdgeKind.TELEPORT,
        src=src,
        dst=dst,
        takeoff_window=_platform_span(src),
        landing_range=_platform_span(dst),
        airtime_sec=0.0,
        timeout_sec=TELEPORT_TIMEOUT_SEC,
        sensitivity=SENSITIVITY_TELEPORT,
        geom_key=_geom_teleport(_center(dst) - _center(src), dy),
        precondition=EdgePrecondition(
            tag=PRECOND_TELEPORT_CALIBRATED,
            details=_details(dist=f"{distance:.1f}", teleport_dist=f"{teleport_dist:.1f}"),
        ),
        can_drop_down=False,
    )


# --------------------------------------------------------------------------------------
# 安全休息点
# --------------------------------------------------------------------------------------

# 风险边：需要离地或瞬移，站上去“想出就能出”的前提不成立。
RISKY_EDGE_KINDS = frozenset(
    {EdgeKind.JUMP_UP, EdgeKind.JUMP_ACROSS, EdgeKind.DROP_DOWN, EdgeKind.TELEPORT}
)

# 可安全离开的边：走或爬，随时能反悔回到原平台。
SAFE_EXIT_KINDS = frozenset({EdgeKind.WALK, EdgeKind.CLIMB_UP})


def _bake_safe_rest_spots(
    static_map: StaticMap, summary: tuple[EdgeSummary, ...]
) -> tuple[SafeRestSpot, ...]:
    """挑安全休息点：可达 + 至少一条“走/爬”出边 + 没有任何离地出边。

    三个条件缺一不可：
    - 可达（有入边）：否则休息点是自己走不到的孤岛；
    - 至少一条 `walk` / `climb_up` 出边：死胡同（只能下跳下去，回不来）不是休息点，
      把角色哄到陷阱里比不休息更糟；
    - 没有任何 `jump*` / `drop_down` / `teleport` 出边：站在这里“想停就能停”。

    若没有任何平台满足，退化为“风险出边最少的可达平台”（并列取 id 最小），
    保证精力状态机永远有地方可去——没有休息点会导致精力耗竭后原地抽搐。
    """
    out_kinds: dict[int, list[EdgeKind | str]] = {}
    in_degree: dict[int, int] = {}
    for edge in summary:
        out_kinds.setdefault(edge.src_platform, []).append(edge.kind)
        in_degree[edge.dst_platform] = in_degree.get(edge.dst_platform, 0) + 1

    def risky_count(platform_id: int) -> int:
        return sum(1 for kind in out_kinds.get(platform_id, ()) if kind in RISKY_EDGE_KINDS)

    def has_safe_exit(platform_id: int) -> bool:
        return any(kind in SAFE_EXIT_KINDS for kind in out_kinds.get(platform_id, ()))

    candidates = [
        platform
        for platform in static_map.platforms_sorted
        if in_degree.get(platform.platform_id, 0) > 0
        and has_safe_exit(platform.platform_id)
        and risky_count(platform.platform_id) == 0
    ]
    if not candidates:
        reachable = [
            platform
            for platform in static_map.platforms_sorted
            if in_degree.get(platform.platform_id, 0) > 0
        ]
        if reachable:
            fewest = min(risky_count(p.platform_id) for p in reachable)
            candidates = [
                p for p in reachable if risky_count(p.platform_id) == fewest
            ][:1]

    return tuple(
        SafeRestSpot(
            platform_id=platform.platform_id,
            x=_center(platform),
            y=platform.y,
            kind="rest",
        )
        for platform in sorted(candidates, key=lambda p: p.platform_id)
    )


# --------------------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------------------


def bake_edge_book(
    static_map: StaticMap,
    *,
    physics: dict[str, float],
    physics_signature: str,
    built_at: float = 0.0,
) -> EdgeBook:
    """烘焙只读路书。

    参数约定：
    - `physics`：`config.physics_resolver.resolve_physics().values`（已合入 UI 百分比）；
    - `physics_signature`：与 `physics` 同源的指纹，必须非空（空指纹无法做记忆隔离）；
    - `built_at`：由调用方给（本模块零时间），仅用于产物审计。

    边生成顺序固定：`walk → drop_down → jump_up → jump_across`（按平台对字典序遍历），
    再 `climb_up`（按梯子 id），最后 `teleport`（按平台对）。顺序固定是“同输入同产物”的前提。
    """
    signature = (physics_signature or "").strip()
    if not signature:
        raise BakeError("physics_signature 不得为空：空指纹的路书无法与记忆桶对齐")
    if "|" in signature:
        raise BakeError("physics_signature 不得包含 '|'（桶键分隔符），否则无法无损拆分")
    values = _require_positive_physics(dict(physics))

    teleport_raw = physics.get("teleport_dist")
    teleport_dist = float(teleport_raw) if teleport_raw is not None else None
    if teleport_dist is not None and (not math.isfinite(teleport_dist) or teleport_dist <= 0):
        raise BakeError(f"teleport_dist 必须是正有限数或 None，实际 {teleport_raw!r}")

    specs: dict[str, EdgeSpec] = {}
    summary: list[EdgeSummary] = []
    used_ids: set[str] = set()

    def add(spec_pair: tuple[EdgeSpec, EdgeSummary] | None, base_id: str) -> None:
        """登记一条边；同 id 冲突时按 `#2`、`#3` 递增，保证 id 稳定可复现。

        `edge_id` 是细则面与目录面的公共键，必须由这一处统一赋值，两张表不允许各写一遍。
        """
        if spec_pair is None:
            return
        spec, item = spec_pair
        edge_id = base_id
        suffix = 2
        while edge_id in used_ids:
            edge_id = f"{base_id}#{suffix}"
            suffix += 1
        used_ids.add(edge_id)
        specs[edge_id] = replace(spec, edge_id=edge_id)
        summary.append(replace(item, edge_id=edge_id))

    platforms = static_map.platforms_sorted
    for src in platforms:
        for dst in platforms:
            if src.platform_id == dst.platform_id:
                continue
            dy = src.y - dst.y
            overlap = _overlap_span(src, dst)
            gap = _horizontal_gap(src, dst)
            tag = f"-{src.platform_id}p-{dst.platform_id}p"

            if abs(dy) <= WALK_Y_TOLERANCE_PX and gap <= 0.0 and overlap is not None:
                add(_bake_walk(src, dst, DRAFT_EDGE_ID, values), f"walk{tag}")
            elif dy <= -DROP_MIN_DY_PX and overlap is not None:
                add(_bake_drop_down(src, dst, DRAFT_EDGE_ID, values), f"drop{tag}")
            elif dy > WALK_Y_TOLERANCE_PX and overlap is not None:
                add(_bake_jump_up(src, dst, DRAFT_EDGE_ID, values), f"jumpup{tag}")
            else:
                add(_bake_jump_across(src, dst, DRAFT_EDGE_ID, values), f"jumpacross{tag}")

    for ladder in sorted(static_map.ladders, key=lambda item: item.ladder_id):
        add(
            _bake_climb_up(static_map, ladder, DRAFT_EDGE_ID, values),
            f"climb-l{ladder.ladder_id}",
        )

    if teleport_dist is not None:
        for src in platforms:
            for dst in platforms:
                if src.platform_id == dst.platform_id:
                    continue
                add(
                    _bake_teleport(src, dst, DRAFT_EDGE_ID, teleport_dist),
                    f"teleport-{src.platform_id}p-{dst.platform_id}p",
                )

    frozen_summary = tuple(summary)
    return EdgeBook(
        map_id=static_map.map_id,
        physics_signature=signature,
        summary=frozen_summary,
        specs=specs,
        safe_rest_spots=_bake_safe_rest_spots(static_map, frozen_summary),
        built_at=float(built_at),
    )


__all__ = [
    "BakeError",
    "REQUIRED_PHYSICS_KEYS",
    "WALK_Y_TOLERANCE_PX",
    "WALK_JUNCTION_HALF_PX",
    "DROP_MIN_DY_PX",
    "MIN_LANDING_PX",
    "CLIMB_X_TOLERANCE_PX",
    "TELEPORT_MIN_DIST_PX",
    "TELEPORT_TIMEOUT_SEC",
    "TIMEOUT_SAFETY_FACTOR",
    "TIMEOUT_MARGIN_SEC",
    "PRECOND_WALK_CLEAR",
    "PRECOND_DROP_THROUGH",
    "PRECOND_LADDER_MOUNT",
    "PRECOND_AIR_FULL_SPEED",
    "PRECOND_TELEPORT_CALIBRATED",
    "SENSITIVITY_WALK",
    "SENSITIVITY_DROP",
    "SENSITIVITY_CLIMB",
    "SENSITIVITY_JUMP_UP",
    "SENSITIVITY_JUMP_ACROSS",
    "SENSITIVITY_TELEPORT",
    "RISKY_EDGE_KINDS",
    "SAFE_EXIT_KINDS",
    "DRAFT_EDGE_ID",
    "bake_edge_book",
]
