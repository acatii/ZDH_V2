"""采集层公共类型：帧、像素句柄、抓取结果、健康快照、抓屏源协议。

设计约束（M1 冻结）：
1. **对外元信息只走 ``core.contracts.FramePacket``**：像素与几何细节一律放在本模块的
   ``CapturedFrame`` / ``FrameSurface`` 里，绝不往契约里塞 ``memoryview`` 或 stride。
2. **像素零拷贝**：后端把像素写进池化 ``bytearray``，消费者拿到的是只读 ``memoryview``
   切片（不复制）。该视图只在下一帧发布前有效，消费者必须当轮用完。
3. **stride 显式**：所有像素访问必须用 ``FrameSurface.stride`` 而不是 ``width * 4`` 硬算，
   否则行对齐不同的后端（DXGI staging / DIB）会整帧错位。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import ClassVar, Protocol, runtime_checkable

from core.contracts import FramePacket

# 统一像素格式：BGRA8（4 字节/像素），所有后端在内部完成格式转换，不向上暴露差异。
PIX_FMT_BGRA8 = "bgra8"
BYTES_PER_PIXEL = 4


# --------------------------------------------------------------------------------------
# 像素句柄与缓冲池
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FrameSurface:
    """一帧像素的只读视图（零拷贝）。

    ``pixels`` 直接映射到池化缓冲，**不复制**；缓冲被下一帧覆盖后该视图内容即失效。
    需要跨帧保留的消费者必须自行 ``bytes(surface.pixels)`` 复制，并自行承担开销。
    """

    buffer_id: int
    width: int
    height: int
    stride: int
    pix_fmt: str
    pixels: memoryview

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError(f"帧尺寸必须为正: {self.width}x{self.height}")
        if self.stride < self.width * BYTES_PER_PIXEL:
            raise ValueError(
                f"stride 过小: stride={self.stride} 小于 width*4={self.width * BYTES_PER_PIXEL}"
            )
        need = self.stride * self.height
        if len(self.pixels) < need:
            raise ValueError(f"像素缓冲不足: 需要 {need} 字节，实际 {len(self.pixels)}")

    @property
    def nbytes(self) -> int:
        """有效像素字节数（含行尾填充）。"""
        return self.stride * self.height

    def row(self, y: int) -> memoryview:
        """取第 y 行的只读视图（按 stride 定位，避免行错位）。"""
        start = y * self.stride
        return self.pixels[start : start + self.width * BYTES_PER_PIXEL]

    def copy_to(self, dest: bytearray | memoryview) -> int:
        """把像素紧凑拷贝到目标缓冲（每行去掉尾部填充），返回写入字节数。"""
        tight = self.width * BYTES_PER_PIXEL
        if len(dest) < tight * self.height:
            raise ValueError(f"目标缓冲不足: 需要 {tight * self.height}，实际 {len(dest)}")
        for y in range(self.height):
            src = y * self.stride
            dst = y * tight
            dest[dst : dst + tight] = self.pixels[src : src + tight]
        return tight * self.height


class BufferPool:
    """固定容量的像素缓冲池：轮转复用，避免每帧 malloc 造成的抖动。

    池容量建议 3（写 1 / 正在读 1 / 备份 1）。容量为 1 时等价于"写入即覆盖正在用的帧"，
    仅适合单消费者且确认当轮用完的场景。
    """

    __slots__ = ("_buffers", "_cursor", "_capacity")

    def __init__(self, capacity: int = 3) -> None:
        if capacity < 1:
            raise ValueError(f"缓冲池容量必须 >= 1，实际 {capacity}")
        self._capacity = capacity
        self._buffers: list[bytearray] = []
        self._cursor = 0

    @property
    def capacity(self) -> int:
        """池容量。"""
        return self._capacity

    def acquire(self, nbytes: int) -> tuple[int, bytearray]:
        """取一块至少 ``nbytes`` 的缓冲，返回 ``(buffer_id, buffer)``；不足则扩容该槽。"""
        if nbytes <= 0:
            raise ValueError(f"请求字节数必须为正，实际 {nbytes}")
        if not self._buffers:
            self._buffers = [bytearray(nbytes) for _ in range(self._capacity)]
        buffer_id = self._cursor
        self._cursor = (self._cursor + 1) % self._capacity
        buf = self._buffers[buffer_id]
        if len(buf) < nbytes:
            buf = bytearray(nbytes)
            self._buffers[buffer_id] = buf
        return buffer_id, buf

    def surface(self, buffer_id: int, width: int, height: int, stride: int) -> FrameSurface:
        """把池中缓冲包装成只读零拷贝视图。"""
        if not 0 <= buffer_id < len(self._buffers):
            raise IndexError(f"buffer_id 越界: {buffer_id}")
        buf = self._buffers[buffer_id]
        view = memoryview(buf)[: stride * height].toreadonly()
        return FrameSurface(
            buffer_id=buffer_id,
            width=width,
            height=height,
            stride=stride,
            pix_fmt=PIX_FMT_BGRA8,
            pixels=view,
        )


# --------------------------------------------------------------------------------------
# 抓取结果
# --------------------------------------------------------------------------------------


class GrabStatus(str, Enum):
    """一次 ``grab`` 的三种结局；监督器据此决定复用/重建/降级。"""

    NEW_FRAME = "new_frame"
    """底层确认有新画面（DXGI 成功抛出新帧 / GDI 正常出图）。"""

    NO_NEW_FRAME = "no_new_frame"
    """底层明确表示"桌面无变化"（典型为 ``DXGI_ERROR_WAIT_TIMEOUT``）。

    **这不是失败、更不是黑屏**：必须复用上一帧、``captured_at`` 保持不变、``stale=True``。
    """

    FAILED = "failed"
    """本次抓取失败但链路可能还活着（尺寸为 0、设备忙、偶发 HRESULT）→ 累计后重建。"""

    LOST = "lost"
    """链路已断（``DXGI_ERROR_ACCESS_LOST`` 等）→ 立即重建，重建失败即降级。"""

    TARGET_GONE = "target_gone"
    """**目标本身消失**：窗口句柄失效 / 窗口被销毁 / 目标进程已退出。

    与 ``LOST`` 的关键区别（这条区别决定了私服掉线时按键会不会被一直按着）：

    - ``LOST`` 是"我的链路坏了"，重建/降级**有意义**，因此累计次数走降级链；
    - ``TARGET_GONE`` 是"要采的东西没了"，重建与降级**毫无意义**（换哪个后端都采不到），
      因此必须立刻上报安全触发并**暂停重建/降级**，等目标回来后由监督器强制重建一次。

    若把目标消失当成 ``LOST`` 处理，结果是：连续 3 次重建失败后整条降级链被打死并落
    ``L2`` 硬暂停——对一个"关掉客户端就会发生"的日常事件来说代价过高，且目标回来后要等
    10s 停留 + 3 次探测才可能回切。
    """


@dataclass(frozen=True, slots=True)
class RawFrame:
    """后端交付的原始帧：只含几何与像素，序号/世代/陈旧标记由监督器统一分配。"""

    width: int
    height: int
    captured_at: float
    window_focused: bool
    client_rect: tuple[int, int, int, int]
    black_suspect: bool = False
    dpi_scale: float = 1.0
    surface: FrameSurface | None = None

    @property
    def stride(self) -> int:
        """行字节数：有像素时取 surface 的真实 stride，否则按紧凑 BGRA8 计算。"""
        if self.surface is not None:
            return self.surface.stride
        return self.width * BYTES_PER_PIXEL


@dataclass(frozen=True, slots=True)
class GrabResult:
    """``FrameSource.grab`` 的返回：状态 + 可选帧 + 可选错误说明（永不抛异常给监督器）。"""

    status: GrabStatus
    frame: RawFrame | None = None
    error: str | None = None
    hresult: int | None = None

    def __post_init__(self) -> None:
        if self.status is GrabStatus.NEW_FRAME and self.frame is None:
            raise ValueError("NEW_FRAME 必须携带 RawFrame")
        if self.status is not GrabStatus.NEW_FRAME and self.frame is not None:
            raise ValueError(f"{self.status} 不应携带 RawFrame")

    @classmethod
    def new_frame(cls, frame: RawFrame) -> "GrabResult":
        """有新画面的正常返回。"""
        return cls(status=GrabStatus.NEW_FRAME, frame=frame)

    @classmethod
    def no_new_frame(cls, detail: str = "desktop unchanged") -> "GrabResult":
        """无新帧（复用上一帧），非错误。"""
        return cls(status=GrabStatus.NO_NEW_FRAME, error=detail)

    @classmethod
    def failed(cls, error: str, hresult: int | None = None) -> "GrabResult":
        """可恢复失败。"""
        return cls(status=GrabStatus.FAILED, error=error, hresult=hresult)

    @classmethod
    def lost(cls, error: str, hresult: int | None = None) -> "GrabResult":
        """链路丢失，需要重建。"""
        return cls(status=GrabStatus.LOST, error=error, hresult=hresult)

    @classmethod
    def target_gone(cls, error: str = "目标窗口/进程已消失") -> "GrabResult":
        """目标窗口或进程已消失：立即软暂停，**不重建、不降级**。"""
        return cls(status=GrabStatus.TARGET_GONE, error=error)


# --------------------------------------------------------------------------------------
# 对外帧（元信息严格挂在 FramePacket 上）
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CapturedFrame:
    """发布到单槽的完整帧：契约元信息 + 采集侧附加语义 + 可选像素句柄。

    字段分工（刻意分开，避免"契约里长出采集细节"）：
    - ``packet``：唯一对外元信息，逐字段来自 ``core.contracts.FramePacket``；
    - ``content_seq``：画面**内容**序号，仅新帧递增（stale 复用帧不递增）；
    - ``stale``：True 表示本帧是上一帧复用（底层无新帧）；此时 ``packet.captured_at`` 不变；
    - ``generation``：后端重建代数，变化即意味着坐标/尺寸映射可能失效；
    - ``surface``：零拷贝像素句柄；纯元信息来源（如 fake 源）可为 None。
    """

    packet: FramePacket
    content_seq: int
    stale: bool
    generation: int
    surface: FrameSurface | None = None

    @property
    def seq(self) -> int:
        """发布序号（含 stale 复用帧），即 ``packet.frame_seq``。"""
        return self.packet.frame_seq

    @property
    def black_suspect(self) -> bool:
        """疑似黑屏，与 ``packet.is_black`` 同源（不另存一份，杜绝两处不一致）。"""
        return self.packet.is_black

    def age_ms(self, now: float) -> float:
        """帧年龄（毫秒）：以内容产生时刻为准，stale 复用帧会持续变老——这是刻意的。"""
        return max(0.0, (now - self.packet.captured_at) * 1000.0)


# --------------------------------------------------------------------------------------
# 健康与探测
# --------------------------------------------------------------------------------------


class SourceState(str, Enum):
    """采集源状态机对外的粗粒度状态。"""

    OK = "ok"
    DEGRADED = "degraded"
    RECOVERING = "recovering"
    LOST = "lost"


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """静态可用性探测结果（不建长连接、不起线程）。"""

    available: bool
    reason: str = ""
    hint: tuple[tuple[str, str], ...] = ()

    @classmethod
    def ok(cls, **hint: object) -> "ProbeResult":
        """可用。"""
        return cls(available=True, reason="ok", hint=tuple((k, str(v)) for k, v in hint.items()))

    @classmethod
    def unavailable(cls, reason: str, **hint: object) -> "ProbeResult":
        """不可用（应被登记但排序时跳过）。"""
        return cls(available=False, reason=reason, hint=tuple((k, str(v)) for k, v in hint.items()))


@dataclass(frozen=True, slots=True)
class SourceHealth:
    """单个采集源的健康快照。"""

    backend: str
    state: SourceState
    last_error: str | None = None
    consecutive_failures: int = 0
    rebuild_count: int = 0
    new_frame_age_ms: float = 0.0
    grab_ms_avg: float = 0.0
    grab_ms_p99: float = 0.0


# --------------------------------------------------------------------------------------
# 异常
# --------------------------------------------------------------------------------------


class CaptureError(RuntimeError):
    """采集层基类异常。"""


class CaptureOpenError(CaptureError):
    """打开采集资源失败（构造 D3D 设备 / 取 DC / 定位窗口）。"""

    def __init__(self, message: str, hresult: int | None = None) -> None:
        super().__init__(message)
        self.hresult = hresult


class CaptureProbeError(CaptureError):
    """探测阶段失败（尚未建立任何资源）。"""


# --------------------------------------------------------------------------------------
# 插件协议
# --------------------------------------------------------------------------------------


@runtime_checkable
class FrameSource(Protocol):
    """抓屏插件契约：实现方只管"拿一帧给我"，降级/重建/判据全部由监督器决策。

    实现方铁律：
    - ``grab`` **不抛异常**，一律用 ``GrabResult`` 表达（含致命错误），避免采集线程被异常打断；
    - ``grab`` 一次只尝试一次，重试交给监督器；
    - ``close`` 必须幂等，且能在未 ``open`` 的情况下安全调用；
    - 不得在内部自行切换后端或自作主张丢弃连接。
    """

    backend: ClassVar[str]
    priority: ClassVar[int]

    def probe(self, cfg: object) -> ProbeResult:
        """静态可用性探测。"""

    def open(self, cfg: object) -> None:
        """建立资源；失败抛 ``CaptureOpenError``。"""

    def grab(self, deadline_ms: int) -> GrabResult:
        """阻塞至多 ``deadline_ms`` 抓一帧。"""

    def close(self) -> None:
        """幂等释放。"""

    @property
    def health(self) -> SourceHealth:
        """健康快照。"""


__all__ = [
    "PIX_FMT_BGRA8",
    "BYTES_PER_PIXEL",
    "FrameSurface",
    "BufferPool",
    "GrabStatus",
    "RawFrame",
    "GrabResult",
    "CapturedFrame",
    "SourceState",
    "ProbeResult",
    "SourceHealth",
    "CaptureError",
    "CaptureOpenError",
    "CaptureProbeError",
    "FrameSource",
]
