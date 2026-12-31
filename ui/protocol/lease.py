"""Dashboard 心跳租约客户端（全系统唯一租约的 UI 侧）。

对应 ``docs/UI_AND_OVERLAY_SPEC.md`` §3.3。这里只放**纯状态机**：

- 250ms 续租、2500ms 宽限（``config.timing.DASHBOARD_LEASE_GRACE_SEC``，单一口径）；
- 不做定时器、不开线程、不读时钟——``now``（单调秒）一律由调用方传入，
  这样 M1 的 Controller 用 QTimer 驱动，自检与回放也能直接复现；
- Overlay / 回放查看器**不得**实例化本类（spec §3.3「Overlay 无租约」）。

失败语义（spec §3.3）：宽限过期 ⇒ 引擎自行软停，UI 侧进入 ``LOST``，
且**不自动恢复**——必须重新 ``claim`` 后由用户点「启动」。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from config.timing import DASHBOARD_LEASE_GRACE_SEC
from ui.protocol.messages import (
    RENEW_SEQ_MAX,
    CommandIdGenerator,
    CommandMessage,
    CommandKind,
    EngineEvent,
    EventKind,
    now_ns,
)

# 续租周期：spec §3.3 拍板 250ms（4Hz）。
# 说明：宽限值属于时间常量真相源 ``config/timing.py``；续租周期是 UI 侧行为参数，
# 等 M1 联调时再统一下沉到 config（本轮禁止改 config/，故先收口在这里，不散落裸数字）。
DASHBOARD_LEASE_RENEW_INTERVAL_SEC = 0.25

# 一个宽限窗口内至少能发出 3 次续租，否则一次 UI 卡顿就会误判失联。
_MIN_RENEWS_PER_GRACE = 3

if DASHBOARD_LEASE_RENEW_INTERVAL_SEC * _MIN_RENEWS_PER_GRACE > DASHBOARD_LEASE_GRACE_SEC:
    raise RuntimeError(
        "续租周期与宽限不匹配："
        f"{DASHBOARD_LEASE_RENEW_INTERVAL_SEC}s x {_MIN_RENEWS_PER_GRACE} > "
        f"{DASHBOARD_LEASE_GRACE_SEC}s，一次界面卡顿就会误判失联"
    )


class LeaseState(str, Enum):
    """租约状态机。``LOST`` 是“引擎已经软停”的 UI 侧视图，不是可继续续租的状态。"""

    IDLE = "idle"
    CLAIMING = "claiming"
    HELD = "held"
    LOST = "lost"


@dataclass(frozen=True, slots=True)
class LeaseSnapshot:
    """给状态栏/诊断抽屉用的只读快照（不可变，可直接跨线程传）。"""

    state: LeaseState
    lease_id: str
    renew_seq: int
    last_granted_at: float | None
    last_renew_at: float | None
    busy_since: float | None
    busy_reason: str

    @property
    def is_held(self) -> bool:
        """是否处于“引擎认为界面还活着”的状态。"""
        return self.state is LeaseState.HELD


class LeaseClient:
    """唯一租约的持有者。一个 UI 进程只允许存在一个实例（架构约束，非本类强制）。"""

    __slots__ = (
        "_lease_id",
        "_ui_pid",
        "_cmd_ids",
        "_state",
        "_renew_seq",
        "_granted_at",
        "_renew_at",
        "_busy_since",
        "_busy_reason",
    )

    def __init__(self, lease_id: str, ui_pid: int, cmd_ids: CommandIdGenerator) -> None:
        if not isinstance(lease_id, str) or not lease_id.strip():
            raise ValueError("lease_id 必须是非空字符串（建议用 uuid4，便于引擎侧区分双开界面）")
        if isinstance(ui_pid, bool) or not isinstance(ui_pid, int) or ui_pid <= 0:
            raise ValueError(f"ui_pid 必须是正整数，实际 {ui_pid!r}")
        self._lease_id = lease_id
        self._ui_pid = ui_pid
        self._cmd_ids = cmd_ids
        self._state = LeaseState.IDLE
        self._renew_seq = 0
        self._granted_at: float | None = None
        self._renew_at: float | None = None
        self._busy_since: float | None = None
        self._busy_reason = ""

    # ---------------------------------------------------------------- 只读属性

    @property
    def lease_id(self) -> str:
        """租约标识（引擎侧据此拒绝第二个 UI 抢占）。"""
        return self._lease_id

    @property
    def state(self) -> LeaseState:
        """当前状态（不含时间推进，时间推进请调 ``poll``）。"""
        return self._state

    @property
    def renew_seq(self) -> int:
        """已发出的续租序号（每次成功 claim 后从 0 重新计数）。"""
        return self._renew_seq

    def snapshot(self, now: float) -> LeaseSnapshot:
        """取只读快照；会先按 ``now`` 推进一次失联判定。"""
        self.poll(now)
        return LeaseSnapshot(
            state=self._state,
            lease_id=self._lease_id,
            renew_seq=self._renew_seq,
            last_granted_at=self._granted_at,
            last_renew_at=self._renew_at,
            busy_since=self._busy_since,
            busy_reason=self._busy_reason,
        )

    # ---------------------------------------------------------------- 命令构造

    def claim(self, now: float) -> CommandMessage:
        """构造 ``lease.claim``。

        只在 ``IDLE`` / ``LOST`` 下合法：``CLAIMING`` 表示上一条还在等回执，
        ``HELD`` 时重复 claim 会被引擎判成 ``lease.busy``（等于自己把自己锁在门外）。
        """
        if self._state is LeaseState.CLAIMING:
            raise RuntimeError("上一条 lease.claim 还在等引擎回执，不要重复发送")
        if self._state is LeaseState.HELD:
            raise RuntimeError("租约已被本界面持有，重复 claim 会触发引擎 lease.busy")
        self._state = LeaseState.CLAIMING
        self._renew_seq = 0
        self._renew_at = None
        self._busy_reason = ""
        return CommandMessage(
            cmd_id=self._cmd_ids.next(),
            kind=CommandKind.LEASE_CLAIM,
            payload={"lease_id": self._lease_id, "ui_pid": self._ui_pid},
            ts_mono_ns=now_ns(lambda: now),
        )

    def renew(self, now: float) -> CommandMessage | None:
        """按需构造 ``lease.renew``；未持有或未到 250ms 时返回 ``None``。

        返回 ``None`` 是正常路径（QTimer 每 50~100ms 触一次也不会多发）。
        """
        if self.poll(now) is not LeaseState.HELD:
            return None
        if not self.renew_due(now):
            return None
        if self._renew_seq >= RENEW_SEQ_MAX:
            raise RuntimeError("lease.renew 的 seq 已达 uint32 上限：请重启界面进程")
        self._renew_seq += 1
        self._renew_at = now
        return CommandMessage(
            cmd_id=self._cmd_ids.next(),
            kind=CommandKind.LEASE_RENEW,
            payload={"lease_id": self._lease_id, "seq": self._renew_seq},
            ts_mono_ns=now_ns(lambda: now),
        )

    def release(self, now: float) -> CommandMessage | None:
        """构造 ``lease.release``（正常退出时调用，让引擎立刻软停，不等 2.5s）。"""
        if self._state not in (LeaseState.HELD, LeaseState.CLAIMING):
            return None
        self._state = LeaseState.IDLE
        self._granted_at = None
        self._renew_at = None
        return CommandMessage(
            cmd_id=self._cmd_ids.next(),
            kind=CommandKind.LEASE_RELEASE,
            payload={"lease_id": self._lease_id},
            ts_mono_ns=now_ns(lambda: now),
        )

    # ---------------------------------------------------------------- 状态推进

    def renew_due(self, now: float) -> bool:
        """是否已到下一次续租时刻（距上次续租 >= 250ms）。"""
        reference = self._renew_at if self._renew_at is not None else self._granted_at
        if reference is None:
            return False
        return now - reference >= DASHBOARD_LEASE_RENEW_INTERVAL_SEC

    def poll(self, now: float) -> LeaseState:
        """按 ``now`` 推进失联判定，返回最新状态。

        判定基准是**最近一次续租发出的时刻**（引擎侧看 ``last_seen_mono``，
        收到续租就刷新，所以两侧口径一致）。
        """
        if self._state is LeaseState.HELD and self._elapsed(now) > DASHBOARD_LEASE_GRACE_SEC:
            self._state = LeaseState.LOST
        return self._state

    def remaining_before_softstop(self, now: float) -> float | None:
        """距离引擎软停还剩多少秒（``None`` = 当前不持有租约，倒计时无意义）。

        状态栏用它做琥珀色倒计时；值为 0 时界面必须显示「已安全暂停」。
        """
        if self.poll(now) is not LeaseState.HELD:
            return None
        return max(0.0, DASHBOARD_LEASE_GRACE_SEC - self._elapsed(now))

    def handle_event(self, event: EngineEvent, now: float) -> bool:
        """处理引擎回执；命中租约相关事件返回 ``True``（其余事件交回 Controller）。"""
        kind = event.kind
        if kind is EventKind.LEASE_GRANTED:
            self._state = LeaseState.HELD
            self._granted_at = now
            self._renew_at = None
            self._busy_since = None
            self._busy_reason = ""
            return True
        if kind is EventKind.LEASE_BUSY:
            # 禁止抢占：别的界面持有租约时只能退回 IDLE，由用户决定要不要关掉另一个界面。
            self._state = LeaseState.IDLE
            self._busy_since = now
            reason = event.payload.get("reason")
            self._busy_reason = reason if isinstance(reason, str) and reason else "另一个界面正持有租约"
            return True
        if kind is EventKind.LEASE_RELEASED:
            self._state = LeaseState.IDLE
            self._granted_at = None
            self._renew_at = None
            return True
        return False

    # ---------------------------------------------------------------- 内部

    def _elapsed(self, now: float) -> float:
        reference = self._renew_at if self._renew_at is not None else self._granted_at
        if reference is None:
            return 0.0
        return now - reference


__all__ = [
    "DASHBOARD_LEASE_GRACE_SEC",
    "DASHBOARD_LEASE_RENEW_INTERVAL_SEC",
    "LeaseState",
    "LeaseSnapshot",
    "LeaseClient",
]
