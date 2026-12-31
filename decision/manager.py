"""值班经理：把「只读黑板 + 只读路书」变成一条**有优先级**的理想指令，并走唯一出口下发。

优先级链（从高到低，上游命中即短路，下游无条件服从）：

    1. 生存/异常抢占：失焦 / 让权 / 空血 / 换图 / 物理指纹变化 → `release_all`
    2. 精力大周期：准备休息 / 休息中 → 去安全点或原地待命
    3. 战斗：有可见怪 + 射程内 + 不在冷却 → 下发技能请求
    4. 转场：当前平台 ≠ 目标平台 → 沿路书下一跳
    5. 待命：什么都不按（等价于松开）

三条不可谈判的实现约束：
- **唯一出口**：本模块只通过 `hardware_shell.dispatch.emit_command()` 下发指令，
  绝不直接调 `sender.send()`（守卫越界时会被自动降级成 `release_all`）；
- **不做世界外推**：坐标只读 `snapshot.world` / `snapshot.prediction`，不自己积分；
- **不排队**：任何“本帧做不了”的事情都直接返回失败/待命，绝不留到下一帧再喷出来。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from core.contracts import (
    EdgeBook,
    EdgeSpec,
    KeyPulse,
    MobEntity,
    ShellCommand,
    SkillExitReason,
    SkillKeySpec,
    SkillOutcome,
    SkillRequest,
    StepOutput,
    TriggerSource,
    WorldSnapshot,
)
from decision.blacklist import BlacklistBook
from decision.energy import EnergyManager
from hardware_shell.dispatch import CommandSender, emit_command
from humanize.modifier import HumanizeModifier
from roadbook import router

# --------------------------------------------------------------------------------------
# 指令优先级：只在“同帧多条普通指令”时生效，压不过 release_all（架构 §5.1 L2/L3）
# --------------------------------------------------------------------------------------

PRIO_SAFETY = 900
PRIO_REST = 400
PRIO_COMBAT = 300
PRIO_MOVE = 200
PRIO_IDLE = 50

# 失败拉黑时长：超时说明这条路真的走不通，拉黑久一点；前置条件失败多半是站位问题，短拉黑。
BLACKLIST_TIMEOUT_TTL_SEC = 8.0
BLACKLIST_PRECONDITION_TTL_SEC = 2.0

# 空血阈值：`hp_ratio` 为 0（或负）视为空血，必须立刻停手。
HP_EMPTY_RATIO = 0.0


class IntentView(Protocol):
    """技能意图的**结构视图**（只有按键字段，不带任何 FSM 内部状态）。

    这里是刻意不 `from skills.base import SkillIntent` 的：架构 §2 硬性约束 3 要求
    `decision` 不得 import `skills` 内部实现，只能通过 `SkillRequest` / `SkillOutcome`
    这类契约交互。用结构协议表达“我需要哪些字段”，既守住边界，又让测试可以塞假引擎。
    """

    desired_holds: tuple[str, ...]
    pulses: tuple[KeyPulse, ...]
    charge_keys: tuple[str, ...]
    hold_exempt_keys: tuple[str, ...]
    max_hold_guard_ms: int


class SkillTickView(Protocol):
    """单帧技能输出视图。"""

    intent: IntentView | None
    outcome: SkillOutcome | None
    active_skill_id: str | None


class SkillEnginePort(Protocol):
    """技能引擎端口：decision 只认这五个能力，具体实现（`skills.engine`）由 runtime 注入。"""

    @property
    def active_skill_id(self) -> str | None: ...

    def cooldown_remaining_ms(self, skill_id: str, now: float) -> float: ...

    def submit_edge(
        self,
        edge: EdgeSpec,
        *,
        now: float,
        target_x: float | None = None,
        deadline_at: float | None = None,
    ) -> tuple[SkillOutcome, ...]: ...

    def submit_skill(self, request: SkillRequest) -> tuple[SkillOutcome, ...]: ...

    def tick(self, snapshot: WorldSnapshot) -> SkillTickView: ...

    def abort(self, snapshot: WorldSnapshot, reason: SkillExitReason) -> SkillOutcome | None: ...


@dataclass(frozen=True, slots=True)
class DecisionPlan:
    """一帧的决策结论（谁赢、为什么赢、要执行哪条边/哪个技能）。"""

    kind: str
    tag: str
    priority: int
    edge: EdgeSpec | None = None
    skill: tuple[str, SkillKeySpec] | None = None
    target_x: float | None = None


def _coerce_reason(raw: SkillExitReason | str) -> SkillExitReason:
    """原因码收敛：契约允许 str，但决策层只按枚举分支（未知归 UNKNOWN）。"""
    if isinstance(raw, SkillExitReason):
        return raw
    try:
        return SkillExitReason(str(raw))
    except ValueError:
        return SkillExitReason.UNKNOWN


def _span_center(span: tuple[float, float]) -> float:
    return (float(span[0]) + float(span[1])) / 2.0


class DecisionManager:
    """单帧决策入口（纯内存、零 IO；`step()` 是唯一对外方法）。"""

    def __init__(
        self,
        *,
        book: EdgeBook,
        engine: SkillEnginePort,
        sender: CommandSender,
        target_platform: int | None = None,
        attack_skills: tuple[tuple[str, SkillKeySpec], ...] = (),
        humanize: HumanizeModifier | None = None,
        blacklist: BlacklistBook | None = None,
        energy: EnergyManager | None = None,
        cmd_id_start: int = 1,
    ) -> None:
        if cmd_id_start < 1:
            raise ValueError(f"cmd_id_start 必须 >= 1，实际 {cmd_id_start}")
        self._book = book
        self._engine = engine
        self._sender = sender
        self._target_platform = target_platform
        self._attack_skills = tuple(attack_skills)
        self._humanize = humanize
        self._blacklist = blacklist if blacklist is not None else BlacklistBook()
        self._energy = energy if energy is not None else EnergyManager()
        self._next_cmd_id = int(cmd_id_start)
        self._next_request_id = 1

    # ---- 只读视图 ----

    @property
    def book(self) -> EdgeBook:
        return self._book

    @property
    def engine(self) -> SkillEnginePort:
        return self._engine

    @property
    def blacklist(self) -> BlacklistBook:
        return self._blacklist

    @property
    def energy_state(self):
        return self._energy.state

    # ---- 主入口 ----

    def step(self, snapshot: WorldSnapshot) -> StepOutput:
        """计算并下发本帧指令；同快照 + 同种子必得同一条指令。"""
        now = float(snapshot.captured_at)
        safety_tag = self._safety_tag(snapshot)
        if safety_tag is not None:
            # 抢占优先级最高：先中止在跑的技能（留下可审计的 externally_interrupted 回报），
            # 再发全抬键。顺序不能反——先抬键再中止，中间可能又有一帧把键按回去。
            self._engine.abort(snapshot, SkillExitReason.ABORTED_BY_INTERRUPT)
            command = ShellCommand(
                cmd_id=self._take_cmd_id(),
                priority=PRIO_SAFETY,
                release_all=True,
                trigger_source=TriggerSource.SW_CMD,
                issued_at=now,
            )
            return self._emit(command, safety=True, state_tag=safety_tag, active_edge_id=None)

        at_rest_spot = self._rest_spot_on(snapshot) is not None
        energy = self._energy.update(snapshot, at_rest_spot=at_rest_spot)
        plan = self._plan(snapshot, energy.state, energy.wants_rest)
        self._apply_plan(plan, snapshot, now)

        tick = self._engine.tick(snapshot)
        if tick.outcome is not None:
            self._absorb((tick.outcome,), now)
        command = self._build_command(tick.intent, plan, now)
        active_edge_id = tick.active_skill_id
        if active_edge_id is None and plan.edge is not None:
            active_edge_id = plan.edge.edge_id
        return self._emit(
            command, safety=False, state_tag=plan.tag, active_edge_id=active_edge_id
        )

    # ---- 抢占判定 ----

    def _safety_tag(self, snapshot: WorldSnapshot) -> str | None:
        """生存/异常抢占：返回标签即表示本帧只允许全抬键。"""
        if not snapshot.window_focused:
            return "safety:unfocused"
        if snapshot.user_yielded:
            return "safety:yielded"
        if snapshot.hp_ratio is not None and float(snapshot.hp_ratio) <= HP_EMPTY_RATIO:
            return "safety:hp_empty"
        if snapshot.map_id != self._book.map_id:
            return "safety:map_changed"
        if (
            snapshot.physics_signature is not None
            and snapshot.physics_signature != self._book.physics_signature
        ):
            # 指纹变了说明物理参数已改：旧路书的窗口全部作废，必须重烘焙（架构 §3.1）
            return "safety:physics_changed"
        return None

    # ---- 规划 ----

    def _plan(self, snapshot: WorldSnapshot, state, wants_rest: bool) -> DecisionPlan:
        current = int(snapshot.world.platform_id)
        if wants_rest:
            return self._rest_plan(snapshot, current, state)
        combat = self._combat_plan(snapshot)
        if combat is not None:
            return combat
        if self._target_platform is not None and current != self._target_platform:
            edge = self._next_edge(snapshot, current, self._target_platform)
            if edge is None:
                return DecisionPlan("move", "move:no_route", PRIO_MOVE)
            return DecisionPlan(
                "move",
                f"move:{edge.edge_id}",
                PRIO_MOVE,
                edge=edge,
                target_x=_span_center(edge.landing_range),
            )
        return DecisionPlan("idle", "idle", PRIO_IDLE)

    def _rest_plan(self, snapshot: WorldSnapshot, current: int, state) -> DecisionPlan:
        """休息：已在安全点就原地待命，否则选最近的安全点走过去。"""
        if self._rest_spot_on(snapshot) is not None:
            return DecisionPlan("rest", f"rest:{_state_value(state)}", PRIO_REST)
        spot = self._pick_rest_spot(snapshot)
        if spot is None:
            return DecisionPlan("rest", f"rest:{_state_value(state)}|no_spot", PRIO_REST)
        if spot.platform_id == current:
            # 已经在安全点平台上：只需要站稳，不再选边（交给精力状态机的 at_rest_spot 判定）
            return DecisionPlan("rest", f"rest:{_state_value(state)}", PRIO_REST)
        edge = self._next_edge(snapshot, current, spot.platform_id)
        if edge is None:
            return DecisionPlan("rest", f"rest:{_state_value(state)}|no_route", PRIO_REST)
        return DecisionPlan(
            "rest",
            f"rest:move:{edge.edge_id}",
            PRIO_REST,
            edge=edge,
            target_x=_span_center(edge.landing_range),
        )

    def _combat_plan(self, snapshot: WorldSnapshot) -> DecisionPlan | None:
        """战斗：取最近的可见怪，按技能表顺序挑第一个“射程内且不在冷却”的技能。"""
        if not self._attack_skills or not snapshot.mobs:
            return None
        now = float(snapshot.captured_at)
        mob = self._nearest_mob(snapshot)
        if mob is None or mob.x is None:
            return None
        distance = abs(float(mob.x) - float(snapshot.world.world_x))
        for skill_id, spec in self._attack_skills:
            low, high = spec.range_min_max
            if high > 0.0 and distance > high:
                continue
            if low > 0.0 and distance < low:
                continue
            if self._engine.cooldown_remaining_ms(skill_id, now) > 0.0:
                continue
            return DecisionPlan(
                "combat",
                f"combat:{skill_id}",
                PRIO_COMBAT,
                skill=(skill_id, spec),
                target_x=float(mob.x),
            )
        return None

    def _nearest_mob(self, snapshot: WorldSnapshot) -> MobEntity | None:
        """最近的、x 可信的怪；同距离按 mob_id 升序（保证复现）。"""
        best: MobEntity | None = None
        best_key: tuple[float, int] | None = None
        x = float(snapshot.world.world_x)
        for mob in snapshot.mobs:
            if mob.x is None:
                continue
            key = (abs(float(mob.x) - x), int(mob.mob_id))
            if best_key is None or key < best_key:
                best, best_key = mob, key
        return best

    def _rest_spot_on(self, snapshot: WorldSnapshot):
        """角色当前是否站在安全休息点上。"""
        platform_id = int(snapshot.world.platform_id)
        for spot in self._book.safe_rest_spots:
            if spot.platform_id == platform_id:
                return spot
        return None

    def _pick_rest_spot(self, snapshot: WorldSnapshot):
        """挑最近的安全点；被拉黑的平台不选（并列按平台 id）。"""
        if not self._book.safe_rest_spots:
            return None
        blocked = self._blacklist.blocked_platforms(now=float(snapshot.captured_at))
        x = float(snapshot.world.world_x)
        candidates = [
            spot
            for spot in self._book.safe_rest_spots
            if spot.platform_id not in blocked
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda spot: (abs(spot.x - x), spot.platform_id))

    def _next_edge(self, snapshot: WorldSnapshot, current: int, goal: int) -> EdgeSpec | None:
        """沿路书取下一跳；拉黑集合会被严格尊重（不许抄近路绕过）。"""
        now = float(snapshot.captured_at)
        summary = router.next_edge(
            self._book,
            current,
            goal,
            blocked_edges=self._blacklist.blocked_keys(now=now),
            blocked_platforms=self._blacklist.blocked_platforms(now=now),
        )
        if summary is None:
            return None
        return self._book.spec(summary.edge_id)

    # ---- 执行 ----

    def _apply_plan(self, plan: DecisionPlan, snapshot: WorldSnapshot, now: float) -> None:
        """把计划下发为技能请求；同一个目标不重复受理（否则每帧都会抢占自己）。"""
        active = self._engine.active_skill_id
        if plan.edge is not None:
            if active == plan.edge.edge_id:
                return
            outcomes = self._engine.submit_edge(
                plan.edge, now=now, target_x=plan.target_x
            )
            self._absorb(outcomes, now)
            return
        if plan.skill is not None:
            skill_id, spec = plan.skill
            if active == skill_id:
                return
            request = SkillRequest(
                request_id=self._take_request_id(),
                skill_id=skill_id,
                spec=spec,
                issued_at=now,
                target_x=plan.target_x,
                reason=plan.kind,
            )
            outcomes = self._engine.submit_skill(request)
            self._absorb(outcomes, now)
            return
        # 待命/原地休息：不允许技能继续偷偷按键
        if active is not None:
            outcome = self._engine.abort(snapshot, SkillExitReason.ABORTED_BY_DECISION)
            if outcome is not None:
                self._absorb((outcome,), now)

    def _build_command(
        self, intent: IntentView | None, plan: DecisionPlan, now: float
    ) -> ShellCommand:
        """意图 → 指令：`cmd_id` 只在这一处分配（幂等键的唯一来源）。"""
        cmd_id = self._take_cmd_id()
        if intent is None:
            return ShellCommand(cmd_id=cmd_id, priority=plan.priority, issued_at=now)
        return ShellCommand(
            cmd_id=cmd_id,
            priority=plan.priority,
            desired_holds=intent.desired_holds,
            pulses=intent.pulses,
            charge_keys=intent.charge_keys,
            hold_exempt_keys=intent.hold_exempt_keys,
            max_hold_guard_ms=intent.max_hold_guard_ms,
            issued_at=now,
        )

    def _emit(
        self,
        command: ShellCommand,
        *,
        safety: bool,
        state_tag: str,
        active_edge_id: str | None,
    ) -> StepOutput:
        """拟人化 → `emit_command()`（唯一出口） → `StepOutput`。"""
        final = command
        if self._humanize is not None:
            final = self._humanize.apply(command, safety=safety)
        result = emit_command(final, sender=self._sender)
        tag = state_tag
        if result.released:
            # 守卫越界被安全壳降级成全抬键：标签必须显式留痕，便于回放定位
            tag = f"{tag}|degraded"
        return StepOutput(
            ideal_cmd=result.sent,
            ledger=None,  # 参数账单要等 M4 的 prior/residual 数据接入，当前不虚构
            active_edge_id=active_edge_id,
            state_tag=tag,
        )

    def _absorb(self, outcomes: tuple[SkillOutcome, ...], now: float) -> None:
        """吸收技能回报：成功即解封，失败按原因码打短期拉黑。"""
        for outcome in outcomes:
            if outcome is None:  # pragma: no cover - 防御 None 混入
                continue
            if outcome.success:
                self._blacklist.clear(outcome.skill_id)
                continue
            reason = _coerce_reason(outcome.reason_code)
            if reason is SkillExitReason.TIMEOUT:
                self._blacklist.mark(
                    outcome.skill_id,
                    now=now,
                    reason=f"超时: {outcome.resume_hint}",
                    ttl_sec=BLACKLIST_TIMEOUT_TTL_SEC,
                )
            elif reason is SkillExitReason.PRECONDITION_FAILED:
                self._blacklist.mark(
                    outcome.skill_id,
                    now=now,
                    reason=f"前置不满足: {outcome.resume_hint}",
                    ttl_sec=BLACKLIST_PRECONDITION_TTL_SEC,
                )

    # ---- 计数器 ----

    def _take_cmd_id(self) -> int:
        value = self._next_cmd_id
        self._next_cmd_id += 1
        return value

    def _take_request_id(self) -> int:
        value = self._next_request_id
        self._next_request_id += 1
        return value


def _state_value(state) -> str:
    """精力状态的可读值（枚举或字符串都接受，避免为日志专门转一次）。"""
    return getattr(state, "value", str(state))


__all__ = [
    "PRIO_SAFETY",
    "PRIO_REST",
    "PRIO_COMBAT",
    "PRIO_MOVE",
    "PRIO_IDLE",
    "BLACKLIST_TIMEOUT_TTL_SEC",
    "BLACKLIST_PRECONDITION_TTL_SEC",
    "HP_EMPTY_RATIO",
    "DecisionPlan",
    "DecisionManager",
]
