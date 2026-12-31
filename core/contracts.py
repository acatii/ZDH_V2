"""核心契约层：跨模块唯一的数据结构真相源（v2.1）。

铁律：
1. 本模块只 import 标准库，任何业务包都不得被它 import（零隐式依赖）。
2. 所有结构均为 ``@dataclass(frozen=True, slots=True)``，构造后不可变；映射类字段统一在
   ``__post_init__`` 中冻结为 ``MappingProxyType``，杜绝下游“顺手写黑板”。
3. 字段增删必须同步 ``SCHEMA_VERSION``，并在 ``docs/ARCHITECTURE_V2.md`` 契约表中登记。
4. 本模块不放任何行为逻辑（除只读派生方法），不读时间、不读随机、不读文件。

单位约定（全仓库统一，禁止各自解释）：
- 时间戳：字段名以 ``*_at`` 结尾，类型 ``float``，单位 **单调时钟秒**（禁止墙上时钟）；
- 时长：字段名以 ``*_ms`` 结尾，类型 ``float``，单位 **毫秒**；
- 距离/速度：像素、像素/秒（与 ``config/physics_profile.json`` 一致）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Mapping

# 契约 schema 版本：任何字段语义变化都必须 +1，replay_v2 依据它判断是否可回放。
SCHEMA_VERSION = 1


# --------------------------------------------------------------------------------------
# 枚举：全部继承 str，便于日志/JSON/回放直接落盘，且比较不依赖 import 侧
# --------------------------------------------------------------------------------------


class LocSource(str, Enum):
    """定位来源，决定该帧世界坐标的可信度。"""

    NONE = "none"
    FAST = "fast"
    SLOW = "slow"
    FUSED = "fused"
    DEAD_RECKON = "dead_reckon"


class RestState(str, Enum):
    """精力大周期状态机的对外状态。"""

    ACTIVE = "active"
    REST_PENDING = "rest_pending"
    RESTING = "resting"
    RECOVERING = "recovering"


class EdgeKind(str, Enum):
    """路书边类型。"""

    WALK = "walk"
    JUMP_UP = "jump_up"
    JUMP_ACROSS = "jump_across"
    DROP_DOWN = "drop_down"
    CLIMB_UP = "climb_up"
    TELEPORT = "teleport"


class SkillKind(str, Enum):
    """技能类别（决定 FSM 分支与是否需要目标）。"""

    SINGLE = "single"
    AOE = "aoe"
    RUSH = "rush"
    TELEPORT = "teleport"


class HoldMode(str, Enum):
    """三按键语义：点按 / 按住 / 蓄力。"""

    TAP = "tap"
    HOLD = "hold"
    CHARGE = "charge"


class SkillExitReason(str, Enum):
    """技能退出原因码（SkillOutcome 专用，与 FailCode 正交）。"""

    COMPLETED = "completed"
    TIMEOUT = "timeout"
    ABORTED_BY_DECISION = "aborted_by_decision"
    ABORTED_BY_INTERRUPT = "aborted_by_interrupt"
    PRECONDITION_FAILED = "precondition_failed"
    NO_TARGET = "no_target"
    LOW_MP = "low_mp"
    COOLDOWN = "cooldown"
    PHYSICS_CHANGED = "physics_changed"
    UNKNOWN = "unknown"


class TriggerSource(str, Enum):
    """指令触发源：区分软件指令与硬件安全触发的最高优先级路径。"""

    NONE = "none"
    ESTOP_PIN = "estop_pin"
    WATCHDOG = "watchdog"
    SW_CMD = "sw_cmd"
    BOOT_INIT = "boot_init"


# --------------------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------------------

_EMPTY_FLOAT_MAP: Mapping[str, float] = MappingProxyType({})


def _freeze_float_map(src: Mapping[str, float] | None) -> Mapping[str, float]:
    """把任意映射冻结成只读副本；None 视为空表。"""
    if not src:
        return _EMPTY_FLOAT_MAP
    return MappingProxyType({str(k): float(v) for k, v in src.items()})


def _freeze_int_float_map(src: Mapping[int, float] | None) -> Mapping[int, float]:
    """平台密度这类以 int 为键的只读映射。"""
    if not src:
        return MappingProxyType({})
    return MappingProxyType({int(k): float(v) for k, v in src.items()})


def _as_float_pair(name: str, value: tuple[float, float]) -> tuple[float, float]:
    """把区间字段归一化为 ``(下限, 上限)`` 二元组，并保证 ``下限 <= 上限``。

    传入 list / 元组子类都会被复制成新的 tuple，构造后外部再改原容器也不影响契约。
    """
    pair = tuple(float(v) for v in value)
    if len(pair) != 2:
        raise ValueError(f"{name} 必须是 (下限, 上限) 二元组，实际 {value!r}")
    if pair[0] > pair[1]:
        raise ValueError(f"{name} 必须满足 下限 <= 上限，实际 {value!r}")
    return pair


def _as_int_pair(name: str, value: tuple[int, int]) -> tuple[int, int]:
    """整数区间字段的归一化（毫秒类参数），规则同 ``_as_float_pair``。"""
    pair = tuple(int(v) for v in value)
    if len(pair) != 2:
        raise ValueError(f"{name} 必须是 (下限, 上限) 二元组，实际 {value!r}")
    if pair[0] > pair[1]:
        raise ValueError(f"{name} 必须满足 下限 <= 上限，实际 {value!r}")
    return pair


def _as_mob_id_tuple(name: str, value: tuple[int, ...]) -> tuple[int, ...]:
    """怪物 id 元组归一化：只接受非负整数、且不允许重复。

    重复 id 会让下游“按 id 匹配目标”出现二义（同一只怪算两次命中），属于静默错误，
    因此构造期直接拒绝，而不是悄悄去重。
    """
    ids = tuple(value)
    for item in ids:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError(f"{name} 只接受整数 id，非法元素: {item!r}")
        if item < 0:
            raise ValueError(f"{name} 的 id 必须非负，非法元素: {item!r}")
    if len(set(ids)) != len(ids):
        raise ValueError(f"{name} 不允许重复 id，实际 {ids!r}")
    return ids


# --------------------------------------------------------------------------------------
# 采集 / 感知
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FramePacket:
    """单帧采集结果：抓屏线程唯一的交付物（不含任何像素拷贝的解读）。"""

    frame_seq: int
    captured_at: float
    width: int
    height: int
    is_black: bool
    window_focused: bool
    source_name: str


@dataclass(frozen=True, slots=True)
class MobEntity:
    """单只怪物的静态快照；detected_at 用于外部判断新鲜度。

    ``x`` / ``y`` 允许为 ``None``：``None`` 表示**该维度不可信**（遮挡、贴边、半身出屏）。
    这是刻意的类型收紧——下游忘判空会在算术处直接 ``TypeError``，而不是拿着半个坐标
    静默算出个错落点。
    """

    mob_id: int
    x: float | None
    y: float | None
    platform_id: int
    cls: str
    conf: float
    detected_at: float


# --------------------------------------------------------------------------------------
# 世界模型：只读黑板
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WorldState:
    """世界模型对“我在哪、我在怎么动”的唯一结论（由 world_model 写入）。"""

    world_x: float
    world_y: float
    vx: float
    vy: float
    cam_x: float
    cam_y: float
    platform_id: int
    loc_source: LocSource | str
    vr_clamped_x: float | None
    vr_clamped_y: float | None
    bounds_valid: bool
    probe_y_disagreement: float
    teleport_expected: bool
    confidence: float


@dataclass(frozen=True, slots=True)
class MotionPrediction:
    """决策前预测：决策层唯一允许使用的“未来位姿”，避免决策层自己外推。"""

    predicted_x: float
    predicted_y: float
    vx: float
    vy: float
    confidence: float
    horizon_sec: float = 1.0 / 60.0


@dataclass(frozen=True, slots=True)
class WorldSnapshot:
    """运行期唯一只读黑板：决策/技能/拟人化都只能读它，不得持有可变引用。"""

    snapshot_seq: int
    captured_at: float
    map_id: str
    window_focused: bool
    user_yielded: bool
    world: WorldState
    mobs: tuple[MobEntity, ...] = ()
    # None = 感知本轮没有产出（未知）；0.0 会被误读成“刚检测到”，因此禁止用默认值撒谎。
    mobs_age_ms: float | None = None
    hp_ratio: float | None = None
    mp_ratio: float | None = None
    energy: float = 0.0
    rest_state: RestState | str = RestState.ACTIVE
    # None = 尚未接入物理底座（明确“未知”）；绝不允许用空串冒充“已确定”。
    physics_signature: str | None = None
    platform_mob_density: Mapping[int, float] = field(default_factory=dict)
    prediction: MotionPrediction | None = None

    def __post_init__(self) -> None:
        # 冻结映射，保证“只读黑板”不是口头约定
        object.__setattr__(self, "platform_mob_density", _freeze_int_float_map(self.platform_mob_density))
        object.__setattr__(self, "mobs", tuple(self.mobs))


# --------------------------------------------------------------------------------------
# 路书：目录面 / 细则面 / 只读路书本体
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EdgeSummary:
    """目录面：决策层按平台批量扫描用，字段必须廉价且不回指细则。"""

    edge_id: str
    kind: EdgeKind | str
    src_platform: int
    dst_platform: int
    geom_key: str
    dynamic_sensitivity: float
    can_drop_down: bool
    timeout_sec: float


@dataclass(frozen=True, slots=True)
class EdgePrecondition:
    """边的静态前置条件：tag 为符号名，details 为可选的键值约束。"""

    tag: str = "none"
    details: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        # 深一层归一化：列表/可迭代都会被复制成不可变 tuple，杜绝构造后被外部 append
        object.__setattr__(self, "details", tuple((str(k), str(v)) for k, v in self.details))


@dataclass(frozen=True, slots=True)
class EdgeSpec:
    """细则面：执行层（skills/FSM）消费的完整边参数。"""

    edge_id: str
    kind: EdgeKind | str
    src_platform: int
    dst_platform: int
    takeoff_window: tuple[float, float]
    precondition: EdgePrecondition
    expected_airtime_sec: float
    landing_range: tuple[float, float]
    timeout_sec: float
    dynamic_sensitivity: float
    can_drop_down: bool
    geom_key: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "takeoff_window", _as_float_pair("takeoff_window", self.takeoff_window))
        object.__setattr__(self, "landing_range", _as_float_pair("landing_range", self.landing_range))


@dataclass(frozen=True, slots=True)
class SafeRestSpot:
    """安全休息点：精力状态机允许停留恢复的位置。"""

    platform_id: int
    x: float
    y: float
    kind: str = "rest"


@dataclass(frozen=True, slots=True)
class EdgeBook:
    """阶段 A 产物：只读路书。目录面 ``summary`` 给决策层，细则面 ``specs`` 给执行层。"""

    map_id: str
    physics_signature: str
    summary: tuple[EdgeSummary, ...] = ()
    specs: Mapping[str, EdgeSpec] = field(default_factory=dict)
    safe_rest_spots: tuple[SafeRestSpot, ...] = ()
    built_at: float = 0.0
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "summary", tuple(self.summary))
        object.__setattr__(self, "safe_rest_spots", tuple(self.safe_rest_spots))
        object.__setattr__(self, "specs", MappingProxyType(dict(self.specs)))

    def spec(self, edge_id: str) -> EdgeSpec | None:
        """按边号取细则；不存在返回 None（调用方必须处理）。"""
        return self.specs.get(edge_id)

    def teleport_edges(self) -> tuple[EdgeSummary, ...]:
        """目录面里的传送边（瞬移类收益高但风险大，决策层单独定价）。"""
        return tuple(e for e in self.summary if e.kind == EdgeKind.TELEPORT)


# --------------------------------------------------------------------------------------
# 技能
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SkillKeySpec:
    """单个技能的按键与节流参数（由配置表生成，运行期只读）。"""

    key: str
    kind: SkillKind | str
    hold_mode: HoldMode | str
    hold_ms_range: tuple[int, int]
    release_grace_ms: int
    direction: str
    range_min_max: tuple[float, float]
    combo_steps: int
    jump_attack_prob: float
    requires_mob: bool
    mp_cost: float
    cd_ms: int

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "hold_ms_range", _as_int_pair("hold_ms_range", self.hold_ms_range)
        )
        object.__setattr__(
            self, "range_min_max", _as_float_pair("range_min_max", self.range_min_max)
        )


@dataclass(frozen=True, slots=True)
class SkillParamLedger:
    """参数账单：谁贡献了哪些数值、谁被跳过，一行可读输出用于排障。"""

    skill_id: str
    physics_signature: str
    geom_key: str
    physics_base: Mapping[str, float] = field(default_factory=dict)
    global_prior: Mapping[str, float] = field(default_factory=dict)
    skill_lib_residual: Mapping[str, float] = field(default_factory=dict)
    final_params: Mapping[str, float] = field(default_factory=dict)
    applied_sources: tuple[str, ...] = ()
    skipped_reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("physics_base", "global_prior", "skill_lib_residual", "final_params"):
            object.__setattr__(self, name, _freeze_float_map(getattr(self, name)))
        object.__setattr__(self, "applied_sources", tuple(self.applied_sources))
        object.__setattr__(self, "skipped_reasons", tuple(self.skipped_reasons))

    def format_one_line(self) -> str:
        """固定一行人类可读账单；键名排序保证同输入必得同字符串（可做回放断言）。"""

        def _fmt(m: Mapping[str, float]) -> str:
            if not m:
                return "-"
            return ",".join(f"{k}={m[k]:.3f}" for k in sorted(m))

        applied = "|".join(self.applied_sources) or "-"
        skipped = ";".join(self.skipped_reasons) or "-"
        return (
            f"ledger skill={self.skill_id} phys={self.physics_signature} geom={self.geom_key} "
            f"src={applied} skip={skipped} base={_fmt(self.physics_base)} "
            f"prior={_fmt(self.global_prior)} residual={_fmt(self.skill_lib_residual)} "
            f"final={_fmt(self.final_params)}"
        )


@dataclass(frozen=True, slots=True)
class SkillRequest:
    """决策层发给技能 FSM 的请求；target_* 为 None 表示由技能自行选目标。"""

    request_id: int
    skill_id: str
    spec: SkillKeySpec
    issued_at: float
    target_x: float | None = None
    target_mob_ids: tuple[int, ...] = ()
    deadline_at: float | None = None
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "target_mob_ids", _as_mob_id_tuple("target_mob_ids", self.target_mob_ids))


@dataclass(frozen=True, slots=True)
class SkillOutcome:
    """技能结束回报：原因码 + 三类异常显式标记 + 恢复提示（不是错误信息）。"""

    request_id: int
    skill_id: str
    reason_code: SkillExitReason | str
    finished_at: float
    timed_out: bool = False
    externally_interrupted: bool = False
    success: bool = False
    resume_hint: str = ""


# --------------------------------------------------------------------------------------
# 硬件安全壳
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class KeyPulse:
    """一次离散脉冲：delay_ms 后按下，保持 hold_ms 后释放。"""

    key: str
    delay_ms: int = 0
    hold_ms: int = 30


@dataclass(frozen=True, slots=True)
class ShellCommand:
    """下发给硬件安全壳的理想指令；cmd_id 幂等，重发不会二次执行。

    安全校验（构造期即拒绝，不留到运行期）：
    - ``charge_keys`` 必须 ⊆ ``desired_holds``：只有本指令真的按住的键才可能是 charge 语义；
    - ``hold_exempt_keys`` 必须 ⊆ ``charge_keys``：Longest-Hold 豁免只允许挂在 charge 语义上，
      否则任何上层都能把任意键标成“豁免”从而绕过看门狗（这是最危险的越权路径）；
    - ``pulses`` 的键不得与 ``desired_holds`` 重叠：同一键“既持续按住又定时脉冲”没有可判定语义，
      安全壳无法解释，构造期直接拒绝；
    - ``release_all=True`` 时必须全空（L2 短路：全部抬键不需要“同时按住什么”），非空即拒绝；
    - ``hold_exempt_keys`` 非空 ⇒ ``max_hold_guard_ms > 0``：``0`` 表示**未声明 guard**，
      而 charge 指令必须显式给非零 guard，否则“豁免只免误杀、不免硬上限”（L3）无从判定。
    """

    cmd_id: int
    priority: int
    desired_holds: tuple[str, ...] = ()
    pulses: tuple[KeyPulse, ...] = ()
    hold_exempt_keys: tuple[str, ...] = ()
    charge_keys: tuple[str, ...] = ()
    max_hold_guard_ms: int = 0
    release_all: bool = False
    trigger_source: TriggerSource | str = TriggerSource.SW_CMD
    raw_pin_level: int = 0
    issued_at: float = 0.0

    def __post_init__(self) -> None:
        holds = tuple(self.desired_holds)
        charge = tuple(self.charge_keys)
        exempt = tuple(self.hold_exempt_keys)
        pulses = tuple(self.pulses)
        object.__setattr__(self, "desired_holds", holds)
        object.__setattr__(self, "pulses", pulses)
        object.__setattr__(self, "charge_keys", charge)
        object.__setattr__(self, "hold_exempt_keys", exempt)

        # L2：release_all 是最高优先级的短路分支，先于其它所有规则判定
        if self.release_all:
            leftovers = [
                name
                for name, value in (
                    ("desired_holds", holds),
                    ("pulses", pulses),
                    ("charge_keys", charge),
                    ("hold_exempt_keys", exempt),
                )
                if value
            ]
            if leftovers:
                raise ValueError(f"release_all=True 时这些字段必须为空: {leftovers}")
            return

        overlap = sorted({p.key for p in pulses} & set(holds))
        if overlap:
            raise ValueError(
                "pulses 的键不得与 desired_holds 重叠（同一键既按住又脉冲没有可判定语义）: "
                f"{overlap}"
            )
        if not set(charge) <= set(holds):
            illegal = sorted(set(charge) - set(holds))
            raise ValueError(f"charge_keys 必须是 desired_holds 的子集，未按住的键: {illegal}")
        if not set(exempt) <= set(charge):
            illegal = sorted(set(exempt) - set(charge))
            raise ValueError(
                "hold_exempt_keys 只能豁免已声明为 charge 语义的键（豁免必须与蓄力绑定），"
                f"非法键: {illegal}"
            )
        if exempt and self.max_hold_guard_ms <= 0:
            raise ValueError(
                "hold_exempt_keys 非空时 max_hold_guard_ms 必须 > 0："
                "0 表示未声明 guard，而 charge 指令必须显式给非零 guard（豁免只免误杀，不免硬上限）"
            )
        if self.max_hold_guard_ms < 0:
            raise ValueError(f"max_hold_guard_ms 不得为负: {self.max_hold_guard_ms}")


@dataclass(frozen=True, slots=True)
class ShellFeedback:
    """安全壳回执：核心用它回填自身预测，并区分软指令与硬件安全触发。"""

    cmd_id: int
    received_at: float
    acked: bool
    applied_holds: tuple[str, ...] = ()
    released_keys: tuple[str, ...] = ()
    trigger_source: TriggerSource | str = TriggerSource.SW_CMD
    raw_pin_level: int = 0
    watchdog_expired: bool = False
    ack_latency_ms: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "applied_holds", tuple(self.applied_holds))
        object.__setattr__(self, "released_keys", tuple(self.released_keys))


# --------------------------------------------------------------------------------------
# 记忆 / 回放 / 单帧输出
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReplayRecord:
    """运行期唯一对外产物：带脏标记的回放记录，严禁直写长期库。"""

    schema_version: int
    session_id: str
    snapshot_seq: int
    captured_at: float
    map_id: str
    physics_signature: str
    geom_key: str
    dirty: bool
    dirty_reasons: tuple[str, ...]
    energy: float
    rest_state: RestState | str
    external_interference: bool
    rng_seed: int
    state_tag: str = ""
    active_edge_id: str | None = None

    def __post_init__(self) -> None:
        reasons = tuple(self.dirty_reasons)
        object.__setattr__(self, "dirty_reasons", reasons)

        # 空指纹等于“不知道这条样本是在哪套物理参数下产生的”，落盘后无法归桶也无法复现，
        # 因此在这里直接拒绝。未接线期间正确做法是**不产生 ReplayRecord**（由 runtime 分流）。
        signature = self.physics_signature
        if not isinstance(signature, str) or not signature.strip():
            raise ValueError(
                f"ReplayRecord.physics_signature 必须是非空字符串，实际 {signature!r}；"
                "物理未接线时不得生成 ReplayRecord（由 runtime 落盘入口跳过 replay_v2）"
            )
        object.__setattr__(self, "physics_signature", signature.strip())

        # 脏标记与原因是同一件事的两面：不能有脏样本没原因，也不能有原因却是干净样本。
        # 这两条一旦失守，consolidator 侧就无法判断“这条回放能不能进长期库”。
        if self.dirty and not reasons:
            raise ValueError("dirty=True 时 dirty_reasons 不得为空（脏样本必须可审计）")
        if not self.dirty and reasons:
            raise ValueError(f"dirty=False 时 dirty_reasons 必须为空，实际 {reasons!r}")


@dataclass(frozen=True, slots=True)
class StepOutput:
    """纯核心单帧输出：只有理想指令与可解释信息，不含任何副作用结果。"""

    ideal_cmd: ShellCommand | None
    ledger: SkillParamLedger | None
    active_edge_id: str | None
    state_tag: str


__all__ = [
    "SCHEMA_VERSION",
    "LocSource",
    "RestState",
    "EdgeKind",
    "SkillKind",
    "HoldMode",
    "SkillExitReason",
    "TriggerSource",
    "FramePacket",
    "MobEntity",
    "WorldState",
    "MotionPrediction",
    "WorldSnapshot",
    "EdgeSummary",
    "EdgePrecondition",
    "EdgeSpec",
    "SafeRestSpot",
    "EdgeBook",
    "SkillKeySpec",
    "SkillParamLedger",
    "SkillRequest",
    "SkillOutcome",
    "KeyPulse",
    "ShellCommand",
    "ShellFeedback",
    "ReplayRecord",
    "StepOutput",
]
