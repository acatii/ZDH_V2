"""可复现随机源。

铁律：核心逻辑里禁止 ``import random`` / ``import time`` 直接取随机，必须通过本封装；
同种子必然得到同一条抽样序列，回放才能逐帧对齐。``derive()`` 用于切分子流派，
保证“给技能加了一个随机调用”不会污染拟人化分支的既有序列。
"""

from __future__ import annotations

import math
import random
from typing import Sequence, TypeVar

T = TypeVar("T")

_MASK64 = (1 << 64) - 1
_STREAM_MUL = 6364136223846793005
_STREAM_ADD = 1442695040888963407
_GOLDEN = 0x9E3779B97F4A7C15


class RandomSource:
    """带种子的轻量随机源（内部为 Mersenne Twister，跨平台一致）。"""

    __slots__ = ("_seed", "_rng", "_draws")

    def __init__(self, seed: int) -> None:
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise TypeError("seed 必须是 int（bool 不接受）")
        self._seed = seed
        self._rng = random.Random(seed)
        self._draws = 0

    @property
    def seed(self) -> int:
        """派生来源种子，落盘进 ReplayRecord.rng_seed。"""
        return self._seed

    @property
    def draws(self) -> int:
        """已抽样次数，用于单测断言“没有多余抽样”。"""
        return self._draws

    def random(self) -> float:
        """[0.0, 1.0) 均匀实数。"""
        self._draws += 1
        return self._rng.random()

    def uniform(self, low: float, high: float) -> float:
        """[low, high) 均匀实数；low>high 时自动交换。"""
        if low > high:
            low, high = high, low
        self._draws += 1
        return self._rng.uniform(low, high)

    def randint(self, low: int, high: int) -> int:
        """闭区间整数随机。"""
        if low > high:
            raise ValueError("randint 要求 low <= high")
        self._draws += 1
        return self._rng.randint(low, high)

    def chance(self, probability: float) -> bool:
        """按概率命中；**无论概率如何都恰好消耗一次抽样**，保证序列稳定。"""
        if not math.isfinite(probability):
            raise ValueError(f"非法概率: {probability!r}")
        unit = self.random()
        if probability <= 0.0:
            return False
        if probability >= 1.0:
            return True
        return unit < probability

    def choice(self, seq: Sequence[T]) -> T:
        """等概率取一个元素；空序列抛 ValueError。"""
        if not seq:
            raise ValueError("choice 不接受空序列")
        return seq[self.randint(0, len(seq) - 1)]

    def derive(self, salt: int) -> "RandomSource":
        """派生子流派：同种子 + 同 salt 恒定，且不推进父流抽样计数。"""
        if isinstance(salt, bool) or not isinstance(salt, int):
            raise TypeError("salt 必须是 int")
        mixed = (self._seed * _STREAM_MUL + salt * _STREAM_ADD + _GOLDEN) & _MASK64
        return RandomSource(mixed)

    def __repr__(self) -> str:  # pragma: no cover - 仅排障用
        return f"RandomSource(seed={self._seed}, draws={self._draws})"
