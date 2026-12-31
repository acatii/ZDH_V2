"""相位相关（纯 numpy 实现）：估计两幅等尺寸灰度图的平移 + 峰值显著度 PSR。

为什么不用 ``cv2.phaseCorrelate``：它只返回"峰值幅度"，无法直接给出 PSR（主峰/次峰），
而 PSR 是"这次配准到底可不可信"的唯一廉价判据；自实现还能保证跨平台逐位可复现。

符号约定（全模块统一，写死在测试里）：
    返回值 ``(dx, dy)`` 满足 ``a(x, y) ≈ b(x - dx, y - dy)``，
    即 **a 中的内容相对 b 向右/下移动了 dx/dy**。
    由此推出：相机位移 = -(dx, dy) —— 内容右移说明相机左移。
"""

from __future__ import annotations

import numpy as np

_EPS = 1e-12


def hanning_window(height: int, width: int) -> np.ndarray:
    """二维 Hanning 窗（float32）；抑制 FFT 的边界泄漏。"""
    wy = np.hanning(height).astype(np.float32)
    wx = np.hanning(width).astype(np.float32)
    return np.outer(wy, wx).astype(np.float32)


def _parabolic(y_minus: float, y0: float, y_plus: float) -> float:
    """三点抛物线插值出亚像素偏移；分母退化时返回 0（不做瞎猜）。"""
    denom = y_minus - 2.0 * y0 + y_plus
    if abs(denom) < _EPS:
        return 0.0
    return 0.5 * (y_minus - y_plus) / denom


def _shift_mask(shape: tuple[int, int], limit_x: int, limit_y: int) -> np.ndarray:
    """构造"允许的位移范围"掩膜（环状索引 → 有符号位移后取绝对值比较）。"""
    height, width = shape
    ys = np.arange(height)
    xs = np.arange(width)
    signed_y = np.where(ys <= height // 2, ys, ys - height)
    signed_x = np.where(xs <= width // 2, xs, xs - width)
    return (np.abs(signed_y)[:, None] <= limit_y) & (np.abs(signed_x)[None, :] <= limit_x)


def phase_shift_psr(
    a: np.ndarray,
    b: np.ndarray,
    *,
    window: np.ndarray | None = None,
    exclude: int = 3,
    max_shift: tuple[int, int] | None = None,
) -> tuple[float, float, float]:
    """返回 ``(dx, dy, psr)``；``psr`` 为主峰与"邻域外次峰"的比值。

    ``exclude``：计算次峰时挖掉主峰周围 ``(2*exclude+1)²`` 的邻域，避免把主瓣当次峰。
    ``max_shift``：只在 ``±max_shift`` 范围内找峰（跟踪场景用它把搜索域锁在原地附近，
    否则相位相关会在整幅图上找全局峰，报出一个"看起来很像"的错误位移）。
    主峰能量为 0（全黑图）时 ``psr`` 返回 ``inf``，调用方应另判"帧是否有效"。
    """
    first = np.asarray(a, dtype=np.float32)
    second = np.asarray(b, dtype=np.float32)
    if first.ndim != 2 or first.shape != second.shape:
        raise ValueError(f"phase_shift_psr 需要两幅同尺寸二维图，实际 {first.shape} vs {second.shape}")
    height, width = first.shape
    if height < 8 or width < 8:
        raise ValueError(f"图像过小（{width}x{height}），相位相关无意义")
    win = hanning_window(height, width) if window is None else window
    spec_a = np.fft.rfft2(first * win)
    spec_b = np.fft.rfft2(second * win)
    cross = spec_a * np.conj(spec_b)
    magnitude = np.abs(cross)
    # 归一化交叉功率谱：只保留相位信息（对亮度/对比度变化不敏感）
    cross = cross / np.maximum(magnitude, _EPS)
    surface = np.abs(np.fft.irfft2(cross, s=(height, width)))

    candidates = surface
    if max_shift is not None:
        limit_x = int(min(max_shift[0], width // 2))
        limit_y = int(min(max_shift[1], height // 2))
        candidates = np.where(_shift_mask((height, width), limit_x, limit_y), surface, 0.0)

    peak_index = int(np.argmax(candidates))
    peak_y, peak_x = divmod(peak_index, width)
    peak = float(surface[peak_y, peak_x])

    masked = candidates.copy()
    rows = (np.arange(peak_y - exclude, peak_y + exclude + 1) % height)
    cols = (np.arange(peak_x - exclude, peak_x + exclude + 1) % width)
    masked[np.ix_(rows, cols)] = 0.0
    second_peak = float(masked.max()) if masked.size else 0.0
    psr = peak / second_peak if second_peak > _EPS else float("inf")

    # 环状索引 → 有符号位移
    shift_x = float(peak_x if peak_x <= width // 2 else peak_x - width)
    shift_y = float(peak_y if peak_y <= height // 2 else peak_y - height)
    left = float(surface[peak_y, (peak_x - 1) % width])
    right = float(surface[peak_y, (peak_x + 1) % width])
    up = float(surface[(peak_y - 1) % height, peak_x])
    down = float(surface[(peak_y + 1) % height, peak_x])
    shift_x += _parabolic(left, peak, right)
    shift_y += _parabolic(up, peak, down)
    return shift_x, shift_y, psr
