"""技能引擎：唯一持有「当前正在执行的原子技能」，负责受理、抢占、冷却与空中锁定。

为什么需要这一层而不是让 decision 直接 new 技能：
1. **同一时刻只允许一个原子技能**。允许并存就会出现“走路技能和攻击技能同时按住方向键”的
   组合态，`ShellCommand` 的键集合无法调和，最终表现为角色抽筋；
2. **抢占语义只有一处实现**：新请求到达 → 先 `abort()` 旧技能（原因码
   `ABORTED_BY_DECISION` + `externally_interrupted=True`，供 replay 打脏标记）→ 再受理新的；
3. **空中锁定必须集中在受理侧**：`drop_down` 落地前收到跳跃类请求要立刻拒绝，
   如果拿去排队，会在落地瞬间一次喷出，轨迹直接失控。

引擎不读时钟：受理用调用方给的 `now`，推进用 `snapshot.captured_at`。
拒绝也**必须给出 `SkillOutcome`**（带原因码），不允许静默丢弃请求——否则 decision 会以为
技能还在跑，一直空等。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from core.contracts import (
    EdgeKind,
    EdgeSpec,
    SkillExitReason,
    SkillOutcome,
    SkillRequest,
    WorldSnapshot,
)
from core.random_source import RandomSource
from skills.attack import make_attack_skill
from skills.base import AtomicSkill, SkillIntent
from skills.motion import make_motion_skill

# 空中锁定期间被拒绝的跳跃类边类型。
_JUMPY_EDGE_KINDS = frozenset(
    {EdgeKind.JUMP_UP, EdgeKind.JUMP_ACROSS, EdgeKind.DROP_DOWN}
)


@dataclass(frozen=True, slots=True)
class SkillTick:
    """单帧技能输出：意图 + （可能同时出现的）结束回报 + 当前技能 id。"""

    intent: SkillIntent | None
    outcome: SkillOutcome | None = None
    active_skill_id: str | None = None

    @property
    def idle(self) -> bool:
        """本帧没有任何技能在跑（decision 应当发空指令松开全部按键）。"""
        return self.intent is None


def _reject(
    *, request_id: int, skill_id: str, now: float, reason: SkillExitReason, hint: str
) -> SkillOutcome:
    """构造一个“从未真正执行”的结束回报（受理阶段被拒）。"""
    return SkillOutcome(
        request_id=request_id,
        skill_id=skill_id,
        reason_code=reason,
        finished_at=float(now),
        success=False,
        resume_hint=hint,
    )


class SkillEngine:
    """原子技能调度器（纯内存、零 IO、可离线回放）。"""

    def __init__(self, *, rng: RandomSource) -> None:
        self._rng = rng
        self._active: AtomicSkill | None = None
        self._entered = False
        self._next_request_id = 1
        self._last_finished_at: dict[str, float] = {}
        self._cd_ms: dict[str, float] = {}

    # ---- 只读视图 ----

    @property
    def rng(self) -> RandomSource:
        return self._rng

    @property
    def active_skill_id(self) -> str | None:
        return None if self._active is None else self._active.skill_id

    @property
    def is_idle(self) -> bool:
        return self._active is None

    def cooldown_remaining_ms(self, skill_id: str, now: float) -> float:
        """该技能剩余冷却（毫秒）；未在冷却返回 0。"""
        last = self._last_finished_at.get(skill_id)
        if last is None:
            return 0.0
        cd = float(self._cd_ms.get(skill_id, 0.0))
        return max(0.0, cd - (float(now) - last) * 1000.0)

    # ---- 受理 ----

    def submit_edge(
        self,
        edge: EdgeSpec,
        *,
        now: float,
        target_x: float | None = None,
        deadline_at: float | None = None,
    ) -> tuple[SkillOutcome, ...]:
        """受理一条边（走/跳/爬/下跳）；返回被本次受理中止的旧技能回报。"""
        request_id = self._take_request_id()
        blocked = self._air_lock_reject(
            edge_id=edge.edge_id, kind=EdgeKind(edge.kind), now=now, request_id=request_id
        )
        if blocked is not None:
            return (blocked,)
        aborted = self._abort_active(now, SkillExitReason.ABORTED_BY_DECISION)
        try:
            skill = make_motion_skill(
                edge,
                request_id=request_id,
                issued_at=float(now),
                target_x=target_x,
                deadline_at=deadline_at,
            )
        except ValueError as exc:
            rejected = _reject(
                request_id=request_id,
                skill_id=edge.edge_id,
                now=now,
                reason=SkillExitReason.PRECONDITION_FAILED,
                hint=str(exc),
            )
            return aborted + (rejected,)
        self._activate(skill, now)
        return aborted

    def submit_skill(self, request: SkillRequest) -> tuple[SkillOutcome, ...]:
        """受理一次技能请求（带冷却与空中锁定校验）。"""
        now = float(request.issued_at)
        blocked = self._air_lock_reject(
            edge_id=request.skill_id, kind=None, now=now, request_id=request.request_id
        )
        if blocked is not None:
            return (blocked,)
        if request.deadline_at is not None and now > float(request.deadline_at):
            return (
                _reject(
                    request_id=request.request_id,
                    skill_id=request.skill_id,
                    now=now,
                    reason=SkillExitReason.TIMEOUT,
                    hint="请求到达时已过截止时间",
                ),
            )
        remaining = self.cooldown_remaining_ms(request.skill_id, now)
        if remaining > 0.0:
            return (
                _reject(
                    request_id=request.request_id,
                    skill_id=request.skill_id,
                    now=now,
                    reason=SkillExitReason.COOLDOWN,
                    hint=f"技能仍在冷却，剩余 {remaining:.0f}ms",
                ),
            )
        aborted = self._abort_active(now, SkillExitReason.ABORTED_BY_DECISION)
        try:
            skill = make_attack_skill(request, rng=self._rng)
        except ValueError as exc:
            rejected = _reject(
                request_id=request.request_id,
                skill_id=request.skill_id,
                now=now,
                reason=SkillExitReason.PRECONDITION_FAILED,
                hint=str(exc),
            )
            return aborted + (rejected,)
        self._cd_ms[request.skill_id] = float(request.spec.cd_ms)
        self._activate(skill, now)
        return aborted

    # ---- 推进 ----

    def tick(self, snapshot: WorldSnapshot) -> SkillTick:
        """推进当前技能；结束的那一帧同时返回意图与回报（松手要靠这一帧的意图）。"""
        if self._active is None:
            return SkillTick(intent=None, outcome=None, active_skill_id=None)
        skill = self._active
        if not self._entered:
            skill.enter(snapshot)
            self._entered = True
        intent = skill.tick(snapshot)
        if intent.done:
            outcome = intent.outcome
            self._active = None
            self._entered = False
            if outcome is not None:
                self._last_finished_at[outcome.skill_id] = float(outcome.finished_at)
            return SkillTick(
                intent=intent, outcome=outcome, active_skill_id=outcome.skill_id if outcome else None
            )
        return SkillTick(intent=intent, outcome=None, active_skill_id=skill.skill_id)

    def abort(self, snapshot: WorldSnapshot, reason: SkillExitReason) -> SkillOutcome | None:
        """外部中止（失焦/让权/换图）：没有在跑的技能返回 None。"""
        if self._active is None:
            return None
        skill = self._active
        if not self._entered:
            # 还没推进过一帧就被中止：没有 elapsed 语义，直接用快照时间回报
            skill.enter(snapshot)
            self._entered = True
        outcome = skill.abort(snapshot, reason)
        self._active = None
        self._entered = False
        self._last_finished_at[outcome.skill_id] = float(outcome.finished_at)
        return outcome

    # ---- 内部 ----

    def _take_request_id(self) -> int:
        value = self._next_request_id
        self._next_request_id += 1
        return value

    def _activate(self, skill: AtomicSkill, now: float) -> None:
        if not math.isfinite(float(now)):
            raise ValueError(f"非法受理时间: {now!r}")
        self._active = skill
        self._entered = False

    def _abort_active(self, now: float, reason: SkillExitReason) -> tuple[SkillOutcome, ...]:
        """抢占：旧技能必须留下 `externally_interrupted=True` 的回报。"""
        if self._active is None:
            return ()
        skill = self._active
        outcome = SkillOutcome(
            request_id=skill.request_id,
            skill_id=skill.skill_id,
            reason_code=reason,
            finished_at=float(now),
            externally_interrupted=True,
            success=False,
            resume_hint="被新的技能请求抢先，已中止",
        )
        self._active = None
        self._entered = False
        if skill.started_at is not None:
            self._last_finished_at[skill.skill_id] = float(now)
        return (outcome,)

    def _air_lock_reject(
        self,
        *,
        edge_id: str,
        kind: EdgeKind | None,
        now: float,
        request_id: int | None = None,
    ) -> SkillOutcome | None:
        """空中锁定：跳跃类请求在锁定窗口内直接拒绝（不排队）。

        `kind=None` 表示技能请求（可能自带跳攻），一律按跳跃类处理——宁可多拒一次，
        也不让跳跃键在落地瞬间插进下落轨迹里。
        """
        if self._active is None:
            return None
        if kind is not None and kind not in _JUMPY_EDGE_KINDS:
            return None
        if not self._active.blocks_jump(now):
            return None
        return _reject(
            request_id=request_id if request_id is not None else 0,
            skill_id=edge_id,
            now=now,
            reason=SkillExitReason.PRECONDITION_FAILED,
            hint="空中锁定中（drop_down 未落地），跳跃类请求不予排队",
        )


__all__ = ["SkillTick", "SkillEngine"]
