"""M1 目标消失（窗口句柄失效 / 窗口销毁 / 进程退出）检测与软暂停测试。

背景：**本私服的掉线形态是"游戏进程直接消失"**（不是黑屏、不是掉帧）。若采集层把这种事件
当成普通链路错误（``LOST``）处理，结果是：连续 3 次重建失败后整条降级链被打死、落到 ``L2``
硬暂停，目标回来还要等 10s 停留 + 3 次探测才可能回切。因此这里用三层用例把行为钉死：

1. **纯逻辑**（假源注入，不碰 Win32）：``TARGET_GONE`` 不重建、不降级、旧帧作废、
   抬 ``L1`` 且首个动作必须是 ``RELEASE_ALL``、目标回来后自动恢复；
2. **Win32 单元**：``IsWindow`` / ``OpenProcess`` 两个真值源分别命中 ``WINDOW_GONE`` /
   ``PROCESS_GONE``；
3. **实机**：真起一个子进程 + 真窗口，用真 BitBlt 后端采到帧后**杀掉子进程**，验证下一帧即
   检出 ``TARGET_GONE`` 并触发全松键软暂停；跑不了（无桌面/锁屏）一律 skip，不伪造通过。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid

import pytest

import capture.win32 as w32
from capture.backends.fake import FakeFrameSource, FakeOp, step
from capture.config import CaptureConfig
from capture.frame import GrabStatus, SourceState
from capture.safety import ActionKind, SafetyLevel, SafetyStateMachine, Trigger
from capture.supervisor import CaptureCore, CaptureService


class Clock:
    """可手动推进的单调时钟（秒）。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, ms: float) -> None:
        self.t += ms / 1000.0


def _core(chain, cfg: CaptureConfig, clock: Clock, start_index: int = 0) -> CaptureCore:
    core = CaptureCore(chain, cfg, clock=clock, start_index=start_index)
    core.open_current()
    return core


def _wait_until(predicate, timeout_s: float = 5.0, interval_s: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return predicate()


# ==========================================================================================
# 一、纯逻辑：TARGET_GONE 的语义边界（假源注入）
# ==========================================================================================


def test_trigger_level_is_l1_not_l2() -> None:
    """目标消失落 L1 软暂停（不是 L2）：掉线是高频事件，不该逼人工复位。"""
    fsm = SafetyStateMachine()
    actions = fsm.raise_trigger(Trigger.TARGET_GONE, now=10.0)
    assert actions[0].kind is ActionKind.RELEASE_ALL  # 先全松键
    assert actions[0].level is SafetyLevel.L1
    assert actions[0].trigger is Trigger.TARGET_GONE
    assert fsm.level is SafetyLevel.L1
    # L1 允许"目标回来 + 稳定窗口"后自动恢复（L2 不行）
    fsm.clear_trigger(Trigger.TARGET_GONE, now=11.0)
    recovered = fsm.tick(11.6)
    assert recovered and recovered[-1].level is SafetyLevel.L0


def test_window_gone_does_not_rebuild_or_degrade() -> None:
    """窗口被销毁：不重建、不降级、不抬 SOURCE_LOST——直接软暂停。"""
    cfg = CaptureConfig(rebuild_max_attempts=2)
    clock = Clock()
    primary = FakeFrameSource(cfg, clock=clock, script=(step(FakeOp.WINDOW_GONE, times=99),))
    backup = FakeFrameSource(cfg, clock=clock)
    core = _core([("fake-a", primary), ("fake-b", backup)], cfg, clock)

    clock.advance(16)
    result = core.feed(primary.grab(), clock())
    assert result is None  # 不发布帧
    assert core.backend == "fake-a"  # 没有降级
    assert core.generation == 0  # 没有重建
    assert Trigger.TARGET_GONE in core.triggers
    assert Trigger.SOURCE_LOST not in core.triggers

    core.tick(clock())
    snap = core.snapshot(SafetyStateMachine(cfg.safety).snapshot(), clock())
    assert snap.target_present is False
    assert snap.rebuild_count == 0
    assert snap.state is SourceState.LOST


def test_repeated_target_gone_never_kills_the_chain() -> None:
    """连掉 60 帧（≈1s@60fps）也不许把降级链打死。"""
    cfg = CaptureConfig(rebuild_max_attempts=1)
    clock = Clock()
    primary = FakeFrameSource(cfg, clock=clock, script=(step(FakeOp.PROCESS_GONE, times=999),))
    backup = FakeFrameSource(cfg, clock=clock)
    core = _core([("fake-a", primary), ("fake-b", backup)], cfg, clock)

    for _ in range(60):
        clock.advance(16)
        core.feed(primary.grab(), clock())
        core.tick(clock())

    assert core.backend == "fake-a"
    assert core.generation == 0
    assert Trigger.SOURCE_LOST not in core.triggers
    assert Trigger.TARGET_GONE in core.triggers


def test_target_gone_invalidates_last_frame() -> None:
    """旧帧必须作废：目标没了以后，下游不得拿到"最后一帧好画面"继续做坐标决策。"""
    cfg = CaptureConfig()
    clock = Clock()
    source = FakeFrameSource(
        cfg, clock=clock, script=(step(FakeOp.NEW_FRAME), step(FakeOp.WINDOW_GONE, times=99))
    )
    core = _core([("fake", source)], cfg, clock)

    assert core.feed(source.grab(), clock()) is not None
    assert core.last_frame is not None

    clock.advance(16)
    assert core.feed(source.grab(), clock()) is None
    assert core.last_frame is None
    snap = core.snapshot(SafetyStateMachine(cfg.safety).snapshot(), clock())
    assert snap.frame_age_ms is None
    assert snap.stale is True  # 没有可用帧，一律按陈旧处理


def test_target_gone_does_not_trigger_stale_suspect_rebuild() -> None:
    """目标消失 6s（> stale_suspect_ms=5s）也不得触发"链路僵死"式重建。"""
    cfg = CaptureConfig(stale_suspect_ms=5000.0, rebuild_max_attempts=1)
    clock = Clock()
    source = FakeFrameSource(cfg, clock=clock, script=(step(FakeOp.PROCESS_GONE, times=999),))
    core = _core([("fake", source)], cfg, clock)

    for _ in range(20):
        clock.advance(300)  # 累计 6s
        core.feed(source.grab(), clock())
        core.tick(clock())

    assert core.generation == 0
    assert core.snapshot(SafetyStateMachine(cfg.safety).snapshot(), clock()).rebuild_count == 0
    assert Trigger.SOURCE_LOST not in core.triggers


def test_target_back_clears_trigger_and_resumes_frames() -> None:
    """目标回来后触发源消失、出帧恢复（后端自行恢复路径）。"""
    cfg = CaptureConfig()
    clock = Clock()
    source = FakeFrameSource(
        cfg,
        clock=clock,
        script=(step(FakeOp.WINDOW_GONE, times=2), step(FakeOp.NEW_FRAME, times=99)),
    )
    core = _core([("fake", source)], cfg, clock)

    for _ in range(2):
        clock.advance(16)
        core.feed(source.grab(), clock())
        core.tick(clock())
    assert Trigger.TARGET_GONE in core.triggers

    clock.advance(16)
    frame = core.feed(source.grab(), clock())
    assert frame is not None
    core.tick(clock())
    assert Trigger.TARGET_GONE not in core.triggers
    assert core.target_present is True


def test_service_releases_all_first_on_target_gone() -> None:
    """服务级：目标消失 → L1 软暂停，且动作序列首个必须是 RELEASE_ALL。"""
    cfg = CaptureConfig()
    source = FakeFrameSource(cfg, script=(step(FakeOp.WINDOW_GONE, times=999),))
    service = CaptureService([("fake", source)], cfg)
    try:
        service.start()
        assert _wait_until(lambda: service.safety.level is SafetyLevel.L1)
        actions = service.drain_actions()
        kinds = [a.kind for a in actions]
        assert kinds[0] is ActionKind.RELEASE_ALL
        assert actions[0].level is SafetyLevel.L1
        assert actions[0].trigger is Trigger.TARGET_GONE
        assert ActionKind.REQUEST_REFOCUS not in kinds
        snap = service.snapshot()
        assert snap.paused is True
        assert snap.target_present is False
        assert service.core.backend == "fake"  # 没有降级
    finally:
        service.stop()


def test_service_still_running_after_target_gone() -> None:
    """目标消失不能让采集线程退出：线程必须活着等目标回来。"""
    cfg = CaptureConfig()
    source = FakeFrameSource(cfg, script=(step(FakeOp.PROCESS_GONE, times=999),))
    service = CaptureService([("fake", source)], cfg)
    try:
        service.start()
        assert _wait_until(lambda: service.safety.level is SafetyLevel.L1)
        assert service.running is True
        assert service.latest(max_age_ms=10_000) is None  # 目标没了，无帧可取
    finally:
        service.stop()


# ==========================================================================================
# 二、Win32 真值源单元（不需要目标程序，但需要 Windows）
# ==========================================================================================


pytestmark_windows = pytest.mark.skipif(not w32.IS_WINDOWS, reason="仅 Windows")


@pytestmark_windows
def test_invalid_handle_is_window_gone() -> None:
    """句柄无效（窗口已销毁）必须判 WINDOW_GONE，而不是"未知"。"""
    assert w32.check_target(0xDEADBEEF, 0) is w32.TargetStatus.WINDOW_GONE
    assert w32.check_target(0, 0) is w32.TargetStatus.UNAVAILABLE  # 无窗口模式不误报


@pytestmark_windows
def test_process_alive_distinguishes_self_and_exited_child() -> None:
    """进程退出判定：本进程活着；刚退出的子进程必须判死。"""
    assert w32.process_alive(os.getpid()) is True
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=30)
    assert _wait_until(lambda: w32.process_alive(child.pid) is False, timeout_s=5.0)
    assert w32.process_alive(0) is False


# ==========================================================================================
# 三、实机：真子进程 + 真窗口 + 真 BitBlt，杀进程验证检出
# ==========================================================================================

# 子进程脚本：建一个可见窗口并泵消息，父进程杀它 → 窗口随进程一起消失。
_CHILD_WINDOW_SCRIPT = r"""
import ctypes
import sys
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

CLASS_NAME, TITLE, LIFETIME = sys.argv[1], sys.argv[2], float(sys.argv[3])

WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_longlong, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


def _wndproc(hwnd, msg, wparam, lparam):
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


_proc_ref = WNDPROC(_wndproc)
user32.DefWindowProcW.restype = ctypes.c_longlong
user32.DefWindowProcW.argtypes = [
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]
user32.RegisterClassW.argtypes = [ctypes.c_void_p]
user32.CreateWindowExW.restype = wintypes.HWND
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    ctypes.c_void_p,
]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UpdateWindow.argtypes = [wintypes.HWND]
user32.PeekMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
    wintypes.UINT,
]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]

hinst = kernel32.GetModuleHandleW(None)
wc = WNDCLASSW()
wc.lpfnWndProc = _proc_ref
wc.hInstance = hinst
wc.lpszClassName = CLASS_NAME
wc.hbrBackground = 6  # COLOR_WINDOW + 1
user32.RegisterClassW(ctypes.byref(wc))

HWND = user32.CreateWindowExW(
    0,
    CLASS_NAME,
    TITLE,
    0x00CF0000,  # WS_OVERLAPPEDWINDOW
    80,
    80,
    320,
    240,
    None,
    None,
    hinst,
    None,
)
user32.ShowWindow(HWND, 5)  # SW_SHOW
user32.UpdateWindow(HWND)
print("READY", flush=True)

msg = wintypes.MSG()
deadline = time.time() + LIFETIME
while time.time() < deadline:
    while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    time.sleep(0.01)
"""


class ChildWindow:
    """一个真实的子进程窗口，供实机用例销毁。"""

    def __init__(self, proc: subprocess.Popen, hwnd: int, title: str) -> None:
        self.proc = proc
        self.hwnd = hwnd
        self.title = title

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - 极端卡死
            pass

    def alive(self) -> bool:
        return self.proc.poll() is None


@pytest.fixture()
def child_window():
    """起一个子进程窗口；起不来就 skip（无桌面/无权限），绝不伪造通过。"""
    if not w32.IS_WINDOWS:
        pytest.skip("仅 Windows 实机")
    title = f"ZDH-Capture-Test-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    class_name = f"ZdhTestWnd{uuid.uuid4().hex[:8]}"
    proc = subprocess.Popen(
        [sys.executable, "-c", _CHILD_WINDOW_SCRIPT, class_name, title, "120"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    hwnd = 0
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate()
            pytest.skip(f"子进程窗口创建失败：{err.strip() or out.strip()}")
        hwnd = w32.find_window(title)
        if hwnd:
            break
        time.sleep(0.02)
    if not hwnd:
        proc.kill()
        proc.wait(timeout=10)
        pytest.skip("20s 内未枚举到子进程窗口（无桌面会话/被安全桌面占用）")
    window = ChildWindow(proc, hwnd, title)
    try:
        yield window
    finally:
        window.kill()


@pytestmark_windows
def test_live_window_pid_and_process_gone_branch(child_window: ChildWindow) -> None:
    """实机：窗口 pid == 子进程 pid；窗口有效但 pid 已死 → 必须判 PROCESS_GONE。"""
    assert w32.window_pid(child_window.hwnd) == child_window.proc.pid
    assert w32.check_target(child_window.hwnd, child_window.proc.pid) is w32.TargetStatus.OK

    probe = subprocess.Popen([sys.executable, "-c", "pass"])
    probe.wait(timeout=30)
    assert _wait_until(lambda: w32.process_alive(probe.pid) is False, timeout_s=5.0)
    # 窗口还活着，但传入一个已退出进程的 pid：防御性分支必须命中
    assert w32.check_target(child_window.hwnd, probe.pid) is w32.TargetStatus.PROCESS_GONE


@pytestmark_windows
def test_live_bitblt_detects_process_exit_next_frame(child_window: ChildWindow) -> None:
    """实机主用例：真 BitBlt 采到帧 → 杀掉游戏进程 → 下一帧即检出并全松键软暂停。"""
    from capture.backends.gdi import BitBltSource

    cfg = CaptureConfig(window_title_keyword=child_window.title)
    source = BitBltSource(cfg)
    core = CaptureCore([("bitblt", source)], cfg)
    try:
        core.open_current()
    except Exception as exc:  # noqa: BLE001 - 实机环境不可控
        source.close()
        pytest.skip(f"BitBlt open 失败：{exc}")

    try:
        first = core.feed(source.grab(30), time.monotonic())
        if first is None:
            pytest.skip("未采到目标窗口画面（锁屏/会话不可见），本机不做断言")
        assert core.target_present is True
        assert Trigger.TARGET_GONE not in core.triggers

        child_window.kill()

        # 杀进程后开始计数：第几帧检出"目标消失"
        grabs_until_detect = 0
        detected = False
        for _ in range(50):
            grabs_until_detect += 1
            result = source.grab(30)
            now = time.monotonic()
            core.feed(result, now)
            core.tick(now)
            if Trigger.TARGET_GONE in core.triggers:
                detected = True
                break
            time.sleep(0.01)
        print(f"[live] grabs_until_detect={grabs_until_detect} result={result.status.value}")
        assert detected, "子进程被杀后未检出 TARGET_GONE"
        assert grabs_until_detect <= 5, f"检出过慢：{grabs_until_detect} 帧"
        assert result.status is GrabStatus.TARGET_GONE
        assert "窗口已销毁" in (result.error or "") or "进程已退出" in (result.error or "")

        # 不重建、不降级、不落 L2
        now = time.monotonic()
        core.tick(now)
        assert core.backend == "bitblt"
        assert Trigger.SOURCE_LOST not in core.triggers
        snap = core.snapshot(SafetyStateMachine(cfg.safety).snapshot(), now)
        assert snap.target_present is False
        assert snap.rebuild_count == 0

        # 安全状态机：L1 软暂停 + 首个动作全松键
        fsm = SafetyStateMachine(cfg.safety)
        actions = fsm.apply(core.triggers, now)
        kinds = [a.kind for a in actions]
        assert kinds[0] is ActionKind.RELEASE_ALL
        assert actions[0].level is SafetyLevel.L1
        assert actions[0].trigger is Trigger.TARGET_GONE
        assert fsm.level is SafetyLevel.L1
        assert core.last_frame is None
    finally:
        core.close()


@pytestmark_windows
def test_live_dxgi_detects_window_gone_while_desktop_keeps_producing(
    child_window: ChildWindow,
) -> None:
    """DXGI 专项：它复制的是**显示器**，目标窗口没了桌面照样出帧——必须靠目标检查拦住。

    这条用例是"私服掉线却一直按着键"这个 bug 的直接回归护栏：修复前 DXGI 在窗口消失后
    仍会持续产出合法桌面帧，上层永远收不到任何触发源。
    """
    from capture.backends.dxgi import DxgiSource

    cfg = CaptureConfig(window_title_keyword=child_window.title)
    source = DxgiSource(cfg)
    probe = source.probe(cfg)
    if not probe.available:
        pytest.skip(f"桌面复制不可用（{probe.reason}）")
    try:
        source.open(cfg)
    except Exception as exc:  # noqa: BLE001 - 实机环境不可控
        source.close()
        pytest.skip(f"DXGI open 失败：{exc}")

    try:
        result = source.grab(50)
        assert result.status in (GrabStatus.NEW_FRAME, GrabStatus.NO_NEW_FRAME)
        child_window.kill()
        detected = False
        for _ in range(50):
            result = source.grab(30)
            if result.status is GrabStatus.TARGET_GONE:
                detected = True
                break
            time.sleep(0.01)
        print(f"[live][dxgi] status={result.status.value} error={result.error}")
        assert detected, "DXGI 在目标窗口消失后仍在出帧（这正是要防的静默故障）"
        assert "窗口已销毁" in (result.error or "") or "进程已退出" in (result.error or "")
    finally:
        source.close()


@pytestmark_windows
def test_live_supervisor_poll_detects_loss_without_backend_help(
    child_window: ChildWindow,
) -> None:
    """兜底网：后端不上报时，监督器自己的 100ms 轮询也必须在目标消失后检出。"""
    cfg = CaptureConfig(window_title_keyword=child_window.title, target_poll_ms=50.0)
    clock = Clock()
    # 用假源出帧，专门逼监督器走 Win32 轮询路径（后端不参与判定）
    fake = FakeFrameSource(cfg, clock=clock)
    core = _core([("fake", fake)], cfg, clock)
    try:
        core.feed(fake.grab(), clock())
        core.tick(clock())
        assert Trigger.TARGET_GONE not in core.triggers

        child_window.kill()
        assert _wait_until(lambda: not w32.is_window(child_window.hwnd), timeout_s=5.0)

        detected_at = None
        for index in range(40):
            clock.advance(60)  # 60ms > target_poll_ms=50ms，每轮都会真的轮询
            core.tick(clock())
            if Trigger.TARGET_GONE in core.triggers:
                detected_at = index
                break
        assert detected_at is not None, "监督器轮询未检出目标消失"
        assert detected_at <= 2, f"轮询检出过慢：第 {detected_at + 1} 轮"
        print(f"[live] poll detections after {detected_at + 1} ticks")
        assert core.target_present is False
    finally:
        core.close()
