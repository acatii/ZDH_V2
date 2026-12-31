"""进攻类技能：`tap` / `hold` / `charge` 三语义 + 连击步进（CD 由引擎统一管）。

三语义与 `ShellCommand` 的对应关系（架构 §5，不得自行发挥）：
- `tap`    → `pulses=[KeyPulse(key, hold_ms=…)]`，由安全壳按时长自动松手；
- `hold`   → `desired_holds=(key,)` + 非零 `max_hold_guard_ms`，下一次指令改写时松开；
- `charge` → `desired_holds` + `charge_keys` + `hold_exempt_keys=(key,)`，
             **豁免只免普通键 Longest-Hold 误杀，不免链路看门狗与单键硬上限**。

非阻塞蓄力：`charge` 的“等蓄力完成”不是 `sleep`，而是逐帧比较
`snapshot.captured_at - started_at` 与 `hold_ms`；蓄力期间照常返回意图，
外部随时可以抢占（抢占走 `abort()`，并标记 `externally_interrupted`）。

随机只用于“保持时长”和“是否跳攻”，一律走注入的 `RandomSource`（带种子），
且**只在 `enter()` 抽一次**——60Hz 里每帧抽样会让同种子回放因帧数不同而分叉。
"""

from __future__ import annotations

from config.timing import COMBO_STEP_GAP_MS, KEY_TAP_MS
from core.contracts import (
    HoldMode,
    KeyPulse,
    SkillExitReason,
    SkillRequest,
    SkillKeySpec,
    WorldSnapshot,
)
from core.random_source import RandomSource
from hardware_shell.guard import HoldGuardError, plan_hold_guard
from skills.base import KEY_JUMP, AtomicSkill, SkillIntent, direction_key

# `mp_cost` 的量纲约定：与 `mp_ratio` 同为 0..1 的占比；超过 1 视为“绝对值口径”，
# 运行期无法判定（不知道 MP 上限），因此**不做拦截**——宁可不判，也不误杀所有技能。
_MP_RATIO_MAX = 1.0

# 蓄力守卫需求的兜底拆分阈值：`plan_hold_guard()` 超过上限会抛错（要求拆段而非降上限）。
_DEFAULT_RELEASE_GRACE_MS = 80


class AttackSkill(AtomicSkill):
    """一次技能请求（可能是多段连击）的 FSM。"""

    def __init__(self, request: SkillRequest, *, rng: RandomSource) -> None:
        request_id, skill_id, issued_at, deadline_at = self.request_of(request)
        super().__init__(
            request_id=request_id,
            skill_id=skill_id,
            issued_at=issued_at,
            deadline_at=deadline_at,
        )
        self._request = request
        self._spec: SkillKeySpec = request.spec
        self._rng = rng
        self._hold_ms = 0
        self._guard_ms = 0
        self._jump_attack = False
        self._step = 0
        self._step_at = 0.0
        self._blocked_reason: str | None = None

    # ---- 只读视图 ----

    @property
    def request(self) -> SkillRequest:
        return self._request

    @property
    def hold_ms(self) -> int:
        """本实例抽到的保持时长（毫秒），可审计。"""
        return self._hold_ms

    @property
    def with_jump_attack(self) -> bool:
        """本次是否叠加了跳攻（概率命中）。"""
        return self._jump_attack

    @property
    def hold_mode(self) -> HoldMode:
        return HoldMode(self._spec.hold_mode)

    # ---- 生命周期 ----

    def enter(self, snapshot: WorldSnapshot) -> None:
        super().enter(snapshot)
        lo, hi = self._spec.hold_ms_range
        low = max(1, int(lo))
        high = max(low, int(hi))
        # 抽样顺序固定：先保持时长、再跳攻概率。顺序变=同种子不同结果。
        self._hold_ms = self._rng.randint(low, high)
        self._jump_attack = self._rng.chance(float(self._spec.jump_attack_prob))
        if self.hold_mode in (HoldMode.HOLD, HoldMode.CHARGE):
            grace = int(self._spec.release_grace_ms)
            if grace < 0:
                raise ValueError(f"release_grace_ms 不得为负: {grace}")
            try:
                self._guard_ms = plan_hold_guard(self._hold_ms, grace)
            except HoldGuardError as exc:
                # 守卫需求超上限：按架构要求“拆段”，不降上限。这里直接失败并给建议。
                self._blocked_reason = f"蓄力时长超出守卫上限，请拆段执行：{exc}"
        self._step_at = float(snapshot.captured_at)

    def tick(self, snapshot: WorldSnapshot) -> SkillIntent:
        """推进一帧；`advance()` 返回“已运行多久”，是蓄力/保持判定的唯一时间量。"""
        elapsed = self.advance(snapshot)
        return self._tick_impl(snapshot, elapsed)

    # ---- 内部 ----

    def _tick_impl(self, snapshot: WorldSnapshot, elapsed: float) -> SkillIntent:
        blocked = self._check_blocked(snapshot)
        if blocked is not None:
            return blocked
        guarded = self._check_request_gates(snapshot)
        if guarded is not None:
            return guarded
        if self.deadline_passed(snapshot):
            return self.finish(
                snapshot, SkillExitReason.TIMEOUT, timed_out=True, resume_hint="请求已过截止时间"
            )
        mode = self.hold_mode
        if mode is HoldMode.TAP:
            return self._tick_tap(snapshot)
        return self._tick_hold_like(snapshot, elapsed, charge=mode is HoldMode.CHARGE)

    def _check_blocked(self, snapshot: WorldSnapshot) -> SkillIntent | None:
        if self._blocked_reason is None:
            return None
        reason = self._blocked_reason
        self._blocked_reason = None
        return self.finish(snapshot, SkillExitReason.PRECONDITION_FAILED, resume_hint=reason)

    def _check_request_gates(self, snapshot: WorldSnapshot) -> SkillIntent | None:
        """目标 / MP / 射程三项前置校验（任一不过就直接结束，不空转按键）。"""
        spec = self._spec
        mobs = snapshot.mobs
        if spec.requires_mob:
            wanted = set(self._request.target_mob_ids)
            if wanted:
                hit = any(mob.mob_id in wanted for mob in mobs)
            else:
                hit = bool(mobs)
            if not hit:
                return self.finish(
                    snapshot, SkillExitReason.NO_TARGET, resume_hint="当前帧没有可用目标"
                )
        if snapshot.mp_ratio is not None and 0.0 < float(spec.mp_cost) <= _MP_RATIO_MAX:
            if float(snapshot.mp_ratio) < float(spec.mp_cost):
                return self.finish(
                    snapshot, SkillExitReason.LOW_MP, resume_hint="MP 不足，等待回复"
                )
        target_x = self._request.target_x
        range_max = float(spec.range_min_max[1])
        if target_x is not None and range_max > 0.0:
            distance = abs(float(target_x) - float(snapshot.world.world_x))
            if distance > range_max:
                return self.finish(
                    snapshot,
                    SkillExitReason.PRECONDITION_FAILED,
                    resume_hint=f"目标距离 {distance:.1f}px 超出射程 {range_max:.1f}px",
                )
        return None

    def _direction(self, snapshot: WorldSnapshot) -> str | None:
        """面向目标的方向键：技能键与移动键同名时无法同时移动与攻击，交由调用方拒绝。"""
        target_x = self._request.target_x
        if target_x is None:
            return None
        return direction_key(float(target_x) - float(snapshot.world.world_x))

    def _pulse_intent(self, snapshot: WorldSnapshot) -> SkillIntent:
        """一个连击步的意图：可选“先跳再打”，两段脉冲键不同、时间不重叠。"""
        direction = self._direction(snapshot)
        if direction is not None and direction == self._spec.key:
            return self.finish(
                snapshot,
                SkillExitReason.PRECONDITION_FAILED,
                resume_hint=f"技能键 {self._spec.key} 与移动方向键同名，无法同时移动与攻击",
            )
        holds = () if direction is None else (direction,)
        pulses: list[KeyPulse] = []
        if self._jump_attack and self._step == 1:
            pulses.append(KeyPulse(key=KEY_JUMP, delay_ms=0, hold_ms=KEY_TAP_MS))
            pulses.append(
                KeyPulse(key=self._spec.key, delay_ms=KEY_TAP_MS, hold_ms=self._hold_ms)
            )
        else:
            pulses.append(KeyPulse(key=self._spec.key, delay_ms=0, hold_ms=self._hold_ms))
        return SkillIntent(desired_holds=holds, pulses=tuple(pulses))

    def _tick_tap(self, snapshot: WorldSnapshot) -> SkillIntent:
        """点按连击：每一步点一次，步间隔 `COMBO_STEP_GAP_MS`，走满步数即完成。"""
        now = float(snapshot.captured_at)
        if self._step == 0:
            self._step = 1
            self._step_at = now
            return self._pulse_intent(snapshot)
        if (now - self._step_at) * 1000.0 < COMBO_STEP_GAP_MS:
            direction = self._direction(snapshot)
            return SkillIntent(desired_holds=() if direction is None else (direction,))
        if self._step >= max(1, int(self._spec.combo_steps)):
            return self.finish(snapshot, SkillExitReason.COMPLETED, success=True)
        self._step += 1
        self._step_at = now
        return self._pulse_intent(snapshot)

    def _tick_hold_like(
        self, snapshot: WorldSnapshot, elapsed: float, *, charge: bool
    ) -> SkillIntent:
        """按住 / 蓄力：保持到 `hold_ms` 结束再松手（逐帧比较，不 sleep、不阻塞）。"""
        key = self._spec.key
        direction = self._direction(snapshot)
        if direction is not None and direction == key:
            return self.finish(
                snapshot,
                SkillExitReason.PRECONDITION_FAILED,
                resume_hint=f"技能键 {key} 与移动方向键同名，无法同时移动与攻击",
            )
        if elapsed * 1000.0 >= float(self._hold_ms):
            # 保持时长已到：本帧松手（不带任何键），技能完成
            return self.finish(snapshot, SkillExitReason.COMPLETED, success=True)
        holds = (key,) if direction is None else (direction, key)
        if charge:
            return SkillIntent(
                desired_holds=holds,
                charge_keys=(key,),
                hold_exempt_keys=(key,),
                max_hold_guard_ms=self._guard_ms,
            )
        return SkillIntent(desired_holds=holds, max_hold_guard_ms=self._guard_ms)


def make_attack_skill(request: SkillRequest, *, rng: RandomSource) -> AttackSkill:
    """工厂：集中校验技能键的合法性，避免每处调用各写一遍。"""
    key = str(request.spec.key or "").strip()
    if not key:
        raise ValueError(f"技能 {request.skill_id} 的键名为空，无法下发")
    if len(key) > 16:
        raise ValueError(f"技能键名过长（{key!r}），疑似配置错误")
    if int(request.spec.combo_steps) < 1 and request.spec.hold_mode == HoldMode.TAP:
        raise ValueError(f"技能 {request.skill_id} 的 combo_steps 必须 >= 1")
    return AttackSkill(request, rng=rng)


__all__ = ["AttackSkill", "make_attack_skill"]
