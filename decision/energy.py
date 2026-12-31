"""精力大周期：`ACTIVE → REST_PENDING → RESTING → RECOVERING → ACTIVE`。

为什么用大周期而不是“一低就休息”：打怪收益是连续的，频繁进出休息点会让角色在两点之间
来回跑（抖动），实际效率比一直打还低。所以规定：低于 `REST_ENTER` 才**准备**休息，必须
回到安全点站稳才开始，恢复到 `REST_EXIT` 才算养好，之后再停留 `DWELL` 秒才重新上岗。

三条实现约束：
1. **不读时钟**：所有时间来自 `snapshot.captured_at`（回放必须逐帧一致）；
2. **能量只读 `snapshot.energy`**：本模块不自己积分能量（能量由 world_model 唯一写入，
   否则又会出现第二真相源）；
3. **绝不自行移动**：本模块只输出状态与“想不想休息”，去哪里休息由 decision 的选边逻辑决定。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from core.contracts import RestState, WorldSnapshot

# 进入“准备休息”的能量阈值（0..1）：低于它说明继续打会进入不可恢复区。
ENERGY_REST_ENTER = 0.30

# 结束休息的能量阈值：必须回到这个水平才算养好，避免 0.3 上下反复横跳。
ENERGY_REST_EXIT = 0.85

# 判定“站稳”的速度阈值（px/s）：还在滑行时进休息点会滑出去，所以要求先停稳。
REST_STILL_VX_PX = 6.0

# 恢复满之后的停留时长（秒）：给“人”一点喘息，也避免 0.85 处一秒内反复切换状态。
REST_DWELL_SEC = 0.5


@dataclass(frozen=True, slots=True)
class EnergyDecision:
    """一帧的精力结论（状态 + 是否要休息 + 为什么）。"""

    state: RestState
    wants_rest: bool
    at_rest_spot: bool
    reason: str


class EnergyManager:
    """精力大周期状态机（纯内存、零 IO、时间由快照驱动）。"""

    def __init__(
        self,
        *,
        rest_enter: float = ENERGY_REST_ENTER,
        rest_exit: float = ENERGY_REST_EXIT,
        still_vx: float = REST_STILL_VX_PX,
        dwell_sec: float = REST_DWELL_SEC,
    ) -> None:
        if not (0.0 <= rest_enter < rest_exit <= 1.0):
            raise ValueError(
                f"精力阈值必须满足 0 <= rest_enter < rest_exit <= 1，实际 {rest_enter}, {rest_exit}"
            )
        if still_vx < 0 or dwell_sec < 0:
            raise ValueError("still_vx / dwell_sec 不得为负")
        self._rest_enter = float(rest_enter)
        self._rest_exit = float(rest_exit)
        self._still_vx = float(still_vx)
        self._dwell_sec = float(dwell_sec)
        self._state = RestState.ACTIVE
        self._resting_since: float | None = None
        self._recovered_at: float | None = None

    # ---- 只读视图 ----

    @property
    def state(self) -> RestState:
        return self._state

    @property
    def wants_rest(self) -> bool:
        return self._state in (RestState.REST_PENDING, RestState.RESTING)

    def reset(self) -> None:
        """换图/重启会话时复位（由 runtime 调用，运行期不自行复位）。"""
        self._state = RestState.ACTIVE
        self._resting_since = None
        self._recovered_at = None

    # ---- 推进 ----

    def update(self, snapshot: WorldSnapshot, *, at_rest_spot: bool) -> EnergyDecision:
        """按本帧快照推进状态机。

        `at_rest_spot` 由 decision 判定（角色是否站在 `EdgeBook.safe_rest_spots` 上）——
        安全点属于路书知识，不属于精力模型。
        """
        now = float(snapshot.captured_at)
        if not math.isfinite(now):
            raise ValueError(f"非法快照时间: {snapshot.captured_at!r}")
        energy = float(snapshot.energy)
        if not math.isfinite(energy):
            raise ValueError(f"非法能量值: {snapshot.energy!r}")
        still = abs(float(snapshot.world.vx)) <= self._still_vx
        reason = ""

        if self._state is RestState.ACTIVE:
            if energy <= self._rest_enter:
                self._state = RestState.REST_PENDING
                reason = f"能量 {energy:.2f} <= {self._rest_enter:.2f}，准备休息"

        elif self._state is RestState.REST_PENDING:
            if energy > self._rest_exit:
                self._state = RestState.ACTIVE
                reason = f"能量已恢复到 {energy:.2f}，取消休息"
            elif at_rest_spot and still:
                self._state = RestState.RESTING
                self._resting_since = now
                reason = "已到安全休息点并站稳，开始回复"
            else:
                reason = "前往安全休息点" if not at_rest_spot else "等待站稳"

        elif self._state is RestState.RESTING:
            if energy >= self._rest_exit:
                self._state = RestState.RECOVERING
                self._recovered_at = now
                reason = f"能量回到 {energy:.2f}，进入恢复确认"
            else:
                reason = f"回复中（{energy:.2f}）"

        else:  # RECOVERING
            since = self._recovered_at if self._recovered_at is not None else now
            if now - since >= self._dwell_sec:
                self._state = RestState.ACTIVE
                self._resting_since = None
                self._recovered_at = None
                reason = "休息结束，重新上岗"
            else:
                reason = "恢复确认中"

        return EnergyDecision(
            state=self._state,
            wants_rest=self.wants_rest,
            at_rest_spot=bool(at_rest_spot),
            reason=reason,
        )


__all__ = [
    "ENERGY_REST_ENTER",
    "ENERGY_REST_EXIT",
    "REST_STILL_VX_PX",
    "REST_DWELL_SEC",
    "EnergyDecision",
    "EnergyManager",
]
