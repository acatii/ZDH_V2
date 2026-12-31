"""技能层公共契约：`SkillIntent`（技能对外的唯一产物）与 `AtomicSkill`（FSM 骨架）。

两条设计约束必须记住：

1. **技能不产生 `ShellCommand`**。技能只产出 `SkillIntent`（想按住什么、想点按什么、
   蓄力豁免谁、守卫窗口多大、是否结束），由 `decision` 统一赋 `cmd_id` 并走
   `hardware_shell.dispatch.emit_command()`。否则每个技能都能自己造指令，
   “唯一出口”这条安全边界立刻失效。
2. **技能不读时钟、不 sleep**。所有时间推进都取自 `WorldSnapshot.captured_at`，
   时间倒退视为严重错误（回放会直接分叉），立即抛错而不是悄悄接受。

按键名沿用固件口径（`docs/reference/firmware/leonardo_hid.ino`）：`left` / `right` / `up` /
`down` / `jump`，技能参数里的技能键（如 `attack`）由配置表给出。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Protocol

from core.contracts import (
    KeyPulse,
    SkillExitReason,
    SkillOutcome,
    SkillRequest,
    WorldSnapshot,
)

# 方向键名（与固件一致，禁止在别处另起名字）。
KEY_LEFT = "left"
KEY_RIGHT = "right"
KEY_UP = "up"
KEY_DOWN = "down"
KEY_JUMP = "jump"

# 方向判定的死区（px）：落点区间中心与起跳区间中心几乎重合时，不该按住任何方向键。
DIRECTION_DEADBAND_PX = 2.0


@dataclass(frozen=True, slots=True)
class SkillIntent:
    """技能本帧希望施加的按键意图（不含 `cmd_id`、优先级、触发源——那些属于 decision）。

    构造期强制三条与 `ShellCommand` 同源的不变式（提前到技能侧报错，排障时能直接定位到技能）：
    - `charge_keys ⊆ desired_holds`：没按住的键不可能是蓄力；
    - `hold_exempt_keys ⊆ charge_keys`：豁免必须与蓄力绑定；
    - `done=True ⇔ outcome is not None`：结束必须带原因码，带原因码必须结束。
    """

    desired_holds: tuple[str, ...] = ()
    pulses: tuple[KeyPulse, ...] = ()
    charge_keys: tuple[str, ...] = ()
    hold_exempt_keys: tuple[str, ...] = ()
    max_hold_guard_ms: int = 0
    done: bool = False
    outcome: SkillOutcome | None = None

    def __post_init__(self) -> None:
        holds = tuple(str(k) for k in self.desired_holds)
        charge = tuple(str(k) for k in self.charge_keys)
        exempt = tuple(str(k) for k in self.hold_exempt_keys)
        pulses = tuple(self.pulses)
        object.__setattr__(self, "desired_holds", holds)
        object.__setattr__(self, "pulses", pulses)
        object.__setattr__(self, "charge_keys", charge)
        object.__setattr__(self, "hold_exempt_keys", exempt)

        if not set(charge) <= set(holds):
            raise ValueError(
                f"charge_keys 必须是 desired_holds 的子集，未按住的键: {sorted(set(charge) - set(holds))}"
            )
        if not set(exempt) <= set(charge):
            raise ValueError(
                "hold_exempt_keys 只能豁免本帧已声明蓄力的键，"
                f"非法键: {sorted(set(exempt) - set(charge))}"
            )
        overlap = sorted({p.key for p in pulses} & set(holds))
        if overlap:
            raise ValueError(
                f"pulses 的键不得与 desired_holds 重叠（同一键既按住又脉冲没有可判定语义）: {overlap}"
            )
        if self.max_hold_guard_ms < 0:
            raise ValueError(f"max_hold_guard_ms 不得为负: {self.max_hold_guard_ms}")
        if exempt and self.max_hold_guard_ms <= 0:
            raise ValueError("hold_exempt_keys 非空时必须显式给非零 guard（0 表示未声明）")
        if self.done != (self.outcome is not None):
            raise ValueError(
                f"done({self.done}) 与 outcome({self.outcome!r}) 必须同时成立："
                "结束必须带原因码，带原因码必须结束"
            )

    @property
    def is_idle(self) -> bool:
        """本帧不想动任何键（等价于“松开”）。"""
        return not (self.desired_holds or self.pulses)


# 空闲意图（复用一个实例，避免 60Hz 反复构造）。
IDLE_INTENT = SkillIntent()


class Skill(Protocol):
    """技能 FSM 的最小接口：进入 / 逐帧推进 / 中止。

    `blocks_jump()` 是空中锁定的唯一入口：`drop_down` 落地前禁止任何跳跃类指令排队，
    由引擎在受理阶段调用，技能内部不得自行排队（排队会在落地后一次喷出，轨迹瞬间失控）。
    """

    @property
    def skill_id(self) -> str: ...

    @property
    def request_id(self) -> int: ...

    def enter(self, snapshot: WorldSnapshot) -> None: ...

    def tick(self, snapshot: WorldSnapshot) -> SkillIntent: ...

    def abort(self, snapshot: WorldSnapshot, reason: SkillExitReason) -> SkillOutcome: ...

    def blocks_jump(self, now: float) -> bool: ...


class AtomicSkill:
    """FSM 骨架：管好时间基准、结束原因码与时间单调性，子类只写 `tick`。"""

    def __init__(
        self,
        *,
        request_id: int,
        skill_id: str,
        issued_at: float,
        deadline_at: float | None = None,
    ) -> None:
        if isinstance(request_id, bool) or not isinstance(request_id, int):
            raise TypeError("request_id 必须是 int")
        if not isinstance(skill_id, str) or not skill_id:
            raise ValueError("skill_id 不得为空")
        if not math.isfinite(float(issued_at)):
            raise ValueError(f"非法 issued_at: {issued_at!r}")
        self._request_id = request_id
        self._skill_id = skill_id
        self._issued_at = float(issued_at)
        self._deadline_at = None if deadline_at is None else float(deadline_at)
        self._started_at: float | None = None
        self._last_at: float | None = None
        self._finished = False

    # ---- 只读身份 ----

    @property
    def request_id(self) -> int:
        return self._request_id

    @property
    def skill_id(self) -> str:
        return self._skill_id

    @property
    def started_at(self) -> float | None:
        """实际开始执行的帧时间（由 `enter()` 记录，不是 `issued_at`）。"""
        return self._started_at

    @property
    def finished(self) -> bool:
        return self._finished

    # ---- 生命周期 ----

    def enter(self, snapshot: WorldSnapshot) -> None:
        """记录开始时间；重复 enter 属于调度错误，直接拒绝。"""
        if self._started_at is not None:
            raise RuntimeError(f"技能 {self._skill_id} 重复 enter（FSM 只允许进入一次）")
        now = float(snapshot.captured_at)
        if not math.isfinite(now):
            raise ValueError(f"非法快照时间: {snapshot.captured_at!r}")
        self._started_at = now
        self._last_at = now

    def advance(self, snapshot: WorldSnapshot) -> float:
        """推进到本帧时间并返回“已运行多久”，同时校验时间单调不回退。"""
        now = float(snapshot.captured_at)
        if not math.isfinite(now):
            raise ValueError(f"非法快照时间: {snapshot.captured_at!r}")
        if self._started_at is None:
            raise RuntimeError(f"技能 {self._skill_id} 未 enter 就 tick（调度顺序错误）")
        if self._last_at is not None and now < self._last_at:
            raise ValueError(
                f"快照时间倒退: {now} < {self._last_at}（回放必须单调递增，否则轨迹会分叉）"
            )
        self._last_at = now
        if self._finished:
            raise RuntimeError(f"技能 {self._skill_id} 已结束却仍在 tick（引擎必须立即清理）")
        return now - self._started_at

    def deadline_passed(self, snapshot: WorldSnapshot) -> bool:
        """请求级截止时间（`SkillRequest.deadline_at`）是否已过。"""
        if self._deadline_at is None:
            return False
        return float(snapshot.captured_at) > self._deadline_at

    def timeout_passed(self, now: float, timeout_sec: float) -> bool:
        """本技能已运行时长是否超过 `timeout_sec`。"""
        if self._started_at is None:
            return False
        return (now - self._started_at) > float(timeout_sec)

    # ---- 结束 ----

    def make_outcome(
        self,
        snapshot: WorldSnapshot,
        reason: SkillExitReason,
        *,
        success: bool = False,
        timed_out: bool = False,
        externally_interrupted: bool = False,
        resume_hint: str = "",
    ) -> SkillOutcome:
        """产出结束回报；同一技能只允许结束一次。"""
        if self._finished:
            raise RuntimeError(f"技能 {self._skill_id} 重复结束")
        self._finished = True
        return SkillOutcome(
            request_id=self._request_id,
            skill_id=self._skill_id,
            reason_code=reason,
            finished_at=float(snapshot.captured_at),
            timed_out=timed_out,
            externally_interrupted=externally_interrupted,
            success=success,
            resume_hint=resume_hint,
        )

    def finish(
        self,
        snapshot: WorldSnapshot,
        reason: SkillExitReason,
        *,
        success: bool = False,
        timed_out: bool = False,
        resume_hint: str = "",
    ) -> SkillIntent:
        """结束并返回“本帧什么都不按”的终态意图（松手由 decision 转成空指令）。"""
        outcome = self.make_outcome(
            snapshot, reason, success=success, timed_out=timed_out, resume_hint=resume_hint
        )
        return SkillIntent(done=True, outcome=outcome)

    def abort(self, snapshot: WorldSnapshot, reason: SkillExitReason) -> SkillOutcome:
        """被决策层中止（不是错误）：必须带 `externally_interrupted=True` 供脏标记使用。"""
        return self.make_outcome(
            snapshot,
            reason,
            externally_interrupted=reason
            in (SkillExitReason.ABORTED_BY_DECISION, SkillExitReason.ABORTED_BY_INTERRUPT),
            resume_hint="被抢占中止，可重新下发请求",
        )

    def blocks_jump(self, now: float) -> bool:
        """默认不阻塞跳跃；只有 `drop_down` 的空中锁定需要覆盖。"""
        return False

    # ---- 工具 ----

    @staticmethod
    def request_of(request: SkillRequest) -> tuple[int, str, float, float | None]:
        """从 `SkillRequest` 拆出 FSM 需要的四个基本量（避免子类各自重复拆包）。"""
        return (
            int(request.request_id),
            str(request.skill_id),
            float(request.issued_at),
            None if request.deadline_at is None else float(request.deadline_at),
        )


def direction_key(dx: float) -> str | None:
    """按水平位移给方向键；死区内返回 None（不许“顺手按一下方向”）。"""
    value = float(dx)
    if not math.isfinite(value):
        raise ValueError(f"非法水平位移: {dx!r}")
    if value > DIRECTION_DEADBAND_PX:
        return KEY_RIGHT
    if value < -DIRECTION_DEADBAND_PX:
        return KEY_LEFT
    return None


def span_center(span: tuple[float, float]) -> float:
    """区间中心。"""
    return (float(span[0]) + float(span[1])) / 2.0


__all__ = [
    "KEY_LEFT",
    "KEY_RIGHT",
    "KEY_UP",
    "KEY_DOWN",
    "KEY_JUMP",
    "DIRECTION_DEADBAND_PX",
    "IDLE_INTENT",
    "Skill",
    "SkillIntent",
    "AtomicSkill",
    "direction_key",
    "span_center",
]
