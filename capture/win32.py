"""Win32 薄封装：窗口定位、DPI、客户区坐标、前台/最小化、最后输入时间。

边界：本模块只提供"读"能力与 GDI/DC 基础声明，**不包含任何会改变系统状态的调用**
（不 SetForegroundWindow、不 SetFocus、不 AttachThreadInput、不模拟输入）。

非 Windows 平台上所有函数安全降级：``IS_WINDOWS`` 为 False，调用返回"不可用"，绝不抛
ImportError，保证测试可以在任意平台 import 本包。
"""

from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass
from enum import Enum

try:  # 非 Windows 平台 ctypes.wintypes 导入即失败，不能让整个 capture 包不可 import。
    from ctypes import wintypes
except Exception:  # noqa: BLE001 - 仅用于保持跨平台可导入性
    wintypes = None  # type: ignore[assignment]

IS_WINDOWS = sys.platform == "win32"

_user32: ctypes.WinDLL | None = None
_gdi32: ctypes.WinDLL | None = None
_kernel32: ctypes.WinDLL | None = None

# ---- 常量（避免魔法数字散落）----
SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
PW_CLIENTONLY = 0x00000001
PW_RENDERFULLCONTENT = 0x00000002
BI_RGB = 0
DIB_RGB_COLORS = 0
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)

# ---- 进程存活探测用常量 ----
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
STILL_ACTIVE = 259
WAIT_TIMEOUT = 0x00000102
ERROR_INVALID_PARAMETER = 87
ERROR_ACCESS_DENIED = 5


@dataclass(frozen=True, slots=True)
class WindowInfo:
    """一个候选窗口的最小信息。"""

    hwnd: int
    title: str
    class_name: str
    pid: int
    visible: bool

    def __str__(self) -> str:  # pragma: no cover - 排障用
        return f"hwnd=0x{self.hwnd:X} pid={self.pid} class={self.class_name!r} title={self.title!r}"


def _libs() -> tuple[ctypes.WinDLL, ctypes.WinDLL, ctypes.WinDLL]:
    """惰性加载并声明签名（只做一次）。"""
    global _user32, _gdi32, _kernel32
    if not IS_WINDOWS:
        raise OSError("Win32 不可用：当前平台不是 Windows")
    if _user32 is None:
        u = ctypes.WinDLL("user32", use_last_error=True)
        g = ctypes.WinDLL("gdi32", use_last_error=True)
        k = ctypes.WinDLL("kernel32", use_last_error=True)

        u.GetForegroundWindow.restype = wintypes.HWND
        u.GetForegroundWindow.argtypes = []

        u.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.GetClientRect.restype = wintypes.BOOL

        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.GetWindowRect.restype = wintypes.BOOL

        u.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        u.ClientToScreen.restype = wintypes.BOOL

        u.IsWindow.argtypes = [wintypes.HWND]
        u.IsWindow.restype = wintypes.BOOL

        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsWindowVisible.restype = wintypes.BOOL

        u.IsIconic.argtypes = [wintypes.HWND]
        u.IsIconic.restype = wintypes.BOOL

        u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u.GetWindowTextLengthW.restype = ctypes.c_int

        u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetWindowTextW.restype = ctypes.c_int

        u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetClassNameW.restype = ctypes.c_int

        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetWindowThreadProcessId.restype = wintypes.DWORD

        u.GetDC.argtypes = [wintypes.HWND]
        u.GetDC.restype = wintypes.HDC

        u.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        u.ReleaseDC.restype = ctypes.c_int

        u.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
        u.PrintWindow.restype = wintypes.BOOL

        u.GetSystemMetrics.argtypes = [ctypes.c_int]
        u.GetSystemMetrics.restype = ctypes.c_int

        u.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        u.SetProcessDpiAwarenessContext.restype = wintypes.BOOL

        u.GetLastInputInfo.argtypes = [ctypes.c_void_p]
        u.GetLastInputInfo.restype = wintypes.BOOL

        u.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
        u.EnumWindows.restype = wintypes.BOOL

        k.GetTickCount.argtypes = []
        k.GetTickCount.restype = wintypes.DWORD

        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE

        k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k.GetExitCodeProcess.restype = wintypes.BOOL

        k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k.WaitForSingleObject.restype = wintypes.DWORD

        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL

        # GetDpiForWindow 只在 Win10 1607+ 存在，缺失时回退 96 DPI。
        if hasattr(u, "GetDpiForWindow"):
            u.GetDpiForWindow.argtypes = [wintypes.HWND]
            u.GetDpiForWindow.restype = wintypes.UINT

        g.CreateCompatibleDC.argtypes = [wintypes.HDC]
        g.CreateCompatibleDC.restype = wintypes.HDC

        g.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
        g.CreateCompatibleBitmap.restype = wintypes.HBITMAP

        g.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        g.SelectObject.restype = wintypes.HGDIOBJ

        g.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        g.DeleteObject.restype = wintypes.BOOL

        g.DeleteDC.argtypes = [wintypes.HDC]
        g.DeleteDC.restype = wintypes.BOOL

        g.BitBlt.argtypes = [
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HDC,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.DWORD,
        ]
        g.BitBlt.restype = wintypes.BOOL

        g.GetDIBits.argtypes = [
            wintypes.HDC,
            wintypes.HBITMAP,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.UINT,
        ]
        g.GetDIBits.restype = ctypes.c_int

        _user32, _gdi32, _kernel32 = u, g, k
    return _user32, _gdi32, _kernel32


# --------------------------------------------------------------------------------------
# DPI
# --------------------------------------------------------------------------------------


def enable_per_monitor_dpi_awareness() -> bool:
    """声明 PER_MONITOR_AWARE_V2。

    **必须在进程入口调用一次**（UI 启动器或测试夹具），采集层只读结果。
    漏掉会导致客户区返回逻辑坐标，鼠标落点系统性偏移。
    """
    if not IS_WINDOWS:
        return False
    u, _, _ = _libs()
    try:
        return bool(u.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    except OSError:  # pragma: no cover - 极老系统无此 API
        return False


def dpi_scale_for_window(hwnd: int = 0) -> float:
    """窗口所在显示器的缩放比例（1.0 / 1.25 / 1.5 / 2.0）。"""
    if not IS_WINDOWS:
        return 1.0
    u, _, _ = _libs()
    if not hasattr(u, "GetDpiForWindow"):
        return 1.0
    try:
        dpi = int(u.GetDpiForWindow(wintypes.HWND(hwnd))) if hwnd else 96
    except OSError:  # pragma: no cover
        return 1.0
    return max(1.0, dpi / 96.0)


# --------------------------------------------------------------------------------------
# 窗口查询
# --------------------------------------------------------------------------------------


def is_window(hwnd: int) -> bool:
    """句柄是否仍然有效。"""
    if not IS_WINDOWS or not hwnd:
        return False
    u, _, _ = _libs()
    return bool(u.IsWindow(wintypes.HWND(hwnd)))


# --------------------------------------------------------------------------------------
# 目标存活探测（窗口句柄 / 进程）
# --------------------------------------------------------------------------------------
#
# 私服掉线的真实形态是"游戏进程直接消失"，窗口随之被销毁。要在这种情况下一帧都不误判，
# 必须同时看两个真值源，缺一不可：
#   1. ``IsWindow(hwnd)``：窗口被销毁 / 句柄失效（进程退出时窗口一定先被销毁）；
#   2. ``OpenProcess`` + ``GetExitCodeProcess``：进程已退出但窗口句柄仍被判"有效"的窗口
#      （句柄被复用、跨进程持有、WM_DESTROY 尚未处理完的极短窗口期）。
# 两个检查都是纯读，不改变任何系统状态，开销为微秒级，可以在每次 grab 前调用。


class TargetStatus(str, Enum):
    """目标（窗口 / 进程）存活状态。"""

    OK = "ok"
    """窗口有效且所属进程仍在运行。"""

    WINDOW_GONE = "window_gone"
    """窗口句柄失效：窗口被销毁（进程退出、客户端崩溃、主动关窗）。"""

    PROCESS_GONE = "process_gone"
    """窗口句柄看似有效，但所属进程已退出（防御性判定，覆盖句柄复用等边角）。"""

    UNAVAILABLE = "unavailable"
    """无法判定（非 Windows / 无窗口模式 / 传入空句柄），调用方必须**不要**当成消失。"""


def window_pid(hwnd: int) -> int:
    """窗口所属进程 id；取不到返回 0。"""
    if not IS_WINDOWS or not hwnd:
        return 0
    u, _, _ = _libs()
    pid = wintypes.DWORD(0)
    u.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return int(pid.value)


def process_alive(pid: int) -> bool:
    """进程是否仍在运行（只读，零阻塞：``WaitForSingleObject`` 超时给 0）。

    - 打不开句柄：``ERROR_ACCESS_DENIED`` 视为"存在但无权访问"（宁可判活，避免误暂停），
      其余错误（含 ``ERROR_INVALID_PARAMETER``）视为已退出；
    - 打得开：先看是否已 signaled（已退出），再用 ``GetExitCodeProcess`` 复核 ``STILL_ACTIVE``。
    """
    if not IS_WINDOWS or int(pid) <= 0:
        return False
    _, _, k = _libs()
    handle = k.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, int(pid)
    )
    if not handle:
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        if int(k.WaitForSingleObject(handle, 0)) == WAIT_TIMEOUT:
            return True
        code = wintypes.DWORD(0)
        if k.GetExitCodeProcess(handle, ctypes.byref(code)):
            return int(code.value) == STILL_ACTIVE
        return False
    finally:
        k.CloseHandle(handle)


def check_target(hwnd: int, pid: int = 0) -> TargetStatus:
    """判定目标窗口/进程是否还活着。

    ``pid`` 传 0 时自动从窗口反查（``GetWindowThreadProcessId``）；后端应在 ``open`` 时
    缓存一次 pid，之后每次 grab 直接传进来，省掉一次系统调用。
    """
    if not IS_WINDOWS or not hwnd:
        return TargetStatus.UNAVAILABLE
    if not is_window(hwnd):
        return TargetStatus.WINDOW_GONE
    actual_pid = int(pid) or window_pid(hwnd)
    if actual_pid > 0 and not process_alive(actual_pid):
        return TargetStatus.PROCESS_GONE
    return TargetStatus.OK


def is_minimized(hwnd: int) -> bool:
    """是否最小化（最小化时任何可见性依赖后端都会采到别人的画面）。"""
    if not IS_WINDOWS or not hwnd:
        return False
    u, _, _ = _libs()
    return bool(u.IsIconic(wintypes.HWND(hwnd)))


def foreground_hwnd() -> int:
    """当前前台窗口句柄（只读，不做任何抢焦点动作）。"""
    if not IS_WINDOWS:
        return 0
    u, _, _ = _libs()
    return int(u.GetForegroundWindow() or 0)


def is_foreground(hwnd: int) -> bool:
    """目标窗口是否在前台；``hwnd=0`` 视为无窗口模式，恒 True。"""
    if not hwnd:
        return True
    return foreground_hwnd() == hwnd


def window_title(hwnd: int) -> str:
    """读取窗口标题。"""
    if not IS_WINDOWS or not hwnd:
        return ""
    u, _, _ = _libs()
    length = int(u.GetWindowTextLengthW(wintypes.HWND(hwnd)))
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    u.GetWindowTextW(wintypes.HWND(hwnd), buf, length + 1)
    return buf.value


def window_class(hwnd: int) -> str:
    """读取窗口类名。"""
    if not IS_WINDOWS or not hwnd:
        return ""
    u, _, _ = _libs()
    buf = ctypes.create_unicode_buffer(256)
    u.GetClassNameW(wintypes.HWND(hwnd), buf, 256)
    return buf.value


def client_rect_on_screen(hwnd: int) -> tuple[int, int, int, int] | None:
    """客户区在屏幕上的物理像素矩形 ``(left, top, right, bottom)``；失败返回 None。"""
    if not IS_WINDOWS:
        return None
    u, _, _ = _libs()
    if hwnd:
        rc = wintypes.RECT()
        if not u.GetClientRect(wintypes.HWND(hwnd), ctypes.byref(rc)):
            return None
        width, height = rc.right - rc.left, rc.bottom - rc.top
        if width <= 0 or height <= 0:
            return None
        pt = wintypes.POINT(0, 0)
        if not u.ClientToScreen(wintypes.HWND(hwnd), ctypes.byref(pt)):
            return None
        return (int(pt.x), int(pt.y), int(pt.x) + width, int(pt.y) + height)

    vx = int(u.GetSystemMetrics(SM_XVIRTUALSCREEN))
    vy = int(u.GetSystemMetrics(SM_YVIRTUALSCREEN))
    vw = int(u.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    vh = int(u.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    if vw <= 0 or vh <= 0:
        return None
    return (vx, vy, vx + vw, vy + vh)


def last_input_age_ms() -> float | None:
    """距上一次**会话级**键鼠输入的毫秒数；不可用时返回 None。

    注意：该 API 无法区分"真人输入"与"本机 HID 注入"，因此只能与注入时间窗配合使用
    （见 ``capture.supervisor`` 的自注入豁免）。
    """

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    if not IS_WINDOWS:
        return None
    u, _, k = _libs()
    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not u.GetLastInputInfo(ctypes.byref(info)):
        return None
    tick = int(k.GetTickCount())
    return float((tick - int(info.dwTime)) & 0xFFFFFFFF)


# --------------------------------------------------------------------------------------
# 窗口枚举（按标题/类名定位目标窗口）
# --------------------------------------------------------------------------------------


def find_window(keyword: str = "", class_name: str = "") -> int:
    """按标题关键字（不区分大小写）与类名查找第一个可见顶层窗口；未找到返回 0。"""
    if not IS_WINDOWS:
        return 0
    u, _, _ = _libs()
    needle = keyword.lower()
    matches: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum(hwnd: int, _lparam: int) -> bool:  # pragma: no cover - 回调
        if not u.IsWindowVisible(wintypes.HWND(hwnd)):
            return True
        title = window_title(hwnd)
        if needle and needle not in title.lower():
            return True
        if class_name and window_class(hwnd) != class_name:
            return True
        if not needle and not class_name:
            return True
        matches.append(int(hwnd))
        return False  # 找到即停

    u.EnumWindows(_enum, 0)
    return matches[0] if matches else 0


__all__ = [
    "IS_WINDOWS",
    "SRCCOPY",
    "CAPTUREBLT",
    "PW_CLIENTONLY",
    "PW_RENDERFULLCONTENT",
    "BI_RGB",
    "DIB_RGB_COLORS",
    "WindowInfo",
    "TargetStatus",
    "enable_per_monitor_dpi_awareness",
    "dpi_scale_for_window",
    "is_window",
    "is_minimized",
    "foreground_hwnd",
    "is_foreground",
    "window_title",
    "window_class",
    "window_pid",
    "process_alive",
    "check_target",
    "client_rect_on_screen",
    "last_input_age_ms",
    "find_window",
]
