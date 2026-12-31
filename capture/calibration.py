"""标定几何守卫：画面尺寸 / DPI 与标定不符时，**严禁硬跑**。

为什么单独一层：感知层的 ROI、锚点、世界坐标换算全部建立在"标定那一套尺寸与 DPI"上。
一旦实际画面尺寸或 DPI 变了，ROI 就会指到别的地方，按键也会落到错误的像素上——
这类错误在运行期表现为"看起来在动、其实全错"，比崩溃难查得多。因此这里只有两条硬规则：

1. **启动期**：第一帧与标定不符 → 直接抛 `CalibrationMismatch` 拒绝启动，并给出"请重新标定"
   的可执行提示。绝不"先跑起来再说"。
2. **运行期**：帧几何与标定不符 → 立刻抬 `Trigger.RESOLUTION_CHANGED`（`L1` → 首个动作必为
   `RELEASE_ALL`），并**锁存**该触发源：只要画面还没回到标定几何（或用户没有显式
   `recalibrate()`），就绝不允许自动恢复到 `L0`。

与 DPI 的关系：进程入口必须先声明 `PER_MONITOR_AWARE_V2`（`docs/CAPTURE_AND_HARDWARE.md` §2.5），
采集层只读取结果。因此 DPI 守卫比较的是"后端报告的实际 DPI 缩放"，而不是自己去调 API——
否则会出现"守卫自己一套 DPI、坐标换算另一套 DPI"的经典错位。

标定来源：`perception.calib` 的 `capture.client_size` 与 `dpi_scale`。但本模块**不得** import
感知层（分层铁律：采集只依赖 `core`），所以期望几何由装配层读进 `CaptureConfig` 再注入。
"""

from __future__ import annotations

from dataclasses import dataclass

DEFAULT_DPI_TOLERANCE = 0.01
"""DPI 缩放比较容差：后端在不同路径下可能上报 1.0 / 1.0000001，容差避免假告警。"""


@dataclass(frozen=True, slots=True)
class ExpectedGeometry:
    """标定几何（宽、高、DPI 缩放）。`width/height <= 0` 表示"未声明标定"。"""

    width: int = 0
    height: int = 0
    dpi_scale: float = 0.0
    dpi_tolerance: float = DEFAULT_DPI_TOLERANCE

    def __post_init__(self) -> None:
        if self.width < 0 or self.height < 0:
            raise ValueError(f"标定尺寸不得为负: {self.width}x{self.height}")
        if (self.width == 0) != (self.height == 0):
            raise ValueError(
                f"标定尺寸必须同时给宽高或同时留空，实际 {self.width}x{self.height}"
            )
        if self.dpi_scale < 0:
            raise ValueError(f"标定 DPI 缩放不得为负: {self.dpi_scale}")
        if self.dpi_tolerance < 0:
            raise ValueError(f"DPI 容差不得为负: {self.dpi_tolerance}")

    @property
    def declared(self) -> bool:
        """是否声明了标定几何（未声明则整条守卫不生效）。"""
        return self.width > 0 and self.height > 0

    @property
    def checks_dpi(self) -> bool:
        """是否校验 DPI（`dpi_scale == 0` 表示只校验尺寸）。"""
        return self.declared and self.dpi_scale > 0

    def describe(self) -> str:
        """人类可读的标定描述（日志/UI 提示共用）。"""
        if not self.declared:
            return "未声明标定"
        dpi = f"@{self.dpi_scale:g}x" if self.checks_dpi else "@任意DPI"
        return f"{self.width}x{self.height}{dpi}"

    def mismatch(
        self, width: int, height: int, dpi_scale: float
    ) -> "CalibrationMismatch | None":
        """与实际帧几何比对；不符返回 `CalibrationMismatch`，相符返回 None。"""
        if not self.declared:
            return None
        if int(width) != self.width or int(height) != self.height:
            return CalibrationMismatch(
                expected=self,
                actual=(int(width), int(height), float(dpi_scale)),
                field="size",
            )
        if self.checks_dpi:
            delta = abs(float(dpi_scale) - self.dpi_scale)
            if delta > self.dpi_tolerance:
                return CalibrationMismatch(
                    expected=self,
                    actual=(int(width), int(height), float(dpi_scale)),
                    field="dpi",
                )
        return None


class CalibrationMismatch(RuntimeError):
    """标定几何与实际画面不一致（启动拒绝 / 运行期 `L1` 锁存的统一载体）。

    继承 `RuntimeError` 而不是 `ValueError`：它不是"参数写错了"，而是"现场与标定不符"，
    属于运行环境问题，需要人来重新标定，重试没有意义。
    """

    def __init__(
        self,
        *,
        expected: ExpectedGeometry,
        actual: tuple[int, int, float],
        field: str,
    ) -> None:
        self.expected = expected
        self.actual = actual
        self.field = field
        super().__init__(self._message())

    @property
    def actual_size(self) -> tuple[int, int]:
        """实际（宽, 高）。"""
        return self.actual[0], self.actual[1]

    @property
    def actual_dpi_scale(self) -> float:
        """实际 DPI 缩放。"""
        return self.actual[2]

    def _message(self) -> str:
        actual = f"{self.actual[0]}x{self.actual[1]}@{self.actual[2]:g}x"
        what = "尺寸" if self.field == "size" else "DPI 缩放"
        return (
            f"标定{what}与当前画面不一致：标定 {self.expected.describe()}，实际 {actual}。"
            "请重新标定（或把游戏窗口恢复到标定时的分辨率与 DPI）后再启动；"
            "在标定更新之前不允许继续运行。"
        )

    def __str__(self) -> str:  # pragma: no cover - 与 _message 等价，供日志直接打印
        return self._message()


__all__ = ["DEFAULT_DPI_TOLERANCE", "ExpectedGeometry", "CalibrationMismatch"]
