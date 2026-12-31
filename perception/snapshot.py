"""感知快照契约层：perception 的唯一交付物（由 world_model 消费）。

铁律：
1. 本模块**不构造** ``core.contracts.WorldSnapshot`` / ``WorldState``；cam → LocSource、
   平台归属、死推算全部在 world_model 完成。
2. 每个字段都可为 ``None``：``None`` 的唯一含义是"本快照无法给出可信值"，
   **绝不等于** 0 / 空集 / 上一次的值（见 ``docs/PERCEPTION_DESIGN.md`` §5.1）。
3. ``mobs=None``（没看到）与 ``mobs.mobs=()``（看了，没有怪）必须区分。
4. ``Reason`` 只是模块内诊断枚举；对外报障一律翻译成 ``core.failcodes.FailCode``。

单位约定（与 core/contracts.py 一致）：
- 时间戳 ``*_at``：单调时钟秒（float，与 capture 同源）；
- 时长 ``*_ms``：毫秒（float）；
- 坐标：客户区物理像素（float），原点客户区左上角，bbox 为 ``(x1, y1, x2, y2)``。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Mapping

_EMPTY_FLOAT_MAP: Mapping[str, float] = MappingProxyType({})


def _freeze_str_float(src: Mapping[str, float]) -> Mapping[str, float]:
    """把映射冻结成只读副本（空表复用同一实例，避免 60Hz 下的多余分配）。"""
    if not src:
        return _EMPTY_FLOAT_MAP
    return MappingProxyType({str(k): float(v) for k, v in src.items()})


class Reason(str, Enum):
    """模块内诊断枚举：回答"为什么看不见"（进 ``reasons`` 与回放 trace）。"""

    NO_FRAME = "no_frame"
    FRAME_TORN = "frame_torn"
    STALE = "stale"
    ROI_OUT_OF_BOUNDS = "roi_out_of_bounds"
    ROI_CLIPPED = "roi_clipped"
    TOO_FEW_PIXELS = "too_few_pixels"
    BROKEN_FILL = "broken_fill"
    AMBIGUOUS_EMPTY = "ambiguous_empty"
    LOW_CONF = "low_conf"
    MISSING_TERRAIN = "missing_terrain"
    LOW_PSR = "low_psr"
    NOT_CALIBRATED = "not_calibrated"
    CALIB_MISMATCH = "calib_mismatch"
    MISSING_MODEL = "missing_model"
    BACKEND_ERROR = "backend_error"
    BUDGET_EXCEEDED = "budget_exceeded"
    DISABLED = "disabled"
    WARMING_UP = "warming_up"


#: 标定告警码：**必须**与 capture 侧 ``capture.safety.Trigger`` 的取值逐字一致，
#: 否则同一次"分辨率变了"在两侧会报出两个不同的事件名（UI 无法归并）。
CALIB_ALERT_CODES = ("resolution_changed", "dpi_mismatch")


@dataclass(frozen=True, slots=True)
class CalibAlert:
    """标定与实际画面不符的告警（尺寸/DPI 任一不符都要告警，绝不静默降级）。

    ``code`` 只取 :data:`CALIB_ALERT_CODES`；``at`` 为首次命中的单调秒，供 UI 去抖展示。
    """

    code: str
    detail: str
    expected_size: tuple[int, int] = (0, 0)
    actual_size: tuple[int, int] = (0, 0)
    expected_dpi: float = 0.0
    actual_dpi: float = 0.0
    at: float = 0.0

    def __post_init__(self) -> None:
        if self.code not in CALIB_ALERT_CODES:
            raise ValueError(f"未知标定告警码: {self.code!r}（只允许 {list(CALIB_ALERT_CODES)}）")


class PerceptionCalibError(ValueError):
    """启动期标定拒绝：画面尺寸/DPI 与标定不符时**直接抛**，不带着错误 ROI 硬跑。"""

    def __init__(self, alert: CalibAlert) -> None:
        super().__init__(f"[{alert.code}] {alert.detail}")
        self.alert = alert


class AnomalyKind:
    """异常位掩码定义（``AnomalyFlags.bits``）；翻译成 FailCode 由 sentinel 负责。"""

    BLACK_SCREEN = 1 << 0
    CAPTURE_STALLED = 1 << 1
    DEATH_SUSPECT = 1 << 2
    MODAL_SUSPECTED = 1 << 3


ANOMALY_NAMES: Mapping[int, str] = MappingProxyType(
    {
        AnomalyKind.BLACK_SCREEN: "black_screen",
        AnomalyKind.CAPTURE_STALLED: "capture_stalled",
        AnomalyKind.DEATH_SUSPECT: "death_suspect",
        AnomalyKind.MODAL_SUSPECTED: "modal_suspected",
    }
)


@dataclass(frozen=True, slots=True)
class Ratio:
    """血/蓝条填充比例；``roi_clipped=True`` 时比例基准已失效（调用方应视为 None）。"""

    value: float
    conf: float | None
    roi_clipped: bool


@dataclass(frozen=True, slots=True)
class MinimapDot:
    """小地图上的一个色块标记（坐标为**客户区**像素；kind 未标定时为 ``"unknown"``）。"""

    x: float
    y: float
    kind: str
    area: int


@dataclass(frozen=True, slots=True)
class MinimapState:
    """小地图解析结果；``conf`` 是"本帧定位可信度"，不滚动模式下恒为 0。"""

    inner_rect: tuple[int, int, int, int]
    dots: tuple[MinimapDot, ...]
    source: str
    conf: float


@dataclass(frozen=True, slots=True)
class CameraState:
    """相机**候选**（相对/绝对位置由 world_model 裁定是否采纳）。"""

    x: float
    y: float
    conf: float
    source: str


@dataclass(frozen=True, slots=True)
class NameTagState:
    """玩家自身名字标签（不做 OCR，只做笔画密度定位）。"""

    bbox: tuple[float, float, float, float]
    center: tuple[float, float]
    conf: float | None
    found_by: str = "stroke_density"


@dataclass(frozen=True, slots=True)
class BuffSlot:
    """单个 buff 槽位的去抖后状态。"""

    index: int
    icon_id: str | None
    conf: float | None
    state: str
    absent_for_ms: float


@dataclass(frozen=True, slots=True)
class MobDetection:
    """单只怪的**屏幕事实**（客户区像素）：世界坐标换算由 world_model 做。

    perception 只给"在哪块像素上、脚点在哪、有多可信"，不回答"在世界哪里"——
    后者需要相机模型与平台归属，属于 world_model 的唯一职责。

    - ``bbox``：``(x1, y1, x2, y2)``，``x1 < x2``、``y1 < y2``（构造期强校验）；
    - ``anchor_px``：脚点 ``(cx, y2)``，横版游戏站地判定用它，**不要让下游自己从 bbox 推**；
    - ``platform_id``：默认 ``-1`` 未定，由 world_model 填（与 ``MobEntity`` 保持一致）。
    """

    mob_id: int
    cls: str
    conf: float
    bbox: tuple[float, float, float, float]
    anchor_px: tuple[float, float]
    track_id: int = -1
    platform_id: int = -1

    def __post_init__(self) -> None:
        box = tuple(float(v) for v in self.bbox)
        if len(box) != 4:
            raise ValueError(f"bbox 必须是 (x1,y1,x2,y2)，实际 {self.bbox!r}")
        if not (box[0] < box[2] and box[1] < box[3]):
            raise ValueError(f"bbox 必须满足 x1<x2 且 y1<y2，实际 {box!r}")
        object.__setattr__(self, "bbox", box)
        anchor = tuple(float(v) for v in self.anchor_px)
        if len(anchor) != 2:
            raise ValueError(f"anchor_px 必须是 (x, y)，实际 {self.anchor_px!r}")
        object.__setattr__(self, "anchor_px", anchor)
        if not 0.0 <= float(self.conf) <= 1.0:
            raise ValueError(f"conf 必须落在 [0,1]，实际 {self.conf!r}")


@dataclass(frozen=True, slots=True)
class MobView:
    """慢线整体产出（不可变）。

    ``mobs`` = 看了没有（空元组）；"没看到"由快照的 ``mobs=None`` 表达。
    ``detections`` 是同一批怪的**屏幕事实**（bbox/anchor_px），与 ``mobs`` 按 ``mob_id`` 一一对应；
    两者分开是因为 ``core.contracts.MobEntity`` 目前没有 bbox 字段（契约 v1 未定），
    而 world_model 换算世界坐标必须有屏幕框。
    """

    mobs: tuple = ()
    detections: tuple[MobDetection, ...] = ()
    source_seq: int = 0
    source_captured_at: float = 0.0
    produced_at: float = 0.0
    backend: str = "none"
    input_size: tuple[int, int] = (0, 0)
    infer_ms: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "mobs", tuple(self.mobs))
        object.__setattr__(self, "detections", tuple(self.detections))

    def age_ms(self, now: float) -> float:
        """本批检测所依据画面的年龄（毫秒）；年龄随 ``now`` 增长，不固化在值里。"""
        return max(0.0, (now - self.source_captured_at) * 1000.0)


@dataclass(frozen=True, slots=True)
class AnomalyFlags:
    """异常位图 + 每项置信度与首次出现时刻（只报"看到什么"，不报"该怎么做"）。"""

    bits: int = 0
    conf: Mapping[str, float] = _EMPTY_FLOAT_MAP
    first_seen_at: Mapping[str, float] = _EMPTY_FLOAT_MAP

    def __post_init__(self) -> None:
        object.__setattr__(self, "conf", _freeze_str_float(self.conf))
        object.__setattr__(self, "first_seen_at", _freeze_str_float(self.first_seen_at))

    def has(self, kind: int) -> bool:
        """是否命中某个 ``AnomalyKind`` 位。"""
        return bool(self.bits & kind)

    def names(self) -> tuple[str, ...]:
        """命中的异常名（按位定义顺序，确定性）。"""
        return tuple(name for bit, name in ANOMALY_NAMES.items() if self.bits & bit)


@dataclass(frozen=True, slots=True)
class DegradedState:
    """降级状态：``level`` 0..3，``since`` 为进入该等级的单调秒。"""

    level: int = 0
    reasons: tuple[str, ...] = ()
    since: float = 0.0


@dataclass(frozen=True, slots=True)
class PerceptionHealth:
    """进 UI 诊断面板的"为什么变笨了"。"""

    backend: str = "none"
    degraded: DegradedState = DegradedState()
    fast_ms_p99: float = 0.0
    slow_ms_p95: float = 0.0
    calib_hash: str = ""
    model_hash: str = ""


@dataclass(frozen=True, slots=True)
class PerceptionSnapshot:
    """快线一轮的全部结论；构造后不可变，年龄由调用方用 ``now`` 重算。"""

    seq: int
    captured_at: float
    now: float
    hp: Ratio | None = None
    mp: Ratio | None = None
    cam: CameraState | None = None
    minimap: MinimapState | None = None
    self_tag: NameTagState | None = None
    mobs: MobView | None = None
    buffs: tuple[BuffSlot, ...] | None = None
    calib_alert: CalibAlert | None = None
    anomalies: AnomalyFlags = AnomalyFlags()
    reasons: Mapping[str, Reason] = MappingProxyType({})
    degraded: DegradedState = DegradedState()
    health: PerceptionHealth = PerceptionHealth()

    def __post_init__(self) -> None:
        # 冻结 reasons，杜绝下游"顺手改诊断信息"
        object.__setattr__(self, "reasons", MappingProxyType(dict(self.reasons)))

    def mobs_age_ms(self, now: float) -> float | None:
        """``mobs`` 所依据画面的年龄（毫秒）；未产出返回 ``None``（**不用 0.0 撒谎**）。"""
        if self.mobs is None:
            return None
        return (now - self.mobs.source_captured_at) * 1000.0

    def fast_age_ms(self, now: float) -> float:
        """快线字段的年龄（毫秒），随 ``now`` 增长。"""
        return (now - self.captured_at) * 1000.0

    def reason_of(self, field: str) -> Reason | None:
        """取某个字段的判空原因；字段有值时为 ``None``。"""
        return self.reasons.get(field)
