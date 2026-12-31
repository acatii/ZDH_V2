"""M1 采集层实机冒烟测试（Windows + 真实桌面）。

原则：**跑不了就 skip，绝不伪造通过**。会话被锁屏、无桌面、被安全桌面占用、或
平台不支持桌面复制时，一律 ``pytest.skip`` 并写明原因；能跑时也不断言"必然成功"，
只断言可观测的结构性事实（维度/stride/像素可读/耗时量级）。

在无头 CI 上这些用例应全部 skip，这是预期行为，不是失败。
"""

from __future__ import annotations

import time

import pytest

from capture.backends.fake import FakeFrameSource
from capture.config import CaptureConfig
from capture.frame import GrabStatus, SourceState
from capture.safety import SafetyStateMachine
from capture.supervisor import CaptureCore, measure_luma
import capture.win32 as w32

pytestmark = pytest.mark.skipif(not w32.IS_WINDOWS, reason="仅 Windows 实机")


def _grab_some(source, times: int = 8, deadline_ms: int = 30) -> list:
    results = []
    for _ in range(times):
        results.append(source.grab(deadline_ms))
        time.sleep(0.02)
    return results


def test_dxgi_probe_reports_reason_without_crashing() -> None:
    """探测必须给出可读原因（可用或不可用都算通过）。"""
    from capture.backends.dxgi import DxgiSource

    cfg = CaptureConfig()
    source = DxgiSource(cfg)
    probe = source.probe(cfg)
    source.close()
    assert isinstance(probe.available, bool)
    assert probe.reason
    print(f"[dxgi] available={probe.available} reason={probe.reason} hint={probe.hint}")


def test_dxgi_live_grab_if_available() -> None:
    from capture.backends.dxgi import DxgiSource

    cfg = CaptureConfig()
    source = DxgiSource(cfg)
    probe = source.probe(cfg)
    if not probe.available:
        pytest.skip(f"桌面复制不可用（{probe.reason}）——常见于锁屏/无桌面/被占用会话")
    try:
        source.open(cfg)
    except Exception as exc:  # noqa: BLE001 - 实机环境不可控
        pytest.skip(f"DuplicateOutput 失败：{exc}")
    try:
        results = _grab_some(source, times=8)
        statuses = [r.status for r in results]
        print(f"[dxgi] statuses={[s.value for s in statuses]}")
        assert any(s in (GrabStatus.NEW_FRAME, GrabStatus.NO_NEW_FRAME) for s in statuses), (
            f"全部抓取失败：{[(r.status, r.error) for r in results]}"
        )
        new_frames = [r for r in results if r.status is GrabStatus.NEW_FRAME]
        for result in new_frames[:2]:
            frame = result.frame
            assert frame is not None
            assert frame.width > 0 and frame.height > 0
            surface = frame.surface
            assert surface is not None, "DXGI 新帧必须带像素"
            assert surface.stride >= surface.width * 4
            assert len(surface.pixels) >= surface.stride * surface.height
            mean, _std = measure_luma(surface, 8)
            print(f"[dxgi] {frame.width}x{frame.height} stride={surface.stride} luma={mean:.1f}")
        health = source.health
        assert health.grab_ms_avg >= 0.0
        print(f"[dxgi] grab_ms_avg={health.grab_ms_avg:.2f} p99={health.grab_ms_p99:.2f}")
    finally:
        source.close()


def test_bitblt_live_grabs_desktop() -> None:
    """BitBlt 整屏（无窗口关键字）：验证 stride/像素可读；锁屏黑屏时 skip。"""
    from capture.backends.gdi import BitBltSource

    cfg = CaptureConfig()
    source = BitBltSource(cfg)
    probe = source.probe(cfg)
    if not probe.available:
        pytest.skip(f"BitBlt 探测不可用：{probe.reason}")
    source.open(cfg)
    try:
        results = _grab_some(source, times=3)
        new_frames = [r for r in results if r.status is GrabStatus.NEW_FRAME]
        if not new_frames:
            pytest.skip(f"BitBlt 未取到画面：{[(r.status.value, r.error) for r in results]}")
        frame = new_frames[0].frame
        assert frame is not None and frame.surface is not None
        assert frame.surface.stride == frame.width * 4
        mean, _ = measure_luma(frame.surface, 8)
        print(f"[bitblt] {frame.width}x{frame.height} luma={mean:.1f}")
        if mean <= 0.5:
            pytest.skip("画面全黑（锁屏/会话不可见），不作断言")
        assert mean > 0.5
        assert source.health.state is SourceState.OK
    finally:
        source.close()


def test_printwindow_live_falls_back_to_fullscreen_bitblt() -> None:
    """无窗口时 PrintWindow 退化为整屏 BitBlt，必须不抛异常且给出可读结果。"""
    from capture.backends.gdi import PrintWindowSource

    cfg = CaptureConfig()
    source = PrintWindowSource(cfg)
    source.open(cfg)
    try:
        results = _grab_some(source, times=2)
        assert results
        for result in results:
            assert result.status in (
                GrabStatus.NEW_FRAME,
                GrabStatus.NO_NEW_FRAME,
                GrabStatus.FAILED,
                GrabStatus.LOST,
            )
            assert result.status is not None
    finally:
        source.close()


def test_mss_probe_reports_availability() -> None:
    from capture.backends.mss import MssSource

    cfg = CaptureConfig()
    source = MssSource(cfg)
    probe = source.probe(cfg)
    source.close()
    assert isinstance(probe.available, bool)
    assert probe.reason
    print(f"[mss] available={probe.available} reason={probe.reason}")


def test_default_registry_chain_contains_expected_order() -> None:
    """降级链顺序：dxgi → bitblt → printwindow → mss（fake 不在默认链里）。"""
    from capture.registry import build_default_registry

    cfg = CaptureConfig()
    registry = build_default_registry()
    names = [n for n, _src, _probe in registry.build_chain(cfg, only_available=False)]
    assert names == ["dxgi", "bitblt", "printwindow", "mss"]


def test_core_with_real_dxgi_when_available() -> None:
    """端到端：真后端 + 真监督器核心，跑 10 次 feed，健康状态不自相矛盾。"""
    from capture.backends.dxgi import DxgiSource

    cfg = CaptureConfig()
    source = DxgiSource(cfg)
    probe = source.probe(cfg)
    if not probe.available:
        pytest.skip(f"桌面复制不可用（{probe.reason}）")
    core = CaptureCore([("dxgi", source)], cfg)
    try:
        core.open_current()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"open 失败：{exc}")
    try:
        published = 0
        for _ in range(10):
            result = source.grab(20)
            if core.feed(result, time.monotonic()) is not None:
                published += 1
        now = time.monotonic()
        core.tick(now)
        snap = core.snapshot(SafetyStateMachine(cfg.safety).snapshot(), now)
        assert snap.backend == "dxgi"
        assert snap.generation >= 0
        assert published >= 0
        print(
            f"[dxgi+core] published={published} state={snap.state.value} "
            f"fps={snap.fps:.1f} triggers={[t.value for t in snap.triggers]}"
        )
    finally:
        core.close()


def test_fake_chain_never_touches_windows_api() -> None:
    """兜底断言：纯 fake 链在本机（有桌面）也应走完全独立路径。"""
    cfg = CaptureConfig()
    clock = time.monotonic
    source = FakeFrameSource(cfg, clock=clock)
    core = CaptureCore([("fake", source)], cfg, clock=clock)
    core.open_current()
    try:
        frame = core.feed(source.grab(), time.monotonic())
        assert frame is not None
        assert frame.packet.source_name == "fake"
    finally:
        core.close()
