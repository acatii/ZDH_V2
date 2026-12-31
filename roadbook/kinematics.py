"""抛体 / 攀爬 / 行走的运动学解算（纯函数：零 IO、零时间、零随机）。

为什么单独一层：`baker` 要在烘焙期把物理底座换算成「起跳窗口 / 落地区间 / 预期滞空」，
而这些换算如果直接写在边生成循环里，就没法单独用单测锁住数值——一旦算错，错的是
几百条边的窗口，而不是一行可定位的公式。

坐标系（与 `roadbook.static_map` 一致）：x 向右为正，y **向下**为正。
所以“向上跳”对应 `dy > 0`（起跳平台 y 减去落点平台 y 为正）。

建模假设（必须写明，避免下一个人以为这里藏着实测数据）：
- 起跳水平初速取 `max_speed`（角色先跑满再起跳）；
- 飞行期水平速度**全程保持** `max_speed`：`air_control_accel` 尚未标定
  （`config/physics_profile.json` 里是 `uncalibrated`），保守取“全程满速”，
  真实中途松手会比该模型落得近，因此烘焙出的窗口属于**乐观上界**，
  由 `baker` 在 `EdgePrecondition.details` 里显式标注 `air=full_speed`；
- 只考虑首次落地（下落分支根），不做多次弹跳 / 撞墙解算。
"""

from __future__ import annotations

import math

# 浮点比较容差（px）：窗口收缩后会紧贴边界，判定必须留一丝余量。
EPS_PX = 1e-9

# 窗口两端各收缩这么多像素：物理是理想模型，把“刚好够”的边烘进去等于给自己埋雷。
TAKEOFF_MARGIN_PX = 4.0


def _require_positive(name: str, value: float) -> float:
    """物理量必须为正有限数，否则解算结果毫无意义（NaN 长进窗口更难查）。"""
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"物理量 {name} 必须是正有限数，实际 {value!r}")
    return number


def max_jump_height(jump_speed: float, gravity: float) -> float:
    """单次跳跃的理论最大上升高度（px）：``v^2 / (2g)``。"""
    v = _require_positive("jump_speed", jump_speed)
    g = _require_positive("gravity", gravity)
    return v * v / (2.0 * g)


def airtime_for_dy(dy: float, jump_speed: float, gravity: float) -> float | None:
    """从起跳点落到高度差 ``dy`` 处的滞空时长（秒）。

    ``dy = 起跳平台 y - 落点平台 y``：正=向上跳，负=向下跳，0=同高。
    解 ``0.5*g*t^2 - v*t + dy = 0`` 取**较大根**（下落分支；较小根是上升途中穿过该高度）。
    判别式为负说明跳不到该高度，返回 ``None``（调用方必须跳过该边，不许夹取）。
    """
    v = _require_positive("jump_speed", jump_speed)
    g = _require_positive("gravity", gravity)
    height = float(dy)
    if not math.isfinite(height):
        raise ValueError(f"非法高度差 dy={dy!r}")
    discriminant = v * v - 2.0 * g * height
    if discriminant < 0.0:
        return None
    return (v + math.sqrt(discriminant)) / g


def horizontal_reach(airtime_sec: float, max_speed: float) -> float:
    """滞空期可水平移动的距离（px，非负）。"""
    t = float(airtime_sec)
    if not math.isfinite(t) or t < 0:
        raise ValueError(f"非法滞空时长: {airtime_sec!r}")
    return _require_positive("max_speed", max_speed) * t


def climb_time(height_px: float, climb_speed: float) -> float:
    """爬完一段竖直高度需要的时长（秒）；高度取绝对值，0 高度返回 0。"""
    h = abs(float(height_px))
    if not math.isfinite(h):
        raise ValueError(f"非法攀爬高度: {height_px!r}")
    if h <= 0.0:
        return 0.0
    return h / _require_positive("climb_speed", climb_speed)


def walk_time(distance_px: float, max_speed: float) -> float:
    """按满速走完一段水平距离的时长（秒）；距离取绝对值。"""
    d = abs(float(distance_px))
    if not math.isfinite(d):
        raise ValueError(f"非法行走距离: {distance_px!r}")
    if d <= 0.0:
        return 0.0
    return d / _require_positive("max_speed", max_speed)


def shift_span(span: tuple[float, float], delta: float) -> tuple[float, float]:
    """把区间整体平移 ``delta``（生成“起跳点窗口 → 落点窗口”的标准动作）。"""
    lo, hi = float(span[0]), float(span[1])
    if lo > hi:
        raise ValueError(f"区间必须满足 下限 <= 上限，实际 {span!r}")
    return lo + float(delta), hi + float(delta)


def intersect_span(
    a: tuple[float, float],
    b: tuple[float, float],
) -> tuple[float, float] | None:
    """两个闭区间求交；无交集返回 ``None``（禁止返回空区间冒充“有交集”）。"""
    lo = max(float(a[0]), float(b[0]))
    hi = min(float(a[1]), float(b[1]))
    if lo > hi + EPS_PX:
        return None
    return lo, hi


def shrink_span(span: tuple[float, float], margin: float) -> tuple[float, float] | None:
    """两端各收缩 ``margin``；收缩后为空返回 ``None``（窗口太小说明该边不可靠）。"""
    lo, hi = float(span[0]) + float(margin), float(span[1]) - float(margin)
    if lo > hi + EPS_PX:
        return None
    return lo, hi


def span_width(span: tuple[float, float]) -> float:
    """区间宽度（非负）。"""
    return max(0.0, float(span[1]) - float(span[0]))


__all__ = [
    "EPS_PX",
    "TAKEOFF_MARGIN_PX",
    "max_jump_height",
    "airtime_for_dy",
    "horizontal_reach",
    "climb_time",
    "walk_time",
    "shift_span",
    "intersect_span",
    "shrink_span",
    "span_width",
]
