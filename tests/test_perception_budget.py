"""快线预算测试：把"p95 ≤ 4ms"落在**配置可校验 + 可回归**的形态上。

两层：
1. 配置层（确定性）：各阶段预算之和必须落在 ``fast_budget_ms`` 内（地形按 30Hz 折算，
   哨兵按 ``sentinel_period_frames`` 折算），改了预算表但没算总账就会在这里失败；
2. 运行层（粗略）：合成帧跑一段时间的**均值**不得超过目标的 2 倍——用来拦住"某个阶段
   被改慢一个数量级"的回归，而不是测绝对性能（绝对 p95 必须在目标机型上实测）。
"""

from __future__ import annotations

import time

import pytest

from perception.calib.loader import Calib, load_calib
from perception.hub import PerceptionHub
from perception.synth import build_scene


@pytest.fixture(scope="module")
def calib() -> Calib:
    return load_calib()


def test_stage_budgets_fit_fast_budget(calib: Calib) -> None:
    th = calib.thresholds
    per_frame = (
        th.budget_hpms_ms * 2  # 血 + 蓝
        + th.budget_minimap_ms
        + th.budget_nametag_ms
        + th.budget_terrain_ms / 2  # 地形 30Hz
        + th.budget_sentinel_ms / th.sentinel_period_frames  # 哨兵 2Hz 均摊
    )
    assert per_frame <= th.fast_budget_ms, f"阶段预算之和 {per_frame:.2f}ms 超出快线预算"


def test_slow_paths_of_stage_budget_are_documented(calib: Calib) -> None:
    """哨兵预算口径是"每次 poll"，不是"每帧均摊"；这条断言防止有人误按 0.05ms 填。"""
    th = calib.thresholds
    assert th.budget_sentinel_ms >= 0.3
    assert th.budget_minimap_ms <= th.fast_budget_ms


def test_mean_tick_stays_within_twice_budget(calib: Calib) -> None:
    frames = {}
    hub = PerceptionHub(calib, frame_source=lambda: frames.get("f"))
    # 预热：OpenCV/FFT 首次调用含一次性初始化
    for index in range(10):
        frames["f"] = build_scene(calib, captured_at=index * 0.016, frame_seq=index, content_seq=index)
        hub.tick(index * 0.016 + 0.001)

    samples = []
    for index in range(10, 70):
        frames["f"] = build_scene(
            calib,
            captured_at=index * 0.016,
            frame_seq=index,
            content_seq=index,
            minimap_offset=(index % 7, 0),
        )
        start = time.perf_counter_ns()
        hub.tick(index * 0.016 + 0.001)
        samples.append((time.perf_counter_ns() - start) / 1e6)

    mean_ms = sum(samples) / len(samples)
    assert mean_ms <= calib.thresholds.fast_budget_ms * 2.0, f"合成帧均值 {mean_ms:.2f}ms 超预算"
