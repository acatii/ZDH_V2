"""失效码与分钟级聚合器。

失效码是运行期唯一允许的“异常词汇表”：所有模块报障必须用这里的枚举，
禁止自造字符串，否则 Dashboard 的报警看板与测试断言都无法收敛。
"""

from __future__ import annotations

import math
import threading
from enum import Enum


class FailCode(str, Enum):
    """全系统失效码（覆盖脱困、感知、安全、硬件、记忆全链路）。"""

    STUCK = "STUCK"
    INPUT_UNFOCUSED = "INPUT_UNFOCUSED"
    USER_YIELDED = "USER_YIELDED"
    DOUBLE_ZERO_MOTION = "DOUBLE_ZERO_MOTION"
    BOUNDS_REJECTED = "BOUNDS_REJECTED"
    PROBE_DISAGREE = "PROBE_DISAGREE"
    SENSOR_LOST = "SENSOR_LOST"
    LIE_DETECT = "LIE_DETECT"
    HP_EMPTY_ALERT = "HP_EMPTY_ALERT"
    MAP_CHANGED = "MAP_CHANGED"
    SKILL_TIMEOUT = "SKILL_TIMEOUT"
    SERIAL_DISCONNECT = "SERIAL_DISCONNECT"
    UNKNOWN = "UNKNOWN"


_MINUTE_SEC = 60.0


def coerce_failcode(raw: object) -> FailCode:
    """把任意输入收敛成 ``FailCode``（未知一律 ``UNKNOWN``，绝不抛错）。

    为什么需要它：回放/日志/外部接口（示波器脚本、UI 通知、硬件回执）里出现的往往是
    字符串或旧版本遗留下来的名字。核心链路**只认枚举**，边界处的转换必须集中在这里，
    否则每个模块都会写一份 `try: FailCode(x) except ValueError:`，然后各自兜底到不同的值。

    规则：
    - 已经是 ``FailCode`` → 原样返回；
    - 字符串 → 先按枚举值精确匹配，再容忍首尾空白与大小写；
    - 其它类型（None / 数字 / 对象）→ ``UNKNOWN``。
    """
    if isinstance(raw, FailCode):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if text:
            try:
                return FailCode(text)
            except ValueError:
                try:
                    return FailCode(text.upper())
                except ValueError:
                    return FailCode.UNKNOWN
    return FailCode.UNKNOWN


class FailCodeAggregator:
    """线程安全的分钟级失效码计数器（纯内存、零 IO、无外部时钟）。

    时间一律由调用方传入（通常取 ``WorldSnapshot.captured_at``），这样同一条回放
    得到的聚合结果必然一致，满足“可复现”铁律。
    """

    __slots__ = ("_lock", "_buckets", "_window_minutes")

    def __init__(self, window_minutes: int = 60) -> None:
        if window_minutes <= 0:
            raise ValueError("window_minutes 必须为正整数")
        self._lock = threading.Lock()
        # {分钟序号: {FailCode: 次数}}
        self._buckets: dict[int, dict[FailCode, int]] = {}
        self._window_minutes = int(window_minutes)

    @staticmethod
    def _minute_of(ts_sec: float) -> int:
        if not math.isfinite(ts_sec):
            raise ValueError(f"非法时间戳: {ts_sec!r}")
        return int(math.floor(ts_sec / _MINUTE_SEC))

    def _prune_locked(self, current_minute: int) -> None:
        floor_minute = current_minute - self._window_minutes + 1
        for minute in [m for m in self._buckets if m < floor_minute]:
            del self._buckets[minute]

    def record(self, code: FailCode, ts_sec: float, count: int = 1) -> None:
        """记一次失效；count<0 视为非法，count==0 直接忽略。"""
        if not isinstance(code, FailCode):
            raise TypeError("code 必须是 FailCode 枚举")
        if count < 0:
            raise ValueError("count 不得为负")
        if count == 0:
            return
        minute = self._minute_of(ts_sec)
        with self._lock:
            bucket = self._buckets.setdefault(minute, {})
            bucket[code] = bucket.get(code, 0) + count
            self._prune_locked(minute)

    def snapshot(self, now_sec: float) -> dict[FailCode, int]:
        """窗口内各失效码累计次数（只含出现过的码）。"""
        minute = self._minute_of(now_sec)
        with self._lock:
            self._prune_locked(minute)
            total: dict[FailCode, int] = {}
            for bucket in self._buckets.values():
                for code, n in bucket.items():
                    total[code] = total.get(code, 0) + n
            return total

    def last_minute_snapshot(self, now_sec: float) -> dict[FailCode, int]:
        """仅当前这一分钟的失效码次数，用于 Dashboard 实时报警。"""
        minute = self._minute_of(now_sec)
        with self._lock:
            self._prune_locked(minute)
            return dict(self._buckets.get(minute, {}))

    def total(self, now_sec: float) -> int:
        """窗口内失效总次数。"""
        return sum(self.snapshot(now_sec).values())

    def reset(self) -> None:
        """清空全部计数（仅测试与换图时使用）。"""
        with self._lock:
            self._buckets.clear()
