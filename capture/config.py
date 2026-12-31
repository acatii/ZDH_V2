"""采集层配置：所有可调参数集中在此，默认值取自 ``docs/CAPTURE_AND_HARDWARE.md``。

约定：
- 本模块只做参数校验与默认值，不读文件、不读环境变量（配置文件解析属于上层装配）；
- 时间一律毫秒或秒并显式写在字段名里（``*_ms`` / ``*_s``）；
- 构造期校验非法组合，避免"配错但能跑"的静默行为。
"""

from __future__ import annotations

from dataclasses import dataclass, field

# 后端名常量：与 ``FrameSource.backend`` 一一对应，避免各处写裸字符串。
BACKEND_DXGI = "dxgi"
BACKEND_BITBLT = "bitblt"
BACKEND_PRINTWINDOW = "printwindow"
BACKEND_MSS = "mss"
BACKEND_FAKE = "fake"

# 降级链默认顺序（priority 越小越优先）。PrintWindow 与 mss 同级，由 allow_backends 决定先后。
DEFAULT_ALLOW_BACKENDS: tuple[str, ...] = (
    BACKEND_DXGI,
    BACKEND_BITBLT,
    BACKEND_PRINTWINDOW,
    BACKEND_MSS,
)


@dataclass(frozen=True, slots=True)
class CaptureConfig:
    """抓屏配置。字段默认值均可在实机标定后覆盖。"""

    # ---- 目标与后端选择 ----
    window_title_keyword: str = ""
    """目标窗口标题关键字；空串表示"整个屏幕"（无窗口模式，仅供自检/单测）。"""

    window_class: str = ""
    """目标窗口类名（可选，比标题更稳）。"""

    output_index: int = 0
    """DXGI 输出（显示器）序号；多屏时指定复制哪一块。"""

    # ---- 标定几何守卫（尺寸 / DPI 不符即拒绝硬跑，见 capture/calibration.py）----
    expected_client_width: int = 0
    """标定时的客户区宽度；``0`` 表示**未声明标定**（整条守卫不生效，仅供自检/单测）。"""

    expected_client_height: int = 0
    """标定时的客户区高度；必须与宽度同时声明或同时留空。"""

    expected_dpi_scale: float = 0.0
    """标定时的 DPI 缩放；``0`` 表示只校验尺寸、不校验 DPI。"""

    dpi_tolerance: float = 0.01
    """DPI 比较容差（后端不同路径可能上报 1.0 与 1.0000001）。"""

    allow_backends: tuple[str, ...] = DEFAULT_ALLOW_BACKENDS
    """允许参与的降级链（白名单 + 顺序）。"""

    # ---- 帧年龄双阈值 ----
    max_frame_age_ms: float = 200.0
    """**精确动作门限**：超过则不允许基于该帧做精确坐标类决策（防止 300ms 前的画面）。"""

    pause_frame_age_ms: float = 200.0
    """**暂停门限**：超过则上报"帧过旧"安全触发；降级到兜底后端时由监督器放宽到 400ms。"""

    degraded_pause_frame_age_ms: float = 400.0
    """兜底后端下的暂停门限（M0 拍板：降级放宽新鲜度，而不是直接锁 L1）。"""

    # ---- 帧率判据（M0 拍板：降级判据是可观测指标）----
    target_fps: int = 60
    """期望帧率，用于计算单次 grab 的 deadline 与节流。"""

    degraded_fps: int = 30
    """兜底后端的采集节流上限。"""

    min_fps: float = 15.0
    """滑动窗口内低于此值 → 继续降级；全链皆低才报"帧率过低"。"""

    fps_window_s: float = 2.0
    """帧率统计的滑动窗口。"""

    grab_deadline_ms: int = 16
    """单次 grab 的阻塞上限（约 1 帧 @60Hz）。"""

    # ---- 黑屏判据 ----
    enable_black_check: bool = True
    black_consecutive: int = 3
    """连续多少帧判黑才上报安全触发（单帧抖动不算）。"""

    black_luma_threshold: float = 8.0
    """稀疏采样后的平均亮度阈值（0~255）；低于即疑似黑屏。"""

    black_grid: int = 16
    """稀疏采样网格边长：16 表示 16x16 = 256 个采样点。"""

    black_var_threshold: float = 3.0
    """亮度方差阈值：黑屏是"又暗又均匀"，只有暗但高方差更像过场动画。"""

    # ---- 重建 / 降级 / 回切 ----
    retry_backoff_ms: tuple[int, ...] = (0, 50, 150, 400)
    rebuild_max_attempts: int = 3
    """同一后端连续重建失败多少次即降级。"""

    upgrade_probe_interval_s: float = 10.0
    """尝试回切到更高优先级后端的探测周期。"""

    upgrade_confirm_count: int = 3
    """回切前要求连续探测成功次数（防抖动）。"""

    min_dwell_s: float = 10.0
    """当前后端最短停留时间，未满则不允许回切。"""

    stale_suspect_ms: float = 5000.0
    """长时间无新帧的怀疑阈值，超过即探测重建。"""

    allow_stale_reuse: bool = True
    """无新帧时是否复用上一帧（关闭则直接按失败累计）。"""

    # ---- 像素 ----
    buffer_pool_size: int = 3
    """像素池容量；3 = 写入中/读取中/备份各一。"""

    window_focus_required: bool = True
    """窗口失焦是否算安全触发（默认 True；无窗口模式下自动忽略）。"""

    target_poll_ms: float = 100.0
    """目标（窗口/进程）存活轮询周期。

    这是**兜底网**：真实后端在每次 grab 前都会自查目标，正常路径下的检测延迟约 1 帧
    （16ms）；本参数只约束"后端没能上报"时的最坏检出延迟。100ms 与失焦轮询
    （``SafetyConfig.focus_poll_ms``）对齐，且 EnumWindows 扫描不进入每帧路径。
    """

    # ---- 安全联动 ----
    safety: "SafetyConfig" = field(default_factory=lambda: SafetyConfig())

    def __post_init__(self) -> None:
        allowed = tuple(str(b) for b in self.allow_backends)
        if not allowed:
            raise ValueError("allow_backends 不得为空（至少要有一个后端）")
        if len(set(allowed)) != len(allowed):
            raise ValueError(f"allow_backends 不允许重复: {allowed}")
        object.__setattr__(self, "allow_backends", allowed)
        object.__setattr__(self, "retry_backoff_ms", tuple(int(v) for v in self.retry_backoff_ms))
        if not self.retry_backoff_ms:
            raise ValueError("retry_backoff_ms 不得为空")
        if min(self.retry_backoff_ms) < 0:
            raise ValueError("retry_backoff_ms 不允许负数")
        if self.target_fps <= 0 or self.degraded_fps <= 0:
            raise ValueError("target_fps / degraded_fps 必须为正")
        if self.degraded_fps > self.target_fps:
            raise ValueError("degraded_fps 不应高于 target_fps")
        if self.min_fps <= 0:
            raise ValueError("min_fps 必须为正")
        if self.min_fps > self.degraded_fps:
            raise ValueError("min_fps 不应高于 degraded_fps")
        if self.pause_frame_age_ms <= 0 or self.max_frame_age_ms <= 0:
            raise ValueError("帧年龄阈值必须为正")
        if self.max_frame_age_ms > self.pause_frame_age_ms:
            raise ValueError("精确动作门限不应大于暂停门限（否则精确动作会比暂停更宽松）")
        if self.degraded_pause_frame_age_ms < self.pause_frame_age_ms:
            raise ValueError("降级后的暂停门限不应比正常更严格")
        if self.black_consecutive < 1:
            raise ValueError("black_consecutive 至少为 1")
        if self.black_grid < 2:
            raise ValueError("black_grid 至少为 2（否则稀疏采样没有意义）")
        if self.grab_deadline_ms <= 0:
            raise ValueError("grab_deadline_ms 必须为正")
        if self.buffer_pool_size < 1:
            raise ValueError("buffer_pool_size 至少为 1")
        if self.target_poll_ms <= 0:
            raise ValueError("target_poll_ms 必须为正")
        if self.expected_client_width < 0 or self.expected_client_height < 0:
            raise ValueError(
                f"标定尺寸不得为负: {self.expected_client_width}x{self.expected_client_height}"
            )
        if (self.expected_client_width == 0) != (self.expected_client_height == 0):
            raise ValueError(
                "expected_client_width / expected_client_height 必须同时给出或同时留空，"
                f"实际 {self.expected_client_width}x{self.expected_client_height}"
            )
        if self.expected_dpi_scale < 0:
            raise ValueError(f"expected_dpi_scale 不得为负: {self.expected_dpi_scale}")
        if self.dpi_tolerance < 0:
            raise ValueError(f"dpi_tolerance 不得为负: {self.dpi_tolerance}")

    @property
    def calibration_declared(self) -> bool:
        """是否声明了标定几何（决定启动期是否拒绝、运行期是否锁存）。"""
        return self.expected_client_width > 0 and self.expected_client_height > 0

    @property
    def frame_interval_ms(self) -> float:
        """按目标帧率换算的单帧预算（毫秒）。"""
        return 1000.0 / float(self.target_fps)


@dataclass(frozen=True, slots=True)
class SafetyConfig:
    """输入让权状态机（L0~L3）的参数。默认值一律偏保守。"""

    human_input_window_ms: float = 800.0
    """``GetLastInputInfo`` 距今小于此值即判定"真人动了键鼠"。"""

    self_inject_grace_ms: float = 400.0
    """本机 HID 注入后的自豁免窗；窗口外的任何输入一律按真人处理（宁可误暂停）。"""

    focus_poll_ms: float = 100.0
    """失焦 / 最小化轮询周期。"""

    stable_recover_ms: float = 500.0
    """触发源消失后需保持稳定的时长，才允许从 L1 自动回 L0。"""

    black_to_hard_ms: float = 3000.0
    """连续黑屏超过此时长，由 L1 升为 L2（必须人工确认）。"""

    allow_refocus_foreground: bool = False
    """是否允许程序拉回前台。**默认 False**：绝不强抢焦点；开启需用户显式确认。"""

    refocus_after_ms: float = 3000.0
    """连续失焦超过此时长才尝试一次拉回（仅在 allow_refocus_foreground=True 时生效）。"""

    refocus_cooldown_ms: float = 60000.0
    """两次拉回尝试的最小间隔。"""

    refocus_max_attempts: int = 3
    """单次失焦事件的拉回尝试上限。"""

    def __post_init__(self) -> None:
        if self.human_input_window_ms <= 0:
            raise ValueError("human_input_window_ms 必须为正")
        if self.self_inject_grace_ms < 0:
            raise ValueError("self_inject_grace_ms 不允许负数")
        if self.focus_poll_ms <= 0:
            raise ValueError("focus_poll_ms 必须为正")
        if self.stable_recover_ms < 0:
            raise ValueError("stable_recover_ms 不允许负数")
        if self.refocus_max_attempts < 0:
            raise ValueError("refocus_max_attempts 不允许负数")


__all__ = [
    "BACKEND_DXGI",
    "BACKEND_BITBLT",
    "BACKEND_PRINTWINDOW",
    "BACKEND_MSS",
    "BACKEND_FAKE",
    "DEFAULT_ALLOW_BACKENDS",
    "CaptureConfig",
    "SafetyConfig",
]
