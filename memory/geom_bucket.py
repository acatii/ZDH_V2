"""几何桶：跨图通用的几何抽象键（纯函数、零写盘、零预置历史数值）。

为什么要它：同一个“跳跃 128px 上台阶”在几十张图里长得一样，但世界坐标完全不同。
把动作几何量化成桶，再叠加 ``physics_signature``，就能让经验跨图复用、又不会在
物理参数变化后串味。

编码约定（一旦发布不得随意更改，历史桶全靠它对齐）：
    climb_up     →  climb_up|dx=<16px 桶>|edge=<safe|mid|tight|off_near|off_far|unk>|h=<64px 桶>
    jump_up      →  jump_up|dx=<16px 桶>|dy=<64px 桶>
    jump_across  →  jump_across|gap=<16px 桶>|dy=<64px 桶>

粒度规则：水平量（dx / gap）按 16px 对齐桶下界，垂直量（dy / h）按 64px 对齐桶下界。
向下取整（floor）而非四舍五入，保证桶边界永不因符号翻转而漂移。
"""

from __future__ import annotations

import math

# 样本数门槛：低于该值的桶不参与参数下发（只记录、不决策）。
BUCKET_MIN_SAMPLES = 3

# 桶内在线更新的 EMA 系数（由 consolidator 使用，运行期不写盘）。
BUCKET_EMA_ALPHA = 0.3

# 起跳触发点允许的世界坐标水平偏移上限（px），超过视为该边不可安全起跳。
TRIGGER_X_OFFSET_LIMIT = 48.0

# 松手提前量上限（px），用于把“按键释放点”折算成几何量。
RELEASE_LEAD_LIMIT = 32.0

# 网格粒度
GRID_H_PX = 16.0
GRID_V_PX = 64.0

# climb_up 的偏移分级阈值（由上面两个限值派生，避免第二套数字）
EDGE_SAFE_MAX_PX = RELEASE_LEAD_LIMIT / 2.0  # 16px 内：理想触发点
EDGE_MID_MAX_PX = RELEASE_LEAD_LIMIT  # 32px 内：需微调
EDGE_TIGHT_MAX_PX = TRIGGER_X_OFFSET_LIMIT  # 48px 内：窗口开始收紧
EDGE_OFF_NEAR_MAX_PX = TRIGGER_X_OFFSET_LIMIT * 2.0  # 96px 内：已明显偏移

ACTION_CLIMB_UP = "climb_up"
ACTION_JUMP_UP = "jump_up"
ACTION_JUMP_ACROSS = "jump_across"

SUPPORTED_ACTIONS: tuple[str, ...] = (ACTION_CLIMB_UP, ACTION_JUMP_UP, ACTION_JUMP_ACROSS)

EDGE_SAFE = "safe"
EDGE_MID = "mid"
EDGE_TIGHT = "tight"
EDGE_OFF_NEAR = "off_near"
EDGE_OFF_FAR = "off_far"
EDGE_UNKNOWN = "unk"

EDGE_LABELS: tuple[str, ...] = (EDGE_OFF_FAR, EDGE_OFF_NEAR, EDGE_TIGHT, EDGE_MID, EDGE_SAFE, EDGE_UNKNOWN)


def px_bucket(value: float, grid: float) -> int:
    """把长度对齐到桶下界（floor）；非有限值一律报错，杜绝 NaN 长进桶键。"""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"非法几何量: {value!r}")
    if grid <= 0:
        raise ValueError(f"非法网格粒度: {grid!r}")
    return int(math.floor(number / grid) * grid)


def classify_climb_edge(trigger_offset_px: float | None) -> str:
    """按起跳点水平偏移给出 climb 的 edge 分级；None/NaN 记为 unk。"""
    if trigger_offset_px is None:
        return EDGE_UNKNOWN
    offset = float(trigger_offset_px)
    if not math.isfinite(offset):
        return EDGE_UNKNOWN
    distance = abs(offset)
    if distance <= EDGE_SAFE_MAX_PX:
        return EDGE_SAFE
    if distance <= EDGE_MID_MAX_PX:
        return EDGE_MID
    if distance <= EDGE_TIGHT_MAX_PX:
        return EDGE_TIGHT
    if distance <= EDGE_OFF_NEAR_MAX_PX:
        return EDGE_OFF_NEAR
    return EDGE_OFF_FAR


def make_geom_key(
    action: str,
    *,
    dx: float | None = None,
    dy: float | None = None,
    h: float | None = None,
    gap: float | None = None,
    edge_label: str | None = None,
) -> str:
    """生成几何桶键。

    参数按动作取用：
    - ``climb_up``：需要 ``dx`` 与 ``h``；``edge_label`` 省略时由 ``dx`` 自动分级。
    - ``jump_up``：需要 ``dx`` 与 ``dy``。
    - ``jump_across``：需要 ``gap`` 与 ``dy``。
    """
    if action not in SUPPORTED_ACTIONS:
        raise ValueError(f"不支持的几何动作: {action!r}，可选 {SUPPORTED_ACTIONS}")

    if action == ACTION_CLIMB_UP:
        if dx is None or h is None:
            raise ValueError("climb_up 需要同时提供 dx 与 h")
        label = edge_label if edge_label is not None else classify_climb_edge(dx)
        if label not in EDGE_LABELS:
            raise ValueError(f"非法 edge 分级: {label!r}，可选 {EDGE_LABELS}")
        return f"{action}|dx={px_bucket(dx, GRID_H_PX)}|edge={label}|h={px_bucket(h, GRID_V_PX)}"

    if action == ACTION_JUMP_UP:
        if dx is None or dy is None:
            raise ValueError("jump_up 需要同时提供 dx 与 dy")
        return f"{action}|dx={px_bucket(dx, GRID_H_PX)}|dy={px_bucket(dy, GRID_V_PX)}"

    if gap is None or dy is None:
        raise ValueError("jump_across 需要同时提供 gap 与 dy")
    return f"{action}|gap={px_bucket(gap, GRID_H_PX)}|dy={px_bucket(dy, GRID_V_PX)}"


def make_bucket_key(physics_signature: str, geom_key: str) -> str:
    """记忆桶主键：``{physics_signature}|{geom_key}``（按第一个 | 可无损拆回两段）。"""
    signature = (physics_signature or "").strip()
    if not signature:
        raise ValueError("physics_signature 不得为空")
    if "|" in signature:
        raise ValueError("physics_signature 不得包含 '|'，否则桶键无法无损拆分")
    if not geom_key:
        raise ValueError("geom_key 不得为空")
    return f"{signature}|{geom_key}"


def beta_smooth_rate(success: float, total: float) -> float:
    """Beta(1,1) 平滑成功率：小样本自动收缩到 0.5，避免 1/1 被当成 100%。

    - ``total <= 0`` 直接返回 0.5（没有任何证据时不做判断）；
    - success 会被夹到 ``[0, total]``，防御上游计数错乱。
    """
    if not math.isfinite(success) or not math.isfinite(total):
        raise ValueError("success/total 必须是有限数")
    if total <= 0:
        return 0.5
    bounded_success = min(max(float(success), 0.0), float(total))
    return (bounded_success + 1.0) / (float(total) + 2.0)
