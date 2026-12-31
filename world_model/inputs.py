"""world_model 的输入契约（纯数据，零 IO）。

设计取舍：**本模块不 import `perception`**。
原因是依赖方向——`world_model` 只允许依赖 `core` + `config`；如果它去 import 感知的
`PerceptionSnapshot`，就会形成 world_model ↔ perception 的双向引用，感知一改字段核心就编译不过。
因此这里定义「双阶段定位需要的最小字段集」，由 `runtime` 负责从感知快慢线的实际产出适配过来：
感知内部结构怎么演进，都只改 `runtime` 的适配层。

三条铁律落到数据上：
1. 任一项都可以是 `None`：`None` 表示“本轮拿不到”，**不是 0**；
2. `MobEntity.x/y` 为 `None` 时不得补 0（`MobEntity` 契约本身已是 `float | None`）；
3. 所有时间戳都是**单调时钟秒**，由调用方传入，模型内部不调用任何时钟。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from config.timing import FRAME_DT_SEC
from core.contracts import MobEntity, RestState

# 平台归属判定容差（px）：与 roadbook/static_map 保持一致，未标定取保守小值。
DEFAULT_PLATFORM_Y_TOLERANCE_PX = 8.0


@dataclass(frozen=True, slots=True)
class PlatformSpan:
    """平台的水平跨度（用于把世界坐标映射成 platform_id）。

    `world_model` 只关心“脚下是哪块平台”，不关心图结构，因此这里只需要跨度。
    """

    platform_id: int
    x1: float
    x2: float
    y: float

    def contains(self, x: float, y: float, y_tolerance: float) -> bool:
        """角色 (x, y) 是否站在这块平台上。"""
        return self.x1 <= x <= self.x2 and abs(y - self.y) <= y_tolerance


@dataclass(frozen=True, slots=True)
class FastView:
    """快线只读结果（屏幕系）：每帧都有，但可能因遮挡/失焦而不完整。

    字段全部可空：任何一个为 `None` 都表示该量本轮不可用，模型必须显式降级而不是补 0。
    """

    captured_at: float
    screen_x: float | None = None
    screen_y: float | None = None
    cam_x: float | None = None
    cam_y: float | None = None
    screen_vx: float | None = None
    screen_vy: float | None = None
    confidence: float = 0.0

    @property
    def has_position(self) -> bool:
        """是否具备“屏幕坐标 + 相机偏移”这一对必要量。"""
        return (self.screen_x is not None and self.cam_x is not None) or (
            self.screen_y is not None and self.cam_y is not None
        )


@dataclass(frozen=True, slots=True)
class SlowView:
    """慢线只读结果：更准但更慢，可能是 `None`（未产出/过期）。"""

    captured_at: float
    world_x: float | None = None
    world_y: float | None = None
    platform_id: int | None = None
    confidence: float = 0.0
    mobs: tuple[MobEntity, ...] = ()
    # 慢线是否真的“看过了”：True 且 mobs 为空 ⇒ 本帧确实没有怪（T4/T6 裁定）
    mobs_observed: bool = False
    hp_ratio: float | None = None
    mp_ratio: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "mobs", tuple(self.mobs))

    @property
    def has_position(self) -> bool:
        """是否给出至少一个维度的世界坐标。"""
        return self.world_x is not None or self.world_y is not None


@dataclass(frozen=True, slots=True)
class WorldModelConfig:
    """世界模型参数（由 runtime 用 StaticMap/物理底座填好，模型本身不读文件）。"""

    bounds: tuple[float, float, float, float]
    platforms: tuple[PlatformSpan, ...] = ()
    spawn_x: float = 0.0
    spawn_y: float = 0.0

    # 双阶段融合
    probe_agree_tol_px: float = 6.0        # 两线误差在此以内视为一致，做融合
    probe_disagree_fail_px: float = 16.0   # 超过此值必须报 PROBE_DISAGREE
    fast_weight: float = 0.5               # 一致时的融合权重（probe 权重 = 1 - fast_weight）

    # 异常检测
    teleport_jump_px: float = 400.0        # 单帧位移超过它视为传送（teleport_dist 未标定，取保守大值）
    sensor_lost_frames: int = 3            # 连续多少帧没有任何定位输入即判 SENSOR_LOST
    max_dt_sec: float = 0.25               # 帧间隔上限：超过则不更新速度（防卡顿后速度爆炸）
    velocity_clamp_px_s: float = 400.0     # 速度上限（> max_speed 留出物理余量）

    # 输出
    prediction_horizon_sec: float = FRAME_DT_SEC
    platform_y_tolerance_px: float = DEFAULT_PLATFORM_Y_TOLERANCE_PX
    rest_state: RestState | str = RestState.ACTIVE
    energy: float = 0.0
    # 物理指纹由 runtime 用 config.physics_resolver.resolve_physics() 注入后透传；
    # None = 尚未接线（明确“未知”），空串一律拒绝——那是“未知伪装成已确定”。
    physics_signature: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "bounds", tuple(float(v) for v in self.bounds))
        object.__setattr__(self, "platforms", tuple(self.platforms))
        if self.physics_signature is not None:
            signature = str(self.physics_signature).strip()
            if not signature:
                raise ValueError(
                    "physics_signature 不允许空串：未接线请传 None，"
                    "空串会让回放/记忆误以为物理底座已确定"
                )
            object.__setattr__(self, "physics_signature", signature)
        x_min, x_max, y_min, y_max = self.bounds
        if x_min >= x_max or y_min >= y_max:
            raise ValueError(f"WorldModelConfig.bounds 必须递增: {self.bounds!r}")
        if not 0.0 <= self.fast_weight <= 1.0:
            raise ValueError(f"fast_weight 必须在 [0,1]: {self.fast_weight}")
        if self.sensor_lost_frames <= 0:
            raise ValueError("sensor_lost_frames 必须为正")
        if self.max_dt_sec <= 0:
            raise ValueError("max_dt_sec 必须为正")


@dataclass(frozen=True, slots=True)
class LocalizationInputs:
    """一帧的全部输入：三个来源各自可选，缺哪个都能继续跑（这是 60Hz 闭环的前提）。"""

    map_id: str
    now: float
    frame_captured_at: float | None = None
    frame_black: bool = False
    window_focused: bool = True
    fast: FastView | None = None
    slow: SlowView | None = None
    user_yielded: bool = False
    energy: float | None = None
    rest_state: RestState | str | None = None
    notes: tuple[str, ...] = field(default=())

    def __post_init__(self) -> None:
        object.__setattr__(self, "notes", tuple(self.notes))


__all__ = [
    "DEFAULT_PLATFORM_Y_TOLERANCE_PX",
    "PlatformSpan",
    "FastView",
    "SlowView",
    "WorldModelConfig",
    "LocalizationInputs",
]
