"""原子动作技能：走 / 跳上 / 跳越 / 爬绳 / 下跳。

三者都只吃 `EdgeSpec`（烘焙产物），**不读物理表**：物理量在阶段 A 已经固化成
`takeoff_window` / `landing_range` / `expected_airtime_sec` / `timeout_sec`，
运行期若再解一次抛体，就等于让技能层持有第二份物理真相（且 60Hz 下没必要）。

方向从几何推导而不是从平台坐标推导：`落地区间中心 - 起跳区间中心` 的符号决定按左还是按右。
这样技能层不需要知道地图长什么样，只依赖边契约本身。

**起跳点不在窗口内怎么办**：先自己走过去，再执行动作。
烘焙出的 `takeoff_window` 是“允许起跳的水平区间”，而角色往往刚走完上一条边、停在平台另一头。
如果在这里直接报 `PRECONDITION_FAILED`，决策层就会反复重试同一条边，永远走不动。
因此 `EdgeSkill` 内建“靠近”阶段：不在窗口内就朝窗口方向按住方向键，进入窗口后才起跳/上绳。
真正会失败的前置条件只有一个：**角色根本不在该边的起点平台上**（说明选边错了）。

`drop_down` 的三段时序（顺序敏感，常量全部来自 `config/timing.py`）：
    t∈[0, 0.10s)              ① 只按住「下」
    t∈[0.10s, 0.16s)          ② 「下」不放，点按「跳」（一次性，绝不重复）
    t∈[0.16s, 0.24s)          ③ 继续按住「下」，保证穿过平台而不是原地小跳
    t≥0.24s                   ④ 松开全部键，等待落地；空中锁定到 0.25s
时间起点是**动作段真正开始的时刻**（进入起跳窗口那一帧），不是技能受理时刻——否则“先走位
0.3 秒”会把三段时序直接吃掉。
"""

from __future__ import annotations

from config.timing import (
    DROP_AIR_LOCK_SEC,
    DROP_JUMP_MS,
    DROP_POST_JUMP_SEC,
    DROP_PRESS_SEC,
    DROP_TOTAL_SEC,
    KEY_TAP_MS,
)
from core.contracts import EdgeKind, EdgeSpec, KeyPulse, SkillExitReason, WorldSnapshot
from skills.base import (
    KEY_DOWN,
    KEY_JUMP,
    KEY_LEFT,
    KEY_RIGHT,
    KEY_UP,
    AtomicSkill,
    SkillIntent,
    direction_key,
    span_center,
)

# 起跳点校验容差（px）：感知有误差，贴着窗口边界一像素就判“还没到”会让角色在边上抖。
TAKEOFF_CHECK_TOLERANCE_PX = 2.0

# 靠近阶段的死区（px）：防止在窗口边界左右横跳（按住方向键的启停惯性会来回越过边界）。
APPROACH_DEADBAND_PX = 1.0

# drop_down 阶段边界（秒）：由实测片段常量派生，禁止另写数字。
_DROP_JUMP_AT_SEC = DROP_PRESS_SEC
_DROP_PHASE3_AT_SEC = DROP_PRESS_SEC + DROP_JUMP_MS / 1000.0

# 自检：阶段边界之和必须与 timing.py 的 DROP_TOTAL_SEC 一致，
# 否则“技能里的三段”与“常量表里的三段”会悄悄漂移（0.24s 与 0.25s 的经典事故）。
if abs((_DROP_PHASE3_AT_SEC + DROP_POST_JUMP_SEC) - DROP_TOTAL_SEC) > 1e-9:  # pragma: no cover
    raise RuntimeError(
        "skills/motion.py 的 drop_down 阶段边界之和与 config.timing.DROP_TOTAL_SEC 不一致"
    )


def _contains(span: tuple[float, float], value: float, tolerance: float = 0.0) -> bool:
    """闭区间包含判定（带容差）。"""
    return float(span[0]) - tolerance <= float(value) <= float(span[1]) + tolerance


class EdgeSkill(AtomicSkill):
    """以「一条边」为执行对象的技能基类：方向推导、平台归属校验、靠近阶段。"""

    #: 该类技能对应的边类型（子类必须覆盖，用于工厂分派与自检）。
    KIND: EdgeKind = EdgeKind.WALK

    def __init__(
        self,
        edge: EdgeSpec,
        *,
        request_id: int,
        issued_at: float,
        target_x: float | None = None,
        deadline_at: float | None = None,
    ) -> None:
        super().__init__(
            request_id=request_id,
            skill_id=edge.edge_id,
            issued_at=issued_at,
            deadline_at=deadline_at,
        )
        self._edge = edge
        self._target_x = None if target_x is None else float(target_x)
        self._direction = direction_key(
            span_center(edge.landing_range) - span_center(edge.takeoff_window)
        )
        self._blocked_reason: str | None = None

    # ---- 只读视图 ----

    @property
    def edge(self) -> EdgeSpec:
        return self._edge

    @property
    def direction(self) -> str | None:
        """本边需要按住的方向键（竖直类边为 None）。"""
        return self._direction

    @property
    def target_x(self) -> float | None:
        """调用方给的期望停止坐标（仅用于日志/排障；真正的停止条件永远看落地区间）。"""
        return self._target_x

    # ---- 生命周期 ----

    def enter(self, snapshot: WorldSnapshot) -> None:
        super().enter(snapshot)
        if int(snapshot.world.platform_id) != int(self._edge.src_platform):
            self._blocked_reason = (
                f"角色当前平台 {snapshot.world.platform_id} 不是边 {self._edge.edge_id} 的"
                f"起点平台 {self._edge.src_platform}"
            )

    def approach_intent(self, snapshot: WorldSnapshot) -> SkillIntent | None:
        """不在起跳窗口内就先走过去；已在窗口内返回 None（由子类接管动作）。"""
        x = float(snapshot.world.world_x)
        lo, hi = self._edge.takeoff_window
        if _contains(self._edge.takeoff_window, x, TAKEOFF_CHECK_TOLERANCE_PX):
            return None
        if x < lo - APPROACH_DEADBAND_PX:
            return SkillIntent(desired_holds=(KEY_RIGHT,))
        if x > hi + APPROACH_DEADBAND_PX:
            return SkillIntent(desired_holds=(KEY_LEFT,))
        return None

    def _finish_if_blocked(self, snapshot: WorldSnapshot) -> SkillIntent | None:
        """明确不可执行（不在起点平台）：直接失败并给恢复提示，不硬跳。"""
        if self._blocked_reason is None:
            return None
        reason = self._blocked_reason
        self._blocked_reason = None
        return self.finish(
            snapshot,
            SkillExitReason.PRECONDITION_FAILED,
            resume_hint=reason,
        )

    def _expired(self, snapshot: WorldSnapshot, timeout_sec: float) -> SkillIntent | None:
        """截止时间/超时判定（两者语义不同：deadline 由决策层给，timeout 由边自身给）。"""
        if self.deadline_passed(snapshot):
            return self.finish(
                snapshot,
                SkillExitReason.TIMEOUT,
                timed_out=True,
                resume_hint="请求已过截止时间",
            )
        if self.timeout_passed(float(snapshot.captured_at), timeout_sec):
            return self.finish(
                snapshot,
                SkillExitReason.TIMEOUT,
                timed_out=True,
                resume_hint=f"边 {self._edge.edge_id} 超过烘焙超时 {timeout_sec:.3f}s",
            )
        return None


class WalkSkill(EdgeSkill):
    """沿同高平台走到落点区间（按住方向键，靠游戏自身的加减速）。"""

    KIND = EdgeKind.WALK

    def tick(self, snapshot: WorldSnapshot) -> SkillIntent:
        self.advance(snapshot)
        blocked = self._finish_if_blocked(snapshot)
        if blocked is not None:
            return blocked
        expired = self._expired(snapshot, self._edge.timeout_sec)
        if expired is not None:
            return expired
        x = float(snapshot.world.world_x)
        lo, hi = self._edge.landing_range
        if self._direction == "right" and x >= lo:
            return self.finish(snapshot, SkillExitReason.COMPLETED, success=True)
        if self._direction == "left" and x <= hi:
            return self.finish(snapshot, SkillExitReason.COMPLETED, success=True)
        if self._direction is None:
            # 起跳窗口与落地区间中心重合：已经在目标上，不必按键
            return self.finish(snapshot, SkillExitReason.COMPLETED, success=True)
        return SkillIntent(desired_holds=(self._direction,))


class JumpSkill(EdgeSkill):
    """原地起跳 / 助跑跳越：点一次「跳」，滞空期按住方向，落到目标平台即完成。"""

    KIND = EdgeKind.JUMP_UP

    def __init__(
        self,
        edge: EdgeSpec,
        *,
        request_id: int,
        issued_at: float,
        target_x: float | None = None,
        deadline_at: float | None = None,
    ) -> None:
        super().__init__(
            edge,
            request_id=request_id,
            issued_at=issued_at,
            target_x=target_x,
            deadline_at=deadline_at,
        )
        self._jump_sent = False

    def tick(self, snapshot: WorldSnapshot) -> SkillIntent:
        self.advance(snapshot)
        blocked = self._finish_if_blocked(snapshot)
        if blocked is not None:
            return blocked
        expired = self._expired(snapshot, self._edge.timeout_sec)
        if expired is not None:
            return expired
        if int(snapshot.world.platform_id) == int(self._edge.dst_platform):
            return self.finish(snapshot, SkillExitReason.COMPLETED, success=True)

        if not self._jump_sent:
            approach = self.approach_intent(snapshot)
            if approach is not None:
                return approach
            self._jump_sent = True
            # 跳跃键只点一次：长按会变成大跳，重复点按会打断腾空轨迹
            return SkillIntent(
                desired_holds=self._air_holds(),
                pulses=(KeyPulse(key=KEY_JUMP, delay_ms=0, hold_ms=KEY_TAP_MS),),
            )
        return SkillIntent(desired_holds=self._air_holds())

    def _air_holds(self) -> tuple[str, ...]:
        return () if self._direction is None else (self._direction,)


class ClimbSkill(EdgeSkill):
    """爬上梯子/绳索：先走位上绳，再全程按住「上」，到达目标平台即完成。"""

    KIND = EdgeKind.CLIMB_UP

    def tick(self, snapshot: WorldSnapshot) -> SkillIntent:
        self.advance(snapshot)
        blocked = self._finish_if_blocked(snapshot)
        if blocked is not None:
            return blocked
        expired = self._expired(snapshot, self._edge.timeout_sec)
        if expired is not None:
            return expired
        if int(snapshot.world.platform_id) == int(self._edge.dst_platform):
            return self.finish(snapshot, SkillExitReason.COMPLETED, success=True)
        approach = self.approach_intent(snapshot)
        if approach is not None:
            return approach
        return SkillIntent(desired_holds=(KEY_UP,))


class DropDownSkill(EdgeSkill):
    """三段下跳：下 → 下+跳 → 下，之后松手等落地；落地前禁止任何跳跃类指令。"""

    KIND = EdgeKind.DROP_DOWN

    def __init__(
        self,
        edge: EdgeSpec,
        *,
        request_id: int,
        issued_at: float,
        target_x: float | None = None,
        deadline_at: float | None = None,
    ) -> None:
        super().__init__(
            edge,
            request_id=request_id,
            issued_at=issued_at,
            target_x=target_x,
            deadline_at=deadline_at,
        )
        self._jump_sent = False
        self._seq_started_at: float | None = None

    @property
    def effective_timeout_sec(self) -> float:
        """实际超时：`DROP_TOTAL_SEC` 是**下限**（不许在动作段没走完时就判超时）。"""
        return max(DROP_TOTAL_SEC, float(self._edge.timeout_sec))

    @property
    def sequence_started_at(self) -> float | None:
        """三段时序真正的起点（进入起跳窗口那一帧）。"""
        return self._seq_started_at

    def blocks_jump(self, now: float) -> bool:
        """空中锁定：动作段开始后 0.25s 内任何跳跃类请求都必须被拒（不排队）。"""
        if self._seq_started_at is None:
            return False
        return float(now) < self._seq_started_at + DROP_AIR_LOCK_SEC

    def tick(self, snapshot: WorldSnapshot) -> SkillIntent:
        now = float(snapshot.captured_at)
        self.advance(snapshot)
        blocked = self._finish_if_blocked(snapshot)
        if blocked is not None:
            return blocked
        expired = self._expired(snapshot, self.effective_timeout_sec)
        if expired is not None:
            return expired
        if int(snapshot.world.platform_id) == int(self._edge.dst_platform):
            return self.finish(snapshot, SkillExitReason.COMPLETED, success=True)

        if self._seq_started_at is None:
            approach = self.approach_intent(snapshot)
            if approach is not None:
                return approach
            self._seq_started_at = now

        elapsed = now - float(self._seq_started_at)
        if elapsed < _DROP_JUMP_AT_SEC:
            # ① 先按住「下」，让游戏进入下跳待判定状态
            return SkillIntent(desired_holds=(KEY_DOWN,))
        if elapsed < _DROP_PHASE3_AT_SEC:
            # ② 「下」保持中，点按「跳」（只发一次）
            if not self._jump_sent:
                self._jump_sent = True
                return SkillIntent(
                    desired_holds=(KEY_DOWN,),
                    pulses=(KeyPulse(key=KEY_JUMP, delay_ms=0, hold_ms=int(DROP_JUMP_MS)),),
                )
            return SkillIntent(desired_holds=(KEY_DOWN,))
        if elapsed < DROP_TOTAL_SEC:
            # ③ 跳起后继续按住「下」，保证穿越当前平台
            return SkillIntent(desired_holds=(KEY_DOWN,))
        # ④ 动作段结束：全部松开，等落地（落地判定走 platform_id）
        return SkillIntent()


_MOTION_SKILLS: dict[EdgeKind, type[EdgeSkill]] = {
    EdgeKind.WALK: WalkSkill,
    EdgeKind.JUMP_UP: JumpSkill,
    EdgeKind.JUMP_ACROSS: JumpSkill,
    EdgeKind.CLIMB_UP: ClimbSkill,
    EdgeKind.DROP_DOWN: DropDownSkill,
}


def make_motion_skill(
    edge: EdgeSpec,
    *,
    request_id: int,
    issued_at: float,
    target_x: float | None = None,
    deadline_at: float | None = None,
) -> EdgeSkill:
    """按边类型造技能；`teleport` 在 M2 没有原子实现，显式拒绝而不是假装能跳。"""
    kind = EdgeKind(edge.kind)
    cls = _MOTION_SKILLS.get(kind)
    if cls is None:
        raise ValueError(
            f"边 {edge.edge_id} 的类型 {kind.value} 在 M2 没有原子技能实现"
            "（teleport 需等 teleport_dist 标定后再接入）"
        )
    return cls(
        edge,
        request_id=request_id,
        issued_at=issued_at,
        target_x=target_x,
        deadline_at=deadline_at,
    )


__all__ = [
    "TAKEOFF_CHECK_TOLERANCE_PX",
    "APPROACH_DEADBAND_PX",
    "EdgeSkill",
    "WalkSkill",
    "JumpSkill",
    "ClimbSkill",
    "DropDownSkill",
    "make_motion_skill",
]
