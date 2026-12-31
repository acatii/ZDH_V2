"""输入让权安全状态机（L0~L3）骨架：只做判定与动作编排，不碰任何 Win32 调用。

铁律（写死在本模块，不留给调用方"顺手"）：
1. **先全松键，再改状态**：任何升档动作序列的首个动作必须是 ``RELEASE_ALL``；
   若先改状态，松键指令会被自己的闸门过滤掉，等于没有松键。
2. **默认绝不强抢焦点**：``allow_refocus_foreground=False`` 时本模块永不产出 ``REQUEST_REFOCUS``。
3. **L2/L3 不自动恢复**：只能由人工 ``manual_reset()`` 降档；L1 才允许"触发源消失 + 稳定窗口"后自动回 L0。
4. **降档不产生松键**：松键只在升档或显式 ``force_release()`` 时发生，避免无意义的指令洪泛。

时间一律由调用方传入（单调秒），本模块不读时钟、不开线程 —— 便于用假时间做穷举单测。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, IntEnum
from typing import Iterable

from capture.config import SafetyConfig


class SafetyLevel(IntEnum):
    """安全等级：数值单调，比较即"谁更严"。"""

    L0 = 0
    """正常运行。"""

    L1 = 1
    """软暂停：立刻全松键，采集继续，允许自动恢复。"""

    L2 = 2
    """硬暂停：全松键且必须人工确认才能恢复。"""

    L3 = 3
    """熔断：全松键后停机（进程级收尾）。"""


class Trigger(str, Enum):
    """触发源。分级由 ``TRIGGER_LEVEL`` 固定，调用方无权自行指定等级。"""

    FOCUS_LOST = "focus_lost"
    WINDOW_MINIMIZED = "window_minimized"
    HUMAN_INPUT = "human_input"
    ESC_PRESSED = "esc_pressed"
    BLACK_SCREEN = "black_screen"
    FRAME_TOO_OLD = "frame_too_old"
    FPS_LOW = "fps_low"
    RESOLUTION_CHANGED = "resolution_changed"
    TARGET_GONE = "target_gone"
    SOURCE_LOST = "source_lost"
    EXTERNAL_STOP = "external_stop"
    USER_ESTOP = "user_estop"
    HANG = "hang"


# 固定分级表：L1 为一过性/可恢复，L2 为必须人工介入，L3 为链路死亡。
TRIGGER_LEVEL: dict[Trigger, SafetyLevel] = {
    Trigger.FOCUS_LOST: SafetyLevel.L1,
    Trigger.WINDOW_MINIMIZED: SafetyLevel.L1,
    Trigger.HUMAN_INPUT: SafetyLevel.L1,
    Trigger.BLACK_SCREEN: SafetyLevel.L1,
    Trigger.FRAME_TOO_OLD: SafetyLevel.L1,
    Trigger.FPS_LOW: SafetyLevel.L1,
    Trigger.RESOLUTION_CHANGED: SafetyLevel.L1,
    Trigger.EXTERNAL_STOP: SafetyLevel.L1,
    # 目标窗口/进程消失（私服掉线、客户端崩溃、玩家关窗）：这是**预期内的高频事件**，
    # 因此落 L1 软暂停（立刻全松键 + 允许目标回来后自动恢复），而不是 L2。
    # 若落 L2，一次掉线就要人工点「启动」才恢复，且会把整条降级链打死（见 capture/frame.py
    # 的 GrabStatus.TARGET_GONE 说明）。真正的"链路全死"仍由 SOURCE_LOST 保持 L2。
    Trigger.TARGET_GONE: SafetyLevel.L1,
    Trigger.ESC_PRESSED: SafetyLevel.L2,
    Trigger.USER_ESTOP: SafetyLevel.L2,
    Trigger.SOURCE_LOST: SafetyLevel.L2,
    Trigger.HANG: SafetyLevel.L3,
}


class ActionKind(str, Enum):
    """状态机产出的动作种类；执行顺序由本模块保证，调用方不得重排。"""

    RELEASE_ALL = "release_all"
    SET_LEVEL = "set_level"
    REQUEST_REFOCUS = "request_refocus"
    ALERT = "alert"


@dataclass(frozen=True, slots=True)
class SafetyAction:
    """一条待执行动作。"""

    kind: ActionKind
    level: SafetyLevel
    reason: str
    trigger: Trigger | None = None


@dataclass(frozen=True, slots=True)
class SafetySnapshot:
    """状态机只读快照，供 UI/日志/上层决策读取。"""

    level: SafetyLevel
    active: tuple[tuple[Trigger, float], ...]
    since: float
    refocus_attempts: int
    last_refocus_at: float | None

    @property
    def is_paused(self) -> bool:
        """是否处于暂停（L1 及以上）。"""
        return self.level is not SafetyLevel.L0


@dataclass(slots=True)
class SafetyStateMachine:
    """L0~L3 状态机。

    典型用法::

        for trig, now in events:
            actions = fsm.raise_trigger(trig, now)
            execute(actions)          # 首动作必为 RELEASE_ALL
        actions = fsm.tick(now)       # 周期性：自动恢复 / 黑屏升级 / 拉回前台
    """

    config: SafetyConfig = field(default_factory=SafetyConfig)
    _active: dict[Trigger, float] = field(default_factory=dict, init=False)
    _level: SafetyLevel = field(default=SafetyLevel.L0, init=False)
    _since: float = field(default=0.0, init=False)
    _cleared_at: float | None = field(default=None, init=False)
    _refocus_attempts: int = field(default=0, init=False)
    _last_refocus_at: float | None = field(default=None, init=False)

    # ------------------------------------------------------------------ 读写状态

    @property
    def level(self) -> SafetyLevel:
        """当前等级。"""
        return self._level

    def snapshot(self) -> SafetySnapshot:
        """只读快照（按触发源名排序，保证同输入同输出，便于断言）。"""
        active = tuple(sorted(self._active.items(), key=lambda kv: kv[0].value))
        return SafetySnapshot(
            level=self._level,
            active=active,
            since=self._since,
            refocus_attempts=self._refocus_attempts,
            last_refocus_at=self._last_refocus_at,
        )

    # ------------------------------------------------------------------ 触发

    def raise_trigger(self, trigger: Trigger, now: float, detail: str = "") -> tuple[SafetyAction, ...]:
        """登记一个触发源并返回应执行动作（重复登记不会重复松键）。"""
        first_time = trigger not in self._active
        if first_time:
            self._active[trigger] = now
        return self._recompute(now, reason_detail=detail)

    def clear_trigger(self, trigger: Trigger, now: float) -> tuple[SafetyAction, ...]:
        """撤销一个触发源；不会立刻降档（需等稳定窗口）。"""
        if self._active.pop(trigger, None) is not None and not self._active:
            self._cleared_at = now
        return self._recompute(now)

    def force_release(self, now: float, reason: str = "manual") -> tuple[SafetyAction, ...]:
        """无条件要求一次全松键（例如退出前收口），不改等级。"""
        return (SafetyAction(kind=ActionKind.RELEASE_ALL, level=self._level, reason=reason),)

    def manual_reset(self, now: float, reason: str = "operator_confirm") -> tuple[SafetyAction, ...]:
        """人工确认复位：只允许 L2/L3 → L0，且必须清空全部触发源。"""
        if self._level is SafetyLevel.L0:
            return ()
        self._active.clear()
        self._cleared_at = None
        self._refocus_attempts = 0
        return self._emit_level(SafetyLevel.L0, now, reason)

    # ------------------------------------------------------------------ 周期推进

    def tick(self, now: float) -> tuple[SafetyAction, ...]:
        """周期性推进：自动恢复、黑屏升级、拉回前台判定。"""
        return self._recompute(now)

    # ------------------------------------------------------------------ 内部

    def _desired_level(self, now: float) -> SafetyLevel:
        """由当前触发源推导目标等级；黑屏持够时长后升级到 L2。"""
        if not self._active:
            return SafetyLevel.L0
        level = SafetyLevel.L0
        for trigger, since in self._active.items():
            lvl = TRIGGER_LEVEL[trigger]
            if trigger is Trigger.BLACK_SCREEN:
                held_ms = (now - since) * 1000.0
                if held_ms >= self.config.black_to_hard_ms:
                    lvl = SafetyLevel.L2
            if lvl > level:
                level = lvl
        return level

    def _recompute(self, now: float, reason_detail: str = "") -> tuple[SafetyAction, ...]:
        desired = self._desired_level(now)

        if desired > self._level:
            trigger = self._dominant_trigger(desired)
            reason = f"{trigger.value}:{reason_detail}" if reason_detail else trigger.value
            return self._emit_level(desired, now, reason, trigger)

        if desired < self._level:
            # L2/L3 永不自动恢复：这是刻意的"人工复位"闸门。
            if self._level is not SafetyLevel.L1:
                return ()
            if self._cleared_at is None:
                return ()
            stable_ms = (now - self._cleared_at) * 1000.0
            if stable_ms < self.config.stable_recover_ms:
                return ()
            self._refocus_attempts = 0
            return self._emit_level(SafetyLevel.L0, now, "stable_recover")

        return self._maybe_refocus(now)

    def _dominant_trigger(self, level: SafetyLevel) -> Trigger:
        """同一目标等级下取最"靠前"的触发源作为代表（按激活时间）。"""
        candidates = [t for t in self._active if TRIGGER_LEVEL[t] is level]
        if not candidates:
            candidates = list(self._active)
        return min(candidates, key=lambda t: (self._active[t], t.value))

    def _emit_level(
        self,
        level: SafetyLevel,
        now: float,
        reason: str,
        trigger: Trigger | None = None,
    ) -> tuple[SafetyAction, ...]:
        """切换等级；升档时把 ``RELEASE_ALL`` 排在首位（铁律 1）。"""
        escalating = level > self._level
        actions: list[SafetyAction] = []
        if escalating:
            actions.append(
                SafetyAction(kind=ActionKind.RELEASE_ALL, level=level, reason=reason, trigger=trigger)
            )
        self._level = level
        self._since = now
        if level is SafetyLevel.L0:
            self._cleared_at = None
        actions.append(
            SafetyAction(kind=ActionKind.SET_LEVEL, level=level, reason=reason, trigger=trigger)
        )
        if level is not SafetyLevel.L0:
            actions.append(
                SafetyAction(kind=ActionKind.ALERT, level=level, reason=reason, trigger=trigger)
            )
        return tuple(actions)

    def _maybe_refocus(self, now: float) -> tuple[SafetyAction, ...]:
        """L1 且失焦持续够久时，按配置决定是否请求拉回前台（默认从不请求）。"""
        cfg = self.config
        if not cfg.allow_refocus_foreground:
            return ()
        if self._level is not SafetyLevel.L1:
            return ()
        since = self._active.get(Trigger.FOCUS_LOST)
        if since is None:
            return ()
        held_ms = (now - since) * 1000.0
        if held_ms < cfg.refocus_after_ms:
            return ()
        if self._refocus_attempts >= cfg.refocus_max_attempts:
            return ()
        if self._last_refocus_at is not None:
            gap_ms = (now - self._last_refocus_at) * 1000.0
            if gap_ms < cfg.refocus_cooldown_ms:
                return ()
        self._refocus_attempts += 1
        self._last_refocus_at = now
        return (
            SafetyAction(
                kind=ActionKind.REQUEST_REFOCUS,
                level=SafetyLevel.L1,
                reason="focus_lost",
                trigger=Trigger.FOCUS_LOST,
            ),
        )

    # ------------------------------------------------------------------ 便捷判定

    def apply(self, triggers: Iterable[Trigger], now: float) -> tuple[SafetyAction, ...]:
        """一次性对齐"当前应存在的触发源集合"：多余清除、缺失登记。

        供监督器每轮调用，避免上层自己维护 raise/clear 的成对关系（漏 clear 会把系统
        永久卡在 L1）。
        """
        wanted = set(triggers)
        actions: list[SafetyAction] = []
        for trigger in list(self._active):
            if trigger not in wanted:
                actions.extend(self.clear_trigger(trigger, now))
        for trigger in sorted(wanted, key=lambda t: t.value):
            if trigger not in self._active:
                actions.extend(self.raise_trigger(trigger, now))
        if not actions:
            actions.extend(self.tick(now))
        return tuple(actions)


__all__ = [
    "SafetyLevel",
    "Trigger",
    "TRIGGER_LEVEL",
    "ActionKind",
    "SafetyAction",
    "SafetySnapshot",
    "SafetyStateMachine",
]
