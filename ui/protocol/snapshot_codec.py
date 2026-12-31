"""``WorldSnapshot`` 摘要：Overlay/状态栏唯一消费的只读数据形状 + JSON 编解码。

为什么需要摘要（而不是直接用 ``core.contracts.WorldSnapshot``）：

1. 跨进程只传“画面要用到的字段”，避免 60Hz 数据里那些决策专用字段在管道里空转；
2. 摘要的每个字段都来自契约，**不做任何推断**——契约里没有的（例如怪物 bbox）
   一律不带，缺失时由绘制层显式降级，而不是给个默认值假装有数据；
3. 编解码只有这一份实现（spec §16.1 第 11 条：禁止第二份解析逻辑）。

语义红线（与 ``core/contracts.py`` 一致）：``MobEntity.x/y`` 为 ``None`` 表示
“该维度不可信”，本层原样保留 ``None``，**绝不补 0**。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Mapping

from core.contracts import WorldSnapshot

# 摘要 JSON 版本：字段增删 +1；读取端遇到更高版本直接拒绝（不猜解析）。
SUMMARY_SCHEMA_VERSION = 1


class SummaryDecodeError(ValueError):
    """摘要数据不合法（文案直接说明“哪一行/哪个字段、错在哪、怎么改”）。"""


# --------------------------------------------------------------------------------------
# 基础形状
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Rect:
    """客户区物理像素的轴对齐矩形（原点：客户区左上角）。

    角点顺序不敏感，构造期归一化成 ``x1<=x2, y1<=y2`` 并拒绝非有限值，
    避免“反转矩形”在绘制层变成负宽度而静默不显示。
    """

    x1: float
    y1: float
    x2: float
    y2: float

    def __post_init__(self) -> None:
        for name in ("x1", "y1", "x2", "y2"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise SummaryDecodeError(f"Rect.{name} 必须是数字，实际 {type(value).__name__}")
            if not math.isfinite(float(value)):
                raise SummaryDecodeError(f"Rect.{name} 必须是有限数，实际 {value!r}")
        object.__setattr__(self, "x1", float(min(self.x1, self.x2)))
        object.__setattr__(self, "x2", float(max(self.x1, self.x2)))
        object.__setattr__(self, "y1", float(min(self.y1, self.y2)))
        object.__setattr__(self, "y2", float(max(self.y1, self.y2)))

    @property
    def width(self) -> float:
        return self.x2 - self.x1

    @property
    def height(self) -> float:
        return self.y2 - self.y1

    @property
    def center(self) -> tuple[float, float]:
        return ((self.x1 + self.x2) / 2.0, (self.y1 + self.y2) / 2.0)

    @property
    def is_empty(self) -> bool:
        """零面积矩形（宽或高为 0）：绘制层应当跳过而不是画一条看不见的线。"""
        return self.width <= 0.0 or self.height <= 0.0

    def union(self, other: Rect) -> Rect:
        """两个矩形的外接矩形（用于 VR 差异区取范围）。"""
        return Rect(
            min(self.x1, other.x1),
            min(self.y1, other.y1),
            max(self.x2, other.x2),
            max(self.y2, other.y2),
        )


@dataclass(frozen=True, slots=True)
class MobMark:
    """怪物在画面上的一个标记；``x``/``y`` 任一为 ``None`` 即“该维度不可信”。"""

    mob_id: int
    x: float | None
    y: float | None
    platform_id: int
    cls: str
    conf: float
    detected_at: float

    def __post_init__(self) -> None:
        if isinstance(self.mob_id, bool) or not isinstance(self.mob_id, int) or self.mob_id < 0:
            raise SummaryDecodeError(f"mob_id 必须是非负整数，实际 {self.mob_id!r}")
        for name in ("x", "y"):
            value = getattr(self, name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise SummaryDecodeError(f"MobMark.{name} 必须是数字或 None，实际 {value!r}")
            if not math.isfinite(float(value)):
                raise SummaryDecodeError(f"MobMark.{name} 必须是有限数，实际 {value!r}")
            object.__setattr__(self, name, float(value))
        _require_unit(self.conf, "MobMark.conf")
        _require_finite(self.detected_at, "MobMark.detected_at")

    @property
    def has_position(self) -> bool:
        """两个维度都在才敢画框；只有一半时不画框（改用虚线/问号）。"""
        return self.x is not None and self.y is not None


@dataclass(frozen=True, slots=True)
class WorldSnapshotSummary:
    """``WorldSnapshot`` 的可序列化摘要（只读，跨进程传的就是它）。"""

    snapshot_seq: int
    captured_at: float
    map_id: str
    window_focused: bool
    user_yielded: bool
    world_x: float
    world_y: float
    vx: float
    vy: float
    cam_x: float
    cam_y: float
    platform_id: int
    loc_source: str
    confidence: float
    bounds_valid: bool = True
    vr_clamped_x: float | None = None
    vr_clamped_y: float | None = None
    hp_ratio: float | None = None
    mp_ratio: float | None = None
    energy: float = 0.0
    rest_state: str = "active"
    mobs: tuple[MobMark, ...] = ()
    mobs_age_ms: float | None = None
    # VR 框由引擎打包阶段填入（来源是感知的 VR 推断结果）；缺失即该层不画。
    view_rect: Rect | None = None
    interact_rect: Rect | None = None
    prediction: tuple[float, float] | None = None

    def __post_init__(self) -> None:
        if isinstance(self.snapshot_seq, bool) or not isinstance(self.snapshot_seq, int):
            raise SummaryDecodeError(f"snapshot_seq 必须是整数，实际 {self.snapshot_seq!r}")
        if self.snapshot_seq < 0:
            raise SummaryDecodeError(f"snapshot_seq 不得为负: {self.snapshot_seq}")
        _require_finite(self.captured_at, "captured_at")
        if not isinstance(self.map_id, str):
            raise SummaryDecodeError(f"map_id 必须是字符串，实际 {type(self.map_id).__name__}")
        for name in ("world_x", "world_y", "vx", "vy", "cam_x", "cam_y"):
            _require_finite(getattr(self, name), name)
        if isinstance(self.platform_id, bool) or not isinstance(self.platform_id, int):
            raise SummaryDecodeError(f"platform_id 必须是整数，实际 {self.platform_id!r}")
        if not isinstance(self.loc_source, str):
            raise SummaryDecodeError("loc_source 必须是字符串（枚举值）")
        _require_unit(self.confidence, "confidence")
        for name in ("vr_clamped_x", "vr_clamped_y"):
            value = getattr(self, name)
            if value is not None:
                _require_finite(value, name)
                object.__setattr__(self, name, float(value))
        for name in ("hp_ratio", "mp_ratio"):
            value = getattr(self, name)
            if value is not None:
                _require_unit(value, name)
                object.__setattr__(self, name, float(value))
        _require_unit(self.energy, "energy")
        if self.mobs_age_ms is not None:
            _require_finite(self.mobs_age_ms, "mobs_age_ms")
            if self.mobs_age_ms < 0:
                raise SummaryDecodeError(f"mobs_age_ms 不得为负: {self.mobs_age_ms}")
        if not isinstance(self.rest_state, str):
            raise SummaryDecodeError("rest_state 必须是字符串（枚举值）")
        mobs = tuple(self.mobs)
        for mob in mobs:
            if not isinstance(mob, MobMark):
                raise SummaryDecodeError(f"mobs 只接受 MobMark，实际 {type(mob).__name__}")
        object.__setattr__(self, "mobs", mobs)
        if self.view_rect is not None and not isinstance(self.view_rect, Rect):
            raise SummaryDecodeError("view_rect 必须是 Rect 或 None")
        if self.interact_rect is not None and not isinstance(self.interact_rect, Rect):
            raise SummaryDecodeError("interact_rect 必须是 Rect 或 None")
        if self.prediction is not None:
            pair = tuple(self.prediction)
            if len(pair) != 2:
                raise SummaryDecodeError("prediction 必须是 (x, y) 二元组")
            for value in pair:
                _require_finite(value, "prediction")
            object.__setattr__(self, "prediction", (float(pair[0]), float(pair[1])))

    @property
    def unknown_mob_count(self) -> int:
        """坐标不可信的怪物数量（HUD 用它提示“有几只没画出来”）。"""
        return sum(1 for mob in self.mobs if not mob.has_position)


def _require_finite(value: Any, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SummaryDecodeError(f"{name} 必须是数字，实际 {type(value).__name__}")
    if not math.isfinite(float(value)):
        raise SummaryDecodeError(f"{name} 必须是有限数，实际 {value!r}")


def _require_unit(value: Any, name: str) -> None:
    """``[0, 1]`` 区间的比例值：越界说明上游算错，直接报错而不是 clamp 掩盖。"""
    _require_finite(value, name)
    if not 0.0 <= float(value) <= 1.0:
        raise SummaryDecodeError(f"{name} 必须在 [0, 1] 之间，实际 {value!r}")


def _as_text(value: Any) -> str:
    """枚举/字符串统一成文本（``LocSource.FUSED`` → ``"fused"``）。"""
    if isinstance(value, str):
        return value
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, str):
        return enum_value
    return str(value)


# --------------------------------------------------------------------------------------
# 编码
# --------------------------------------------------------------------------------------


def mob_to_dict(mob: MobMark) -> dict[str, Any]:
    return {
        "mob_id": mob.mob_id,
        "x": mob.x,
        "y": mob.y,
        "platform_id": mob.platform_id,
        "cls": mob.cls,
        "conf": mob.conf,
        "detected_at": mob.detected_at,
    }


def rect_to_dict(rect: Rect | None) -> list[float] | None:
    if rect is None:
        return None
    return [rect.x1, rect.y1, rect.x2, rect.y2]


def summary_to_dict(summary: WorldSnapshotSummary) -> dict[str, Any]:
    """摘要 → 可 JSON 化的字典（字段顺序固定，便于录制文件 diff）。"""
    return {
        "schema_version": SUMMARY_SCHEMA_VERSION,
        "snapshot_seq": summary.snapshot_seq,
        "captured_at": summary.captured_at,
        "map_id": summary.map_id,
        "window_focused": summary.window_focused,
        "user_yielded": summary.user_yielded,
        "world_x": summary.world_x,
        "world_y": summary.world_y,
        "vx": summary.vx,
        "vy": summary.vy,
        "cam_x": summary.cam_x,
        "cam_y": summary.cam_y,
        "platform_id": summary.platform_id,
        "loc_source": summary.loc_source,
        "confidence": summary.confidence,
        "bounds_valid": summary.bounds_valid,
        "vr_clamped_x": summary.vr_clamped_x,
        "vr_clamped_y": summary.vr_clamped_y,
        "hp_ratio": summary.hp_ratio,
        "mp_ratio": summary.mp_ratio,
        "energy": summary.energy,
        "rest_state": summary.rest_state,
        "mobs": [mob_to_dict(mob) for mob in summary.mobs],
        "mobs_age_ms": summary.mobs_age_ms,
        "view_rect": rect_to_dict(summary.view_rect),
        "interact_rect": rect_to_dict(summary.interact_rect),
        "prediction": None if summary.prediction is None else list(summary.prediction),
    }


def summary_to_json(summary: WorldSnapshotSummary) -> str:
    """单行 JSON（录制文件每行一条，行协议同款约定）。"""
    return json.dumps(summary_to_dict(summary), ensure_ascii=False, separators=(",", ":"), allow_nan=False)


# --------------------------------------------------------------------------------------
# 解码
# --------------------------------------------------------------------------------------

_REQUIRED_KEYS: tuple[str, ...] = (
    "snapshot_seq",
    "captured_at",
    "map_id",
    "world_x",
    "world_y",
    "vx",
    "vy",
    "cam_x",
    "cam_y",
    "platform_id",
    "loc_source",
    "confidence",
)


def summary_from_dict(data: Mapping[str, Any]) -> WorldSnapshotSummary:
    """字典 → 摘要；缺字段/类型错直接报错，未知字段忽略（向前兼容）。"""
    if not isinstance(data, Mapping):
        raise SummaryDecodeError(f"摘要必须是对象，实际 {type(data).__name__}")
    missing = [key for key in _REQUIRED_KEYS if key not in data]
    if missing:
        raise SummaryDecodeError(f"摘要缺少必填字段 {missing}：请确认录制文件/遥测负载版本是否匹配")
    version = data.get("schema_version", SUMMARY_SCHEMA_VERSION)
    if not isinstance(version, int) or version < 1:
        raise SummaryDecodeError(f"schema_version 必须是 >=1 的整数，实际 {version!r}")
    if version > SUMMARY_SCHEMA_VERSION:
        raise SummaryDecodeError(
            f"该数据由更新的版本录制（schema_version={version}），"
            f"当前界面只支持 {SUMMARY_SCHEMA_VERSION}，请升级客户端"
        )

    mobs_raw = data.get("mobs", ())
    if not isinstance(mobs_raw, (list, tuple)):
        raise SummaryDecodeError("mobs 必须是数组")
    mobs = tuple(_mob_from_dict(item, index) for index, item in enumerate(mobs_raw))

    return WorldSnapshotSummary(
        snapshot_seq=data["snapshot_seq"],
        captured_at=data["captured_at"],
        map_id=data["map_id"],
        window_focused=_bool_or(data, "window_focused", True),
        user_yielded=_bool_or(data, "user_yielded", False),
        world_x=data["world_x"],
        world_y=data["world_y"],
        vx=data["vx"],
        vy=data["vy"],
        cam_x=data["cam_x"],
        cam_y=data["cam_y"],
        platform_id=data["platform_id"],
        loc_source=data["loc_source"],
        confidence=data["confidence"],
        bounds_valid=_bool_or(data, "bounds_valid", True),
        vr_clamped_x=data.get("vr_clamped_x"),
        vr_clamped_y=data.get("vr_clamped_y"),
        hp_ratio=data.get("hp_ratio"),
        mp_ratio=data.get("mp_ratio"),
        energy=data.get("energy", 0.0),
        rest_state=data.get("rest_state", "active"),
        mobs=mobs,
        mobs_age_ms=data.get("mobs_age_ms"),
        view_rect=_rect_from(data.get("view_rect"), "view_rect"),
        interact_rect=_rect_from(data.get("interact_rect"), "interact_rect"),
        prediction=_prediction_from(data.get("prediction")),
    )


def summary_from_json(text: str) -> WorldSnapshotSummary:
    """单行 JSON → 摘要。"""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SummaryDecodeError(f"摘要不是合法 JSON（第 {exc.pos} 个字符）：{exc.msg}") from exc
    return summary_from_dict(data)


def _bool_or(data: Mapping[str, Any], key: str, default: bool) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise SummaryDecodeError(f"{key} 必须是布尔值，实际 {type(value).__name__}")
    return value


def _mob_from_dict(data: Any, index: int) -> MobMark:
    if not isinstance(data, Mapping):
        raise SummaryDecodeError(f"mobs[{index}] 必须是对象，实际 {type(data).__name__}")
    for key in ("mob_id", "cls"):
        if key not in data:
            raise SummaryDecodeError(f"mobs[{index}] 缺少字段 {key!r}")
    return MobMark(
        mob_id=data["mob_id"],
        x=data.get("x"),
        y=data.get("y"),
        platform_id=data.get("platform_id", -1),
        cls=data["cls"],
        conf=data.get("conf", 0.0),
        detected_at=data.get("detected_at", 0.0),
    )


def _rect_from(raw: Any, name: str) -> Rect | None:
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        raise SummaryDecodeError(f"{name} 必须是 [x1, y1, x2, y2]，实际 {raw!r}")
    return Rect(raw[0], raw[1], raw[2], raw[3])


def _prediction_from(raw: Any) -> tuple[float, float] | None:
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        raise SummaryDecodeError(f"prediction 必须是 [x, y]，实际 {raw!r}")
    return (float(raw[0]), float(raw[1]))


# --------------------------------------------------------------------------------------
# 从契约快照适配（引擎打包端 / Mock 录制端共用）
# --------------------------------------------------------------------------------------


def from_world_snapshot(
    snapshot: WorldSnapshot,
    *,
    view_rect: Rect | None = None,
    interact_rect: Rect | None = None,
) -> WorldSnapshotSummary:
    """``core.contracts.WorldSnapshot`` → 摘要。

    ``view_rect`` / ``interact_rect`` 由调用方传入（感知的 VR 推断结果），
    因为契约层目前只有 ``vr_clamped_x/y``，没有整块 VR 矩形——
    这里**不根据夹紧点反推矩形**，缺就传 ``None``，让绘制层显式降级。
    """
    if not isinstance(snapshot, WorldSnapshot):
        raise TypeError(f"from_world_snapshot 只接受 WorldSnapshot，实际 {type(snapshot).__name__}")
    world = snapshot.world
    return WorldSnapshotSummary(
        snapshot_seq=snapshot.snapshot_seq,
        captured_at=snapshot.captured_at,
        map_id=snapshot.map_id,
        window_focused=snapshot.window_focused,
        user_yielded=snapshot.user_yielded,
        world_x=world.world_x,
        world_y=world.world_y,
        vx=world.vx,
        vy=world.vy,
        cam_x=world.cam_x,
        cam_y=world.cam_y,
        platform_id=world.platform_id,
        loc_source=_as_text(world.loc_source),
        confidence=world.confidence,
        bounds_valid=world.bounds_valid,
        vr_clamped_x=world.vr_clamped_x,
        vr_clamped_y=world.vr_clamped_y,
        hp_ratio=snapshot.hp_ratio,
        mp_ratio=snapshot.mp_ratio,
        energy=snapshot.energy,
        rest_state=_as_text(snapshot.rest_state),
        mobs=tuple(
            MobMark(
                mob_id=mob.mob_id,
                x=mob.x,
                y=mob.y,
                platform_id=mob.platform_id,
                cls=mob.cls,
                conf=mob.conf,
                detected_at=mob.detected_at,
            )
            for mob in snapshot.mobs
        ),
        mobs_age_ms=snapshot.mobs_age_ms,
        view_rect=view_rect,
        interact_rect=interact_rect,
        prediction=(
            None
            if snapshot.prediction is None
            else (snapshot.prediction.predicted_x, snapshot.prediction.predicted_y)
        ),
    )


__all__ = [
    "SUMMARY_SCHEMA_VERSION",
    "SummaryDecodeError",
    "Rect",
    "MobMark",
    "WorldSnapshotSummary",
    "mob_to_dict",
    "rect_to_dict",
    "summary_to_dict",
    "summary_to_json",
    "summary_from_dict",
    "summary_from_json",
    "from_world_snapshot",
]
