"""慢线线程：独立后台线程按 10~20Hz 取**最新帧**→ 检测 → 写容量 1 的 ``LatestSlot``。

铁律（设计 §2.4 / §4.1）：
1. **只取最新值**：落后就丢帧，绝不排队补算历史帧（旧结论对实时决策有害）；
2. 生产者永不等待消费者：``LatestSlot.put`` 是覆盖写，临界区只有指针交换；
3. 不跨线程持有整帧：``view`` 只在本次迭代内有效（M3 接真模型时必须在迭代内完成 letterbox 拷贝）；
4. ``stop()`` 用 ``Event`` + 有界 ``join``，绝不无限等待。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

import numpy as np

from core.slots import LatestSlot
from perception.calib.loader import Calib
from perception.frame import FrameLike, frame_captured_at, to_bgra_view
from perception.slow.buffs import BuffIconCatalog
from perception.slow.detector import MobDetector
from perception.snapshot import MobView, Reason

#: 慢线允许的速率区间与默认值（设计 §4.1：10~20Hz，默认 15Hz）。
MIN_RATE_HZ = 10.0
MAX_RATE_HZ = 20.0
DEFAULT_RATE_HZ = 15.0
#: 耗时统计窗口（样本数）。
_STATS_WINDOW = 100


@dataclass(frozen=True, slots=True)
class SlowStats:
    """慢线运行统计（供快照 health 与 UI 诊断面板使用）。"""

    runs: int = 0
    published: int = 0
    rate_hz: float = 0.0
    elapsed_ms_p95: float = 0.0
    last_reason: Reason | None = None


class SlowLane:
    """慢线执行器；未接真模型时（``NullBackend``）只会如实上报"未就绪"。"""

    __slots__ = (
        "_calib",
        "_get_frame",
        "_rate",
        "_detector",
        "_buff_catalog",
        "_slot",
        "_clock",
        "_thread",
        "_stop",
        "_runs",
        "_published",
        "_samples",
        "_reason",
    )

    def __init__(
        self,
        calib: Calib,
        frame_getter: Callable[[], FrameLike | None],
        *,
        rate_hz: float = DEFAULT_RATE_HZ,
        detector: MobDetector | None = None,
        clock: Callable[[], float] | None = None,
        slot_name: str = "perception.mobs",
    ) -> None:
        self._calib = calib
        self._get_frame = frame_getter
        self._rate = float(min(MAX_RATE_HZ, max(MIN_RATE_HZ, rate_hz)))
        self._detector = detector if detector is not None else MobDetector(calib)
        self._buff_catalog = BuffIconCatalog(calib.buffs)
        self._slot: LatestSlot[MobView] = LatestSlot(slot_name)
        self._clock = clock if clock is not None else time.perf_counter
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._runs = 0
        self._published = 0
        self._samples: deque[float] = deque(maxlen=_STATS_WINDOW)
        self._reason: Reason | None = None

    # ------------------------------------------------------------------ 生命周期

    def start(self) -> None:
        """启动慢线线程（幂等）。"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="perception-slow", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 1.0) -> None:
        """停止慢线线程；有界等待，绝不挂死调用方。"""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout)
        self._thread = None

    def invalidate(self) -> None:
        """作废当前结论（采集失焦 / 后端重建 / generation 变化）。"""
        self._slot.invalidate()

    # ------------------------------------------------------------------ 读取侧

    def latest(self) -> MobView | None:
        """最新一次产出（O(1)，不等待；未产出/已作废为 ``None``）。"""
        return self._slot.get()

    def latest_buffs(self) -> tuple[tuple | None, Reason | None]:
        """Buff 结果：M2 只做了素材登记，**从不返回空元组冒充"没有 buff"**。

        - 空槽模板都没有 ⇒ ``NOT_CALIBRATED``（连"这一格是空的"都判定不了）；
        - 素材到位但匹配算法未落地 ⇒ ``DISABLED``。
        """
        if not self._buff_catalog.empty_template_ready:
            return None, Reason.NOT_CALIBRATED
        return None, Reason.DISABLED

    @property
    def reason(self) -> Reason | None:
        """最近一次"为什么没有产出"。"""
        return self._reason

    @property
    def backend_name(self) -> str:
        return self._detector.backend_name

    @property
    def slot(self) -> LatestSlot[MobView]:
        return self._slot

    def stats(self) -> SlowStats:
        return SlowStats(
            runs=self._runs,
            published=self._published,
            rate_hz=self._rate,
            elapsed_ms_p95=float(np.percentile(np.fromiter(self._samples, dtype=np.float64), 95))
            if self._samples
            else 0.0,
            last_reason=self._reason,
        )

    # ------------------------------------------------------------------ 线程主体

    def _run(self) -> None:  # pragma: no cover - 线程主体，逻辑由单元测试用直接调用覆盖
        period = 1.0 / self._rate
        while not self._stop.is_set():
            started = self._clock()
            frame = self._get_frame()
            if frame is None:
                self._reason = Reason.NO_FRAME
                self._stop.wait(period)
                continue
            try:
                view = to_bgra_view(frame)
                captured_at = frame_captured_at(frame)
            except ValueError:
                self._reason = Reason.FRAME_TORN
                self._runs += 1
                self._stop.wait(period)
                continue
            produced_at = self._clock()
            mob_view, reason = self._detector.detect(
                view, source_seq=int(getattr(frame, "content_seq", 0)), captured_at=captured_at, now=produced_at
            )
            if mob_view is None:
                self._slot.invalidate()
                self._reason = reason
            else:
                self._slot.put(mob_view)
                self._reason = None
                self._published += 1
            self._runs += 1
            self._samples.append((self._clock() - started) * 1000.0)
            delay = period - (self._clock() - started)
            if delay > 0:
                self._stop.wait(delay)
