"""单槽 LatestSlot：容量恒为 1 的线程安全信箱。

用途：抓屏、快线、慢线三个阶段之间只允许“最新值”语义，绝不允许排队堆积——
积压的旧帧会让 60Hz 闭环喂进过期数据，比丢帧更危险。
"""

from __future__ import annotations

import threading
from typing import Generic, TypeVar

T = TypeVar("T")


class LatestSlot(Generic[T]):
    """容量恒为 1 的单槽：写入即覆盖，读取不清空，永不阻塞。"""

    __slots__ = ("_lock", "_value", "_has_value", "_version", "_name")

    def __init__(self, name: str = "") -> None:
        self._lock = threading.Lock()
        self._value: T | None = None
        self._has_value = False
        self._version = 0
        self._name = name

    @property
    def name(self) -> str:
        """槽名，仅用于日志与排障。"""
        return self._name

    def put(self, value: T) -> T | None:
        """写入并原子覆盖旧值，返回被覆盖的旧值（无旧值返回 None）。"""
        with self._lock:
            previous = self._value if self._has_value else None
            self._value = value
            self._has_value = True
            self._version += 1
            return previous

    def get(self) -> T | None:
        """读取当前值（不清空、不阻塞）；从未写入或已作废时返回 None。"""
        with self._lock:
            return self._value if self._has_value else None

    def invalidate(self) -> None:
        """作废当前值：之后 get() 返回 None，用于传感器丢失/窗口失焦等场景。"""
        with self._lock:
            self._value = None
            self._has_value = False
            self._version += 1

    @property
    def version(self) -> int:
        """写入/作废计数，消费者可据此判断“这一帧我读过没有”。"""
        with self._lock:
            return self._version

    def __repr__(self) -> str:  # pragma: no cover - 仅排障用
        state = "empty" if self.get() is None else "filled"
        return f"LatestSlot(name={self._name!r}, state={state}, version={self._version})"
