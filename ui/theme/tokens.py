"""视觉 token 唯一收口（颜色/尺寸），禁止在绘制代码里散落硬编码。

取值来源：``docs/UI_AND_OVERLAY_SPEC.md`` §8.3（B 档图层颜色）与 §13（语义色 token）。
规矩：绘制层只允许引用这里的名字；换皮只改本文件。
"""

from __future__ import annotations

from dataclasses import dataclass

# --------------------------------------------------------------------------------------
# 语义色（spec §13）：Dashboard 状态与告警共用，Overlay 只取其中的文本/灰阶
# --------------------------------------------------------------------------------------

STATE_RUNNING = "#39c46b"  # 运行中
STATE_PAUSED = "#e8a33d"  # 暂停
STATE_ESTOP = "#e8443c"  # 急停
STATE_IDLE = "#8a8f98"  # 空闲
ACCENT_INFO = "#2f7ee0"  # 让权/信息
ACCENT_LIE = "#f2811d"  # 测谎
WARN = "#e8a33d"  # 黄标
ERROR = "#e8443c"  # 红标
TEXT_PRIMARY = "#e8eaed"
TEXT_SECONDARY = "#a4a9b3"
SURFACE_0 = "#14161a"
SURFACE_1 = "#1c1f25"
SURFACE_2 = "#24282f"

# --------------------------------------------------------------------------------------
# B 档图层色（spec §8.3）
# --------------------------------------------------------------------------------------

VR_VIEW = "#ffffff"  # 可视框：白虚线
VR_INTERACT = "#f2811d"  # 可交互框：橙实线
VR_HATCH = "#f2811d"  # 两者不重合的差异区（斜线）
MOB_KNOWN = "#e8443c"  # 坐标可信的怪物框
MOB_UNKNOWN = STATE_IDLE  # 坐标不可信（x/y 为 None）：灰
GRID = "#8a8f98"

# 网格步长（px）：与 geometry 桶无关，仅调试参考线。
GRID_STEP_PX = 64.0


@dataclass(frozen=True, slots=True)
class OverlayTheme:
    """B 档 Overlay 的只读样式表。

    所有尺寸都是**客户区物理像素**（spec §2.4：Overlay 全程用物理像素，最后再按 client_rect 归一化）。
    """

    grid: str = GRID
    grid_alpha: float = 0.10
    vr_view: str = VR_VIEW
    vr_interact: str = VR_INTERACT
    vr_hatch: str = VR_HATCH
    mob_known: str = MOB_KNOWN
    mob_unknown: str = MOB_UNKNOWN
    text_primary: str = TEXT_PRIMARY
    text_secondary: str = TEXT_SECONDARY
    hud_backdrop: str = SURFACE_0
    hud_alpha: float = 0.66
    # 怪物框半边长：M1 的 Mock 还没有感知 bbox，先用固定尺寸示意，待 bbox 落地后替换。
    mob_box_half_px: float = 12.0
    badge_size_px: float = 18.0
    badge_gap_px: float = 4.0
    crosshair_px: float = 6.0
    hud_pad_px: float = 8.0
    font_size_pt: int = 9


OVERLAY_TIER_B = OverlayTheme()


__all__ = [
    "STATE_RUNNING",
    "STATE_PAUSED",
    "STATE_ESTOP",
    "STATE_IDLE",
    "ACCENT_INFO",
    "ACCENT_LIE",
    "WARN",
    "ERROR",
    "TEXT_PRIMARY",
    "TEXT_SECONDARY",
    "SURFACE_0",
    "SURFACE_1",
    "SURFACE_2",
    "VR_VIEW",
    "VR_INTERACT",
    "VR_HATCH",
    "MOB_KNOWN",
    "MOB_UNKNOWN",
    "GRID",
    "GRID_STEP_PX",
    "OverlayTheme",
    "OVERLAY_TIER_B",
]
