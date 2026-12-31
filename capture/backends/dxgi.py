"""DXGI Desktop Duplication 后端（首选）。

为什么首选它：复制的是**显示器**内容而不是窗口内容，因此窗口失焦/被部分遮挡时仍可采集，
这是"输入让权（失焦即软暂停）"策略能成立的前提。

关键语义（写死在这里，不允许上层再解释）：
- ``DXGI_ERROR_WAIT_TIMEOUT`` → ``NO_NEW_FRAME``：桌面**没有变化**，不是黑屏、不是失败，
  必须复用上一帧（由监督器完成）；
- ``DXGI_ERROR_ACCESS_LOST`` → ``LOST``：UAC 安全桌面、全屏独占切换、显示模式变更等，
  必须重建（关闭后重新 DuplicateOutput）；
- 输出尺寸变化（分辨率/显示器切换）→ ``LOST``，强制重建并让 ``generation`` 自增；
- 目标窗口句柄失效 / 目标进程退出 → ``TARGET_GONE``：桌面照样出帧，**必须靠这条检查**才能
  发现"游戏没了"，否则会拿着桌面画面继续按键（私服掉线即此场景）；
- 非 B8G8R8A8 格式（HDR/10bit）当前不支持，直接返回 ``FAILED`` 并说明原因，绝不猜格式。

实现说明：本模块用 ctypes 直调 COM（不引入第三方依赖）。vtable 索引由 Windows SDK
头文件核对得出（见各常量注释），任何 HRESULT 失败都转成 ``GrabResult``，不抛异常。
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes
from typing import ClassVar

import capture.win32 as w32
from capture.config import CaptureConfig
from capture.frame import (
    BYTES_PER_PIXEL,
    BufferPool,
    CaptureOpenError,
    FrameSurface,
    GrabResult,
    ProbeResult,
    RawFrame,
    SourceHealth,
    SourceState,
)

# ---- HRESULT ----
S_OK = 0
DXGI_ERROR_WAIT_TIMEOUT = 0x887A0027
DXGI_ERROR_ACCESS_LOST = 0x887A002A
DXGI_ERROR_INVALID_CALL = 0x887A0001
DXGI_ERROR_DEVICE_REMOVED = 0x887A0005
DXGI_ERROR_NOT_CURRENTLY_AVAILABLE = 0x887A0022
DXGI_ERROR_UNSUPPORTED = 0x887A0004

# ---- D3D11 常量 ----
D3D_DRIVER_TYPE_HARDWARE = 1
D3D_DRIVER_TYPE_WARP = 5
D3D11_SDK_VERSION = 7
D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x20
D3D11_USAGE_STAGING = 3
D3D11_CPU_ACCESS_READ = 0x20000
D3D11_MAP_READ = 1
DXGI_FORMAT_B8G8R8A8_UNORM = 87

# ---- vtable 索引（按 SDK 10.0.26100 头文件核对）----
VT_QUERY_INTERFACE = 0
VT_RELEASE = 2
VT_D3D11_DEVICE_CREATE_TEXTURE2D = 5
VT_D3D11_DEVICE_GET_IMMEDIATE_CONTEXT = 40
VT_D3D11_CONTEXT_MAP = 14
VT_D3D11_CONTEXT_UNMAP = 15
VT_D3D11_CONTEXT_COPY_RESOURCE = 47
VT_D3D11_TEXTURE2D_GET_DESC = 10
VT_IDXGIDEVICE_GET_ADAPTER = 7
VT_IDXGIADAPTER_ENUM_OUTPUTS = 7
VT_IDXGIOUTPUT_GET_DESC = 7
VT_IDXGIOUTPUT1_DUPLICATE_OUTPUT = 22
VT_IDXGIOUTPUTDUPLICATION_GET_DESC = 7
VT_IDXGIOUTPUTDUPLICATION_ACQUIRE_NEXT_FRAME = 8
VT_IDXGIOUTPUTDUPLICATION_RELEASE_FRAME = 14


class GUID(ctypes.Structure):
    """Win32 GUID。"""

    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    def __str__(self) -> str:  # pragma: no cover - 排障用
        d4 = "".join(f"{b:02X}" for b in self.Data4)
        return f"{self.Data1:08X}-{self.Data2:04X}-{self.Data3:04X}-{d4}"


def _guid(text: str) -> GUID:
    """从 ``xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx`` 构造 GUID。"""
    parts = text.split("-")
    if len(parts) != 5:
        raise ValueError(f"非法 GUID: {text}")
    data4 = bytes.fromhex(parts[3] + parts[4])
    return GUID(
        Data1=int(parts[0], 16),
        Data2=int(parts[1], 16),
        Data3=int(parts[2], 16),
        Data4=(ctypes.c_ubyte * 8)(*data4),
    )


IID_IDXGIDevice = _guid("54ec77fa-1377-44e6-8c32-88fd5f44c84c")
IID_IDXGIOutput1 = _guid("00cddea8-939b-4b83-a340-a685226666cc")
IID_ID3D11Texture2D = _guid("6f15aaf2-d208-4e89-9ab4-489535d34f9c")


class RECT(ctypes.Structure):
    """RECT（重用 wintypes 定义会与 byref 类型不匹配，这里显式声明）。"""

    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class DXGI_OUTPUT_DESC(ctypes.Structure):
    """DXGI_OUTPUT_DESC。

    注意字段顺序：**DeviceName 在最前**（`WCHAR[32]`），RECT 在其后 —— 按直觉写会读到位移
    32 字节的垃圾坐标（实机踩过，见 M1 实机日志）。
    """

    _fields_ = [
        ("DeviceName", wintypes.WCHAR * 32),
        ("DesktopCoordinates", RECT),
        ("AttachedToDesktop", wintypes.BOOL),
        ("Rotation", wintypes.UINT),
        ("Monitor", ctypes.c_void_p),
    ]


class DXGI_OUTDUPL_DESC(ctypes.Structure):
    """DXGI_OUTDUPL_DESC（只需要尺寸与旋转）。"""

    _fields_ = [
        ("Width", wintypes.UINT),
        ("Height", wintypes.UINT),
        ("RefreshRateNumerator", wintypes.UINT),
        ("RefreshRateDenominator", wintypes.UINT),
        ("Format", wintypes.UINT),
        ("ScanlineOrdering", wintypes.UINT),
        ("Scaling", wintypes.UINT),
        ("Rotation", wintypes.UINT),
        ("DesktopImageInSystemMemory", wintypes.BOOL),
    ]


class DXGI_OUTDUPL_FRAME_INFO(ctypes.Structure):
    """DXGI_OUTDUPL_FRAME_INFO；LastPresentTime 用于推断真实出帧时刻。"""

    _fields_ = [
        ("LastPresentTime", ctypes.c_longlong),
        ("LastMouseUpdateTime", ctypes.c_longlong),
        ("AccumulatedFrames", wintypes.UINT),
        ("RectsCoalesced", wintypes.BOOL),
        ("ProtectedContent", wintypes.BOOL),
        ("TotalMetadataBufferSize", wintypes.UINT),
        ("PointerShapeBufferSize", wintypes.UINT),
    ]


class D3D11_TEXTURE2D_DESC(ctypes.Structure):
    """D3D11_TEXTURE2D_DESC。"""

    _fields_ = [
        ("Width", wintypes.UINT),
        ("Height", wintypes.UINT),
        ("MipLevels", wintypes.UINT),
        ("ArraySize", wintypes.UINT),
        ("Format", wintypes.UINT),
        ("SampleCount", wintypes.UINT),
        ("SampleQuality", wintypes.UINT),
        ("Usage", wintypes.UINT),
        ("BindFlags", wintypes.UINT),
        ("CPUAccessFlags", wintypes.UINT),
        ("MiscFlags", wintypes.UINT),
    ]


class D3D11_MAPPED_SUBRESOURCE(ctypes.Structure):
    """D3D11_MAPPED_SUBRESOURCE：RowPitch 是行对齐后的真实 stride。"""

    _fields_ = [
        ("pData", ctypes.c_void_p),
        ("RowPitch", wintypes.UINT),
        ("DepthPitch", wintypes.UINT),
    ]


def _com(ptr: int, index: int, restype, argtypes: tuple) -> ctypes._CFuncPtr:  # noqa: SLF001
    """取 COM 对象第 index 个方法的函数指针（vtable 直调）。"""
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(restype, *argtypes)
    return proto(vtable[index])


def _release(ptr: int | None) -> None:
    """释放一个 COM 引用（重复释放是黑客行为，这里只做非空校验）。"""
    if not ptr:
        return
    try:
        _com(ptr, VT_RELEASE, wintypes.ULONG, [ctypes.c_void_p])(ptr)
    except Exception:  # noqa: BLE001 - 释放失败不值得让采集崩掉
        pass


def _query_interface(ptr: int, iid: GUID) -> int | None:
    """QueryInterface 取新接口，失败返回 None。"""
    if not ptr:
        return None
    out = ctypes.c_void_p()
    hr = _com(ptr, VT_QUERY_INTERFACE, ctypes.c_long, [ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)])(
        ptr, ctypes.byref(iid), ctypes.byref(out)
    )
    if hr != S_OK or not out.value:
        return None
    return int(out.value)


class DxgiSource:
    """DXGI 桌面复制源。"""

    backend = "dxgi"
    priority = 10

    def __init__(self, cfg: CaptureConfig) -> None:
        self._cfg = cfg
        self._pool = BufferPool(cfg.buffer_pool_size)
        self._device: int | None = None
        self._context: int | None = None
        self._dupl: int | None = None
        self._staging: int | None = None
        self._out_left = 0
        self._out_top = 0
        self._out_width = 0
        self._out_height = 0
        self._format = 0
        self._hwnd = 0
        self._pid = 0
        self._opened = False
        self._last_error: str | None = None
        self._rebuild_count = 0
        self._grab_ms: list[float] = []
        self._dll = None

    # ---------------------------------------------------------------- 生命周期

    def probe(self, cfg: CaptureConfig | None = None) -> ProbeResult:
        """探测：Windows + 能建 D3D11 设备 + 能定位输出。"""
        if not w32.IS_WINDOWS:
            return ProbeResult.unavailable("非 Windows 平台")
        cfg = cfg or self._cfg
        try:
            dll = ctypes.WinDLL("d3d11", use_last_error=True)
            device, context, _fl = self._create_device(dll, D3D_DRIVER_TYPE_HARDWARE)
        except Exception as exc:  # noqa: BLE001 - 探测阶段一律降级
            return ProbeResult.unavailable(f"D3D11 设备创建失败: {exc}")
        try:
            adapter = self._get_adapter(device)
            if adapter is None:
                return ProbeResult.unavailable("取 IDXGIDevice/IDXGIAdapter 失败")
            output = self._enum_output(adapter, max(0, int(cfg.output_index)))
            if output is None:
                return ProbeResult.unavailable(f"输出 {cfg.output_index} 不存在")
            desc = DXGI_OUTPUT_DESC()
            hr = _com(output, VT_IDXGIOUTPUT_GET_DESC, ctypes.c_long, [ctypes.c_void_p, ctypes.POINTER(DXGI_OUTPUT_DESC)])(
                output, ctypes.byref(desc)
            )
            _release(output)
            _release(adapter)
            if hr != S_OK:
                return ProbeResult.unavailable(f"DXGIOutput::GetDesc 失败 hr=0x{hr & 0xFFFFFFFF:08X}")
            return ProbeResult.ok(
                monitor=desc.DeviceName,
                rect=f"{desc.DesktopCoordinates.left},{desc.DesktopCoordinates.top},"
                f"{desc.DesktopCoordinates.right},{desc.DesktopCoordinates.bottom}",
            )
        finally:
            _release(context)
            _release(device)

    def open(self, cfg: CaptureConfig | None = None) -> None:
        """建立 D3D11 设备 + 桌面复制；失败抛 ``CaptureOpenError``。"""
        if not w32.IS_WINDOWS:
            raise CaptureOpenError("dxgi: 非 Windows 平台不可用")
        cfg = cfg or self._cfg
        self._dll = ctypes.WinDLL("d3d11", use_last_error=True)
        device, context, _ = self._create_device(self._dll, D3D_DRIVER_TYPE_HARDWARE)
        self._device = device
        self._context = context
        try:
            adapter = self._get_adapter(device)
            if adapter is None:
                raise CaptureOpenError("dxgi: 取 IDXGIAdapter 失败")
            try:
                output = self._enum_output(adapter, max(0, int(cfg.output_index)))
                if output is None:
                    raise CaptureOpenError(f"dxgi: 输出 {cfg.output_index} 不存在")
                try:
                    desc = DXGI_OUTPUT_DESC()
                    hr = _com(
                        output,
                        VT_IDXGIOUTPUT_GET_DESC,
                        ctypes.c_long,
                        [ctypes.c_void_p, ctypes.POINTER(DXGI_OUTPUT_DESC)],
                    )(output, ctypes.byref(desc))
                    if hr != S_OK:
                        raise CaptureOpenError(f"dxgi: GetDesc 失败 hr=0x{hr & 0xFFFFFFFF:08X}")
                    self._out_left = int(desc.DesktopCoordinates.left)
                    self._out_top = int(desc.DesktopCoordinates.top)
                    output1 = _query_interface(output, IID_IDXGIOutput1)
                    if output1 is None:
                        raise CaptureOpenError("dxgi: QI IDXGIOutput1 失败（系统过旧）")
                    try:
                        dupl = ctypes.c_void_p()
                        hr = _com(
                            output1,
                            VT_IDXGIOUTPUT1_DUPLICATE_OUTPUT,
                            ctypes.c_long,
                            [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                        )(output1, device, ctypes.byref(dupl))
                        if hr != S_OK or not dupl.value:
                            code = hr & 0xFFFFFFFF
                            hint = {
                                DXGI_ERROR_NOT_CURRENTLY_AVAILABLE: "已有程序在复制该输出/会话不可用",
                                DXGI_ERROR_UNSUPPORTED: "平台不支持桌面复制",
                                DXGI_ERROR_ACCESS_LOST: "安全桌面/独占全屏占用中",
                            }.get(code, "未知")
                            raise CaptureOpenError(
                                f"dxgi: DuplicateOutput 失败 hr=0x{code:08X}（{hint}）", hresult=code
                            )
                        self._dupl = int(dupl.value)
                    finally:
                        _release(output1)
                finally:
                    _release(output)
            finally:
                _release(adapter)

            dup_desc = DXGI_OUTDUPL_DESC()
            hr = _com(
                self._dupl,
                VT_IDXGIOUTPUTDUPLICATION_GET_DESC,
                ctypes.c_long,
                [ctypes.c_void_p, ctypes.POINTER(DXGI_OUTDUPL_DESC)],
            )(self._dupl, ctypes.byref(dup_desc))
            if hr != S_OK:
                raise CaptureOpenError(f"dxgi: OutputDuplication::GetDesc 失败 hr={hr}")
            self._out_width = int(dup_desc.Width)
            self._out_height = int(dup_desc.Height)
            self._format = int(dup_desc.Format)
            if self._out_width <= 0 or self._out_height <= 0:
                raise CaptureOpenError("dxgi: 输出尺寸为 0")
            if self._format != DXGI_FORMAT_B8G8R8A8_UNORM:
                raise CaptureOpenError(
                    f"dxgi: 暂不支持输出格式 {self._format}（仅 B8G8R8A8_UNORM），"
                    "HDR/10bit 需关闭 HDR 或在 M3 补格式转换"
                )
            self._hwnd = 0
            self._pid = 0
            if cfg.window_title_keyword or cfg.window_class:
                self._hwnd = w32.find_window(cfg.window_title_keyword, cfg.window_class)
                if not self._hwnd:
                    raise CaptureOpenError(
                        f"dxgi: 未找到目标窗口 keyword={cfg.window_title_keyword!r}"
                    )
                self._pid = w32.window_pid(self._hwnd)
            self._opened = True
            self._last_error = None
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        """幂等释放全部 COM 引用与像素缓冲。"""
        self._release_staging()
        _release(self._dupl)
        _release(self._context)
        _release(self._device)
        self._dupl = None
        self._context = None
        self._device = None
        self._opened = False

    @property
    def health(self) -> SourceHealth:
        avg = sum(self._grab_ms) / len(self._grab_ms) if self._grab_ms else 0.0
        p99 = 0.0
        if self._grab_ms:
            ordered = sorted(self._grab_ms)
            p99 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.99))]
        return SourceHealth(
            backend=self.backend,
            state=SourceState.OK if self._last_error is None else SourceState.DEGRADED,
            last_error=self._last_error,
            rebuild_count=self._rebuild_count,
            grab_ms_avg=avg,
            grab_ms_p99=p99,
        )

    def mark_rebuilt(self) -> None:
        """由监督器在重建成功后调用，用于健康计数。"""
        self._rebuild_count += 1

    # ---------------------------------------------------------------- 抓取

    def grab(self, deadline_ms: int = 16) -> GrabResult:
        """抓一帧。三态语义见模块文档字符串。"""
        started = time.perf_counter()
        try:
            if not self._opened or not self._dupl or not self._context:
                return GrabResult.failed("dxgi: 未 open")
            # 目标存活：DXGI 复制的是**显示器**，目标窗口消失时桌面照样出帧，
            # 因此这条检查是"游戏进程直接消失"唯一可靠的检出点（缺了它就会一直按着键）。
            target = w32.check_target(self._hwnd, self._pid)
            if target is w32.TargetStatus.WINDOW_GONE:
                self._last_error = "dxgi: 目标窗口已销毁（句柄失效）"
                return GrabResult.target_gone(self._last_error)
            if target is w32.TargetStatus.PROCESS_GONE:
                self._last_error = f"dxgi: 目标进程已退出 pid={self._pid}"
                return GrabResult.target_gone(self._last_error)

            frame_info = DXGI_OUTDUPL_FRAME_INFO()
            resource = ctypes.c_void_p()
            hr = _com(
                self._dupl,
                VT_IDXGIOUTPUTDUPLICATION_ACQUIRE_NEXT_FRAME,
                ctypes.c_long,
                [
                    ctypes.c_void_p,
                    wintypes.UINT,
                    ctypes.POINTER(DXGI_OUTDUPL_FRAME_INFO),
                    ctypes.POINTER(ctypes.c_void_p),
                ],
            )(self._dupl, max(0, int(deadline_ms)), ctypes.byref(frame_info), ctypes.byref(resource))

            hr &= 0xFFFFFFFF
            if hr == DXGI_ERROR_WAIT_TIMEOUT:
                # 桌面无变化：不是黑屏、不是失败。
                return GrabResult.no_new_frame("dxgi: WAIT_TIMEOUT（桌面无变化）")
            if hr == DXGI_ERROR_ACCESS_LOST:
                self._last_error = "dxgi: ACCESS_LOST"
                return GrabResult.lost(self._last_error, hresult=hr)
            if hr != S_OK:
                self._last_error = f"dxgi: AcquireNextFrame hr=0x{hr:08X}"
                return GrabResult.failed(self._last_error, hresult=hr)
            if not resource.value:
                return GrabResult.no_new_frame("dxgi: 空资源（视为无新帧）")

            texture = _query_interface(int(resource.value), IID_ID3D11Texture2D)
            try:
                if texture is None:
                    return GrabResult.failed("dxgi: QI ID3D11Texture2D 失败")
                tex_desc = D3D11_TEXTURE2D_DESC()
                # GetDesc 返回 void：不能用返回值判成败，只能看结构体是否被填。
                _com(
                    texture,
                    VT_D3D11_TEXTURE2D_GET_DESC,
                    None,
                    [ctypes.c_void_p, ctypes.POINTER(D3D11_TEXTURE2D_DESC)],
                )(texture, ctypes.byref(tex_desc))
                if int(tex_desc.Width) <= 0 or int(tex_desc.Height) <= 0:
                    return GrabResult.failed("dxgi: Texture2D::GetDesc 未填出尺寸")
                if (int(tex_desc.Width), int(tex_desc.Height)) != (
                    self._out_width,
                    self._out_height,
                ):
                    # 分辨率/显示器变了：必须重建，交给监督器。
                    self._last_error = "dxgi: 输出尺寸变化，需要重建"
                    return GrabResult.lost(self._last_error)

                staging = self._ensure_staging(int(tex_desc.Width), int(tex_desc.Height))
                if staging is None:
                    return GrabResult.failed("dxgi: 创建 staging 纹理失败")

                _com(
                    self._context,
                    VT_D3D11_CONTEXT_COPY_RESOURCE,
                    None,
                    [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p],
                )(self._context, staging, texture)

                crop = self._crop_rect()
                if crop is None:
                    if self._hwnd and not w32.is_window(self._hwnd):
                        self._last_error = "dxgi: 目标窗口已销毁（裁剪区失败）"
                        return GrabResult.target_gone(self._last_error)
                    return GrabResult.failed("dxgi: 目标窗口不在该输出范围内")

                mapped = D3D11_MAPPED_SUBRESOURCE()
                hr3 = _com(
                    self._context,
                    VT_D3D11_CONTEXT_MAP,
                    ctypes.c_long,
                    [
                        ctypes.c_void_p,
                        ctypes.c_void_p,
                        wintypes.UINT,
                        wintypes.UINT,
                        wintypes.UINT,
                        ctypes.POINTER(D3D11_MAPPED_SUBRESOURCE),
                    ],
                )(self._context, staging, 0, D3D11_MAP_READ, 0, ctypes.byref(mapped))
                if hr3 != S_OK or not mapped.pData:
                    return GrabResult.failed(f"dxgi: Map 失败 hr=0x{hr3 & 0xFFFFFFFF:08X}")
                try:
                    result = self._copy_out(mapped, crop, frame_info)
                finally:
                    _com(
                        self._context,
                        VT_D3D11_CONTEXT_UNMAP,
                        None,
                        [ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT],
                    )(self._context, staging, 0)
                return result
            finally:
                _release(texture)
                _com(
                    self._dupl,
                    VT_IDXGIOUTPUTDUPLICATION_RELEASE_FRAME,
                    ctypes.c_long,
                    [ctypes.c_void_p],
                )(self._dupl)
        except OSError as exc:  # pragma: no cover - 依赖系统调用
            return GrabResult.failed(f"dxgi: {exc}")
        finally:
            self._grab_ms.append((time.perf_counter() - started) * 1000.0)
            if len(self._grab_ms) > 240:
                del self._grab_ms[:120]

    # ---------------------------------------------------------------- 内部

    def _copy_out(
        self,
        mapped: D3D11_MAPPED_SUBRESOURCE,
        crop: tuple[int, int, int, int],
        frame_info: DXGI_OUTDUPL_FRAME_INFO,
    ) -> GrabResult:
        """把映射后的整屏像素按裁剪区拷进池化缓冲（stride 显式，逐行拷贝）。"""
        x0, y0, x1, y1 = crop
        width = x1 - x0
        height = y1 - y0
        if width <= 0 or height <= 0:
            return GrabResult.failed("dxgi: 裁剪区为空")
        stride = width * BYTES_PER_PIXEL
        buffer_id, buf = self._pool.acquire(stride * height)
        src_pitch = int(mapped.RowPitch)
        src_base = int(mapped.pData)
        row_bytes = width * BYTES_PER_PIXEL
        # 目标缓冲只包装一次（from_buffer 是零拷贝）；逐行 memmove，不假设 pitch == width*4。
        dst_view = (ctypes.c_char * (stride * height)).from_buffer(buf)
        dst_base = ctypes.addressof(dst_view)
        for row in range(height):
            src_off = (y0 + row) * src_pitch + x0 * BYTES_PER_PIXEL
            ctypes.memmove(dst_base + row * stride, src_base + src_off, row_bytes)
        surface: FrameSurface = self._pool.surface(buffer_id, width, height, stride)
        # LastPresentTime 是 QPC 100ns 单位；为与 core 契约单位一致，仍用调用时刻的单调秒。
        now = time.monotonic()
        return GrabResult.new_frame(
            RawFrame(
                width=width,
                height=height,
                captured_at=now,
                window_focused=w32.is_foreground(self._hwnd),
                client_rect=(0, 0, width, height),
                black_suspect=False,
                dpi_scale=w32.dpi_scale_for_window(self._hwnd),
                surface=surface,
            )
        )

    def _crop_rect(self) -> tuple[int, int, int, int] | None:
        """计算在输出内的裁剪矩形；无窗口时取整输出。"""
        if not self._hwnd:
            return (0, 0, self._out_width, self._out_height)
        rect = w32.client_rect_on_screen(self._hwnd)
        if rect is None:
            return None
        left, top, right, bottom = rect
        x0 = max(0, left - self._out_left)
        y0 = max(0, top - self._out_top)
        x1 = min(self._out_width, right - self._out_left)
        y1 = min(self._out_height, bottom - self._out_top)
        if x1 - x0 < 8 or y1 - y0 < 8:
            return None
        return (x0, y0, x1, y1)

    def _ensure_staging(self, width: int, height: int) -> int | None:
        """按输出尺寸准备 staging 纹理（尺寸不变则复用）。"""
        if self._staging is not None:
            return self._staging
        desc = D3D11_TEXTURE2D_DESC()
        desc.Width = width
        desc.Height = height
        desc.MipLevels = 1
        desc.ArraySize = 1
        desc.Format = self._format
        desc.SampleCount = 1
        desc.SampleQuality = 0
        desc.Usage = D3D11_USAGE_STAGING
        desc.BindFlags = 0
        desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ
        desc.MiscFlags = 0
        texture = ctypes.c_void_p()
        hr = _com(
            self._device,
            VT_D3D11_DEVICE_CREATE_TEXTURE2D,
            ctypes.c_long,
            [
                ctypes.c_void_p,
                ctypes.POINTER(D3D11_TEXTURE2D_DESC),
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            ],
        )(self._device, ctypes.byref(desc), None, ctypes.byref(texture))
        if hr != S_OK or not texture.value:
            self._last_error = f"dxgi: CreateTexture2D(staging) 失败 hr=0x{hr & 0xFFFFFFFF:08X}"
            return None
        self._staging = int(texture.value)
        return self._staging

    def _release_staging(self) -> None:
        _release(self._staging)
        self._staging = None

    def _create_device(self, dll, driver_type: int):
        """建 D3D11 设备与即时上下文。"""
        dll.D3D11CreateDevice.argtypes = [
            ctypes.c_void_p,  # IDXGIAdapter*
            ctypes.c_int,  # D3D_DRIVER_TYPE
            ctypes.c_void_p,  # HMODULE
            wintypes.UINT,  # Flags
            ctypes.c_void_p,  # const D3D_FEATURE_LEVEL*
            wintypes.UINT,  # FeatureLevels
            wintypes.UINT,  # SDKVersion
            ctypes.POINTER(ctypes.c_void_p),  # ID3D11Device**
            ctypes.POINTER(ctypes.c_uint),  # D3D_FEATURE_LEVEL*
            ctypes.POINTER(ctypes.c_void_p),  # ID3D11DeviceContext**
        ]
        dll.D3D11CreateDevice.restype = ctypes.c_long
        device = ctypes.c_void_p()
        context = ctypes.c_void_p()
        feature_level = ctypes.c_uint(0)
        hr = dll.D3D11CreateDevice(
            None,
            driver_type,
            None,
            D3D11_CREATE_DEVICE_BGRA_SUPPORT,
            None,
            0,
            D3D11_SDK_VERSION,
            ctypes.byref(device),
            ctypes.byref(feature_level),
            ctypes.byref(context),
        )
        hr &= 0xFFFFFFFF
        if hr != S_OK or not device.value:
            raise CaptureOpenError(f"dxgi: D3D11CreateDevice 失败 hr=0x{hr:08X}", hresult=hr)
        if not context.value:
            # 某些驱动下即时上下文需要显式取一次。
            ctx = ctypes.c_void_p()
            hr2 = _com(
                int(device.value),
                VT_D3D11_DEVICE_GET_IMMEDIATE_CONTEXT,
                None,
                [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
            )(int(device.value), ctypes.byref(ctx))
            if hr2 is not None and ctx.value:  # pragma: no cover
                context = ctx
        if not context.value:
            _release(int(device.value))
            raise CaptureOpenError("dxgi: 取 D3D11 即时上下文失败")
        return int(device.value), int(context.value), int(feature_level.value)

    def _get_adapter(self, device: int) -> int | None:
        """device → IDXGIDevice → IDXGIAdapter。"""
        dxgi_device = _query_interface(device, IID_IDXGIDevice)
        if dxgi_device is None:
            return None
        adapter = ctypes.c_void_p()
        hr = _com(
            dxgi_device,
            VT_IDXGIDEVICE_GET_ADAPTER,
            ctypes.c_long,
            [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
        )(dxgi_device, ctypes.byref(adapter))
        _release(dxgi_device)
        if hr != S_OK or not adapter.value:
            return None
        return int(adapter.value)

    def _enum_output(self, adapter: int, index: int) -> int | None:
        """EnumOutputs(index)。"""
        output = ctypes.c_void_p()
        hr = _com(
            adapter,
            VT_IDXGIADAPTER_ENUM_OUTPUTS,
            ctypes.c_long,
            [ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p)],
        )(adapter, index, ctypes.byref(output))
        if hr != S_OK or not output.value:
            return None
        return int(output.value)


__all__ = ["DxgiSource"]
