"""Overlay 绘制层（B 档调试画布）——与渲染后端无关的绘制指令生成器。

为什么先出“绘制指令”而不是直接写 QPainter：

1. 本轮环境没有 PySide6，直接写 Qt 代码等于交一份没人能跑的实现；
2. 指令是纯数据（``DrawOp``），既能被 Qt 后端一次性翻译成 ``QPainter`` 调用，
   也能被离线 Mock 打印/断言，回放查看器（spec §11.2）将来可复用同一份绘制逻辑；
3. 绘制层只读摘要，拿不到任何引擎句柄（spec §16.1 第 4 条：Overlay 不写共享内存、不发命令）。

坐标口径：与 spec §8.3 一致——所有坐标以**客户区左上角**为原点（物理像素）；
世界坐标经 ``ViewTransform``（相机偏移 + 缩放）映射到客户区，最后再交给窗口平移。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum

from ui.protocol.snapshot_codec import MobMark, Rect, WorldSnapshotSummary
from ui.theme.tokens import GRID_STEP_PX, OVERLAY_TIER_B, OverlayTheme


class Tier(str, Enum):
    """Overlay 两档（spec §8.2）：A 精简 HUD / B 调试画布。"""

    HUD = "hud"
    DEBUG = "debug"


@dataclass(frozen=True, slots=True)
class Canvas:
    """绘制区尺寸（客户区物理像素）。"""

    width: float
    height: float

    def __post_init__(self) -> None:
        for name in ("width", "height"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ValueError(f"Canvas.{name} 必须是数字")
            if not math.isfinite(float(value)) or float(value) <= 0.0:
                raise ValueError(f"Canvas.{name} 必须为正的有限数，实际 {value!r}")
            object.__setattr__(self, name, float(value))


@dataclass(frozen=True, slots=True)
class ViewTransform:
    """世界坐标 → 客户区像素的线性映射：``client = (world - cam) * scale``。"""

    cam_x: float
    cam_y: float
    scale: float = 1.0

    def __post_init__(self) -> None:
        for name in ("cam_x", "cam_y", "scale"):
            value = getattr(self, name)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ValueError(f"ViewTransform.{name} 必须是数字")
            if not math.isfinite(float(value)):
                raise ValueError(f"ViewTransform.{name} 必须是有限数，实际 {value!r}")
            object.__setattr__(self, name, float(value))
        if self.scale <= 0.0:
            raise ValueError(f"ViewTransform.scale 必须为正，实际 {self.scale}")

    def to_client(self, world_x: float, world_y: float) -> tuple[float, float]:
        """世界坐标 → 客户区像素。"""
        return (
            (world_x - self.cam_x) * self.scale,
            (world_y - self.cam_y) * self.scale,
        )


DRAW_RECT = "rect"
DRAW_DASHED_RECT = "dashed_rect"
DRAW_HATCH = "hatch"
DRAW_LINE = "line"
DRAW_CROSS = "cross"
DRAW_TEXT = "text"
DRAW_BADGE = "badge"

_DRAW_KINDS = frozenset(
    {DRAW_RECT, DRAW_DASHED_RECT, DRAW_HATCH, DRAW_LINE, DRAW_CROSS, DRAW_TEXT, DRAW_BADGE}
)
_TEXT_KINDS = frozenset({DRAW_TEXT, DRAW_BADGE})


@dataclass(frozen=True, slots=True)
class DrawOp:
    """一条绘制指令（纯数据，可打印、可断言、可跨线程传）。"""

    kind: str
    points: tuple[tuple[float, float], ...]
    color: str
    width: float = 1.0
    alpha: float = 1.0
    text: str = ""

    def __post_init__(self) -> None:
        if self.kind not in _DRAW_KINDS:
            raise ValueError(f"未知绘制指令 {self.kind!r}；可用：{sorted(_DRAW_KINDS)}")
        points = tuple((float(x), float(y)) for x, y in self.points)
        if not points:
            raise ValueError("绘制指令至少要有一个点")
        for x, y in points:
            if not (math.isfinite(x) and math.isfinite(y)):
                raise ValueError(f"绘制坐标必须是有限数，实际 {points!r}")
        object.__setattr__(self, "points", points)
        if not isinstance(self.color, str) or not self.color:
            raise ValueError("颜色必须是 token 字符串（禁止空值）")
        if not 0.0 <= float(self.alpha) <= 1.0:
            raise ValueError(f"alpha 必须在 [0, 1]，实际 {self.alpha}")
        object.__setattr__(self, "alpha", float(self.alpha))
        if not math.isfinite(float(self.width)) or float(self.width) <= 0.0:
            raise ValueError(f"线宽必须是正的有限数，实际 {self.width}")
        object.__setattr__(self, "width", float(self.width))
        if self.kind in _TEXT_KINDS and not self.text:
            raise ValueError("文本类绘制指令必须带 text")


class OverlayRenderer:
    """B 档调试画布的最小实现：坐标十字 + VR 框 + 怪物框 + 灰框问号。"""

    __slots__ = ("_theme", "_show_grid")

    def __init__(self, theme: OverlayTheme = OVERLAY_TIER_B, *, show_grid: bool = False) -> None:
        self._theme = theme
        self._show_grid = show_grid

    @property
    def theme(self) -> OverlayTheme:
        return self._theme

    def render(
        self,
        summary: WorldSnapshotSummary | None,
        canvas: Canvas,
        *,
        tier: Tier = Tier.DEBUG,
    ) -> tuple[DrawOp, ...]:
        """生成一帧绘制指令（顺序固定，保证叠画层次不随数据变化而抖）。"""
        if summary is None:
            return (
                DrawOp(
                    kind=DRAW_TEXT,
                    points=((0.0, 0.0),),
                    color=self._theme.text_secondary,
                    text="遥测未就绪：引擎还没发布画面数据",
                ),
            )

        transform = ViewTransform(summary.cam_x, summary.cam_y)
        ops: list[DrawOp] = []

        # ① 网格（仅 B 档、显式开启）
        if tier is Tier.DEBUG and self._show_grid:
            ops.extend(self._grid_ops(canvas))

        # ② VR 框（仅 B 档）
        notes_vr_available = False
        notes_vr_partial = False
        if tier is Tier.DEBUG:
            vr_ops, notes_vr_available, notes_vr_partial = self._vr_ops(summary, transform)
            ops.extend(vr_ops)

        # ③ 怪物框（仅 B 档；坐标不可信时灰框 + 问号）
        if tier is Tier.DEBUG:
            ops.extend(self._mob_ops(summary, transform, canvas))

        # ④ 角色坐标十字 + 文本 HUD
        ops.extend(self._self_ops(summary, transform))
        ops.extend(
            self._hud_ops(
                summary,
                vr_available=notes_vr_available,
                vr_partial=notes_vr_partial,
                with_layers=tier is Tier.DEBUG,
            )
        )
        return tuple(ops)

    # ---------------------------------------------------------------- 各图层

    def _grid_ops(self, canvas: Canvas) -> list[DrawOp]:
        ops: list[DrawOp] = []
        x = GRID_STEP_PX
        while x < canvas.width:
            ops.append(
                DrawOp(
                    DRAW_LINE,
                    ((x, 0.0), (x, canvas.height)),
                    self._theme.grid,
                    alpha=self._theme.grid_alpha,
                )
            )
            x += GRID_STEP_PX
        y = GRID_STEP_PX
        while y < canvas.height:
            ops.append(
                DrawOp(
                    DRAW_LINE,
                    ((0.0, y), (canvas.width, y)),
                    self._theme.grid,
                    alpha=self._theme.grid_alpha,
                )
            )
            y += GRID_STEP_PX
        return ops

    def _vr_ops(
        self, summary: WorldSnapshotSummary, transform: ViewTransform
    ) -> tuple[list[DrawOp], bool, bool]:
        """VR 图层：可视框（白虚线）/ 可交互框（橙实线）/ 差异区（斜线）。"""
        view = summary.view_rect
        interact = summary.interact_rect
        ops: list[DrawOp] = []
        if view is None and interact is None:
            # 契约里没有整块 VR 矩形时只画“夹紧点”（真实数据），绝不凭空造框
            if summary.vr_clamped_x is not None and summary.vr_clamped_y is not None:
                cx, cy = transform.to_client(summary.vr_clamped_x, summary.vr_clamped_y)
                ops.append(
                    DrawOp(
                        DRAW_CROSS,
                        ((cx, cy),),
                        self._theme.vr_view,
                        width=1.0,
                        alpha=0.8,
                    )
                )
                ops.append(
                    DrawOp(
                        DRAW_TEXT,
                        ((cx + self._theme.crosshair_px, cy),),
                        self._theme.text_secondary,
                        text="VR 夹紧点",
                    )
                )
            return ops, False, False

        if view is not None:
            ops.append(self._rect_op(view, DRAW_DASHED_RECT, self._theme.vr_view))
        if interact is not None:
            ops.append(self._rect_op(interact, DRAW_RECT, self._theme.vr_interact))
        partial = view is None or interact is None
        if view is not None and interact is not None and view != interact:
            union = view.union(interact)
            ops.append(
                DrawOp(
                    DRAW_HATCH,
                    _rect_points(union),
                    self._theme.vr_hatch,
                    alpha=0.18,
                    text="VR 不重合区",
                )
            )
        return ops, True, partial

    def _mob_ops(
        self,
        summary: WorldSnapshotSummary,
        transform: ViewTransform,
        canvas: Canvas,
    ) -> list[DrawOp]:
        """怪物框：坐标齐全画红框；只有一维用虚线；两维都缺则右侧灰徽标 + 问号。"""
        ops: list[DrawOp] = []
        half = self._theme.mob_box_half_px
        badge_index = 0
        for mob in sorted(summary.mobs, key=lambda m: m.mob_id):
            if mob.has_position and mob.x is not None and mob.y is not None:
                cx, cy = transform.to_client(mob.x, mob.y)
                x1, y1 = cx - half, cy - half
                x2, y2 = cx + half, cy + half
                ops.append(
                    DrawOp(
                        DRAW_RECT,
                        ((x1, y1), (x2, y2)),
                        self._theme.mob_known,
                        width=1.5,
                    )
                )
                ops.append(
                    DrawOp(
                        DRAW_TEXT,
                        ((x1, y1 - 2.0),),
                        self._theme.text_primary,
                        text=f"{mob.cls}#{mob.mob_id}",
                    )
                )
                continue
            if mob.y is not None:
                # 只有纵坐标可信：画一条贯穿画面的虚线 + 问号，明确“横向未知”
                _, cy = transform.to_client(0.0, mob.y)
                ops.append(
                    DrawOp(
                        DRAW_LINE,
                        ((0.0, cy), (canvas.width, cy)),
                        self._theme.mob_unknown,
                        alpha=0.7,
                    )
                )
                ops.append(
                    DrawOp(
                        DRAW_BADGE,
                        ((0.0, cy),),
                        self._theme.mob_unknown,
                        text=f"? {mob.cls}#{mob.mob_id} 横向未知",
                    )
                )
                continue
            # 两个维度都不可信：右侧灰框问号（不猜位置，也不丢怪物）
            ops.extend(self._unknown_badge(mob, canvas, badge_index))
            badge_index += 1
        return ops

    def _unknown_badge(self, mob: MobMark, canvas: Canvas, index: int) -> list[DrawOp]:
        size = self._theme.badge_size_px
        gap = self._theme.badge_gap_px
        x = canvas.width - size - self._theme.hud_pad_px
        y = self._theme.hud_pad_px + index * (size + gap)
        return [
            DrawOp(
                DRAW_BADGE,
                ((x, y), (x + size, y + size)),
                self._theme.mob_unknown,
                text="?",
            ),
            DrawOp(
                DRAW_TEXT,
                ((x - 4.0, y + size),),
                self._theme.mob_unknown,
                text=f"{mob.cls}#{mob.mob_id} 坐标不可信",
            ),
        ]

    def _self_ops(
        self, summary: WorldSnapshotSummary, transform: ViewTransform
    ) -> list[DrawOp]:
        cx, cy = transform.to_client(summary.world_x, summary.world_y)
        arm = self._theme.crosshair_px
        return [
            DrawOp(
                DRAW_CROSS,
                ((cx, cy),),
                self._theme.text_primary,
                width=1.5,
            ),
            DrawOp(
                DRAW_LINE,
                ((cx - arm, cy - arm), (cx + arm, cy + arm)),
                self._theme.text_primary,
                alpha=0.6,
            ),
            DrawOp(
                DRAW_LINE,
                ((cx - arm, cy + arm), (cx + arm, cy - arm)),
                self._theme.text_primary,
                alpha=0.6,
            ),
        ]

    def _hud_ops(
        self,
        summary: WorldSnapshotSummary,
        *,
        vr_available: bool,
        vr_partial: bool,
        with_layers: bool,
    ) -> list[DrawOp]:
        lines: list[str] = [
            f"坐标 x={summary.world_x:.0f} y={summary.world_y:.0f} "
            f"v=({summary.vx:.0f},{summary.vy:.0f})",
            f"平台 {summary.platform_id} · 定位 {summary.loc_source} · 置信 {summary.confidence:.2f}",
        ]
        if with_layers:
            if not vr_available:
                lines.append("VR 框：引擎未提供（该层已跳过）")
            elif vr_partial:
                lines.append("VR 框：只提供了一侧，差异区无法计算")
            lines.append(
                f"怪物 {len(summary.mobs)} 只 · 坐标不可信 {summary.unknown_mob_count} 只（灰框问号）"
            )
        if not summary.window_focused:
            lines.append("让权中：游戏窗口不在前台")
        if summary.user_yielded:
            lines.append("用户让权中：已交还输入控制")
        if not summary.bounds_valid:
            lines.append("边界未校验：坐标仅供参考")

        ops: list[DrawOp] = []
        pad = self._theme.hud_pad_px
        line_height = self._theme.font_size_pt * 2.0
        y = pad
        for line in lines:
            ops.append(
                DrawOp(
                    kind=DRAW_TEXT,
                    points=((pad, y),),
                    color=self._theme.text_primary,
                    alpha=self._theme.hud_alpha,
                    text=line,
                )
            )
            y += line_height
        return ops

    # ---------------------------------------------------------------- 工具

    def _rect_op(self, rect: Rect, kind: str, color: str) -> DrawOp:
        return DrawOp(
            kind=kind,
            points=_rect_points(rect),
            color=color,
            width=1.5 if kind == DRAW_RECT else 1.0,
        )


def _rect_points(rect: Rect) -> tuple[tuple[float, float], tuple[float, float]]:
    """矩形 → 两个对角点。

    VR 框来自感知，本来就是**客户区像素**（``perception.snapshot`` 的坐标口径），
    因此这里不再做相机映射；把它当世界坐标再减一次相机就会整体偏掉。
    """
    return (rect.x1, rect.y1), (rect.x2, rect.y2)


__all__ = [
    "Tier",
    "Canvas",
    "ViewTransform",
    "DrawOp",
    "OverlayRenderer",
    "DRAW_RECT",
    "DRAW_DASHED_RECT",
    "DRAW_HATCH",
    "DRAW_LINE",
    "DRAW_CROSS",
    "DRAW_TEXT",
    "DRAW_BADGE",
]
