"""静态地图中间格式（阶段 A 的输入契约）。

为什么它住在 `roadbook/` 而不是 `tools/`：
中间格式的**消费方是 roadbook**，生产方是 `tools/map_pipeline.py`。格式定义必须跟着
消费方走，否则 roadbook 就得反过来依赖 tools（依赖方向倒置，架构评审会直接打回）。
所以：`roadbook.static_map` 定义 schema + 读写，`tools.map_pipeline` 负责各种来源的解包。

坐标约定（与 `docs/ARCHITECTURE_V2.md` 一致）：
- 世界坐标，单位像素；**x 向右为正，y 向下为正**（与屏幕一致）；
- `bounds = (x_min, x_max, y_min, y_max)`，y_min 是“最上方”（数值最小）；
- 平台用一条水平线段表示：`(x1, x2, y)`，`x1 <= x2`，角色站在 `y` 上。

本模块是纯数据 + 显式读写，不猜任何真实客户端路径；未知来源一律由 tools 侧适配。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

# 中间格式 schema 版本：字段变化必须 +1，旧 JSON 会被明确拒绝而不是“尽力猜”。
STATIC_MAP_SCHEMA_VERSION = 1

# 平台归属判定容差（px）：角色 y 与平台 y 的允许偏差。未标定，取保守小值。
DEFAULT_PLATFORM_Y_TOLERANCE_PX = 8.0


class StaticMapError(ValueError):
    """静态地图数据非法（解析失败、字段缺失、几何自相矛盾）。"""


@dataclass(frozen=True, slots=True)
class Platform:
    """一条可站立的水平平台线段。"""

    platform_id: int
    x1: float
    x2: float
    y: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "x1", float(self.x1))
        object.__setattr__(self, "x2", float(self.x2))
        object.__setattr__(self, "y", float(self.y))
        if self.platform_id < 0:
            raise StaticMapError(f"platform_id 必须非负: {self.platform_id}")
        if self.x1 > self.x2:
            raise StaticMapError(f"平台 {self.platform_id} 的 x1({self.x1}) 必须 <= x2({self.x2})")

    @property
    def width(self) -> float:
        """平台宽度（px）。"""
        return self.x2 - self.x1

    def contains_x(self, x: float) -> bool:
        """给定 x 是否落在平台水平范围内（含端点）。"""
        return self.x1 <= x <= self.x2

    def overlaps_x(self, other: "Platform") -> bool:
        """两条平台在水平方向是否有交集。"""
        return not (self.x2 < other.x1 or other.x2 < self.x1)


@dataclass(frozen=True, slots=True)
class Ladder:
    """一段可攀爬的梯子/绳索（垂直）。"""

    ladder_id: int
    x: float
    y_top: float
    y_bottom: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "x", float(self.x))
        object.__setattr__(self, "y_top", float(self.y_top))
        object.__setattr__(self, "y_bottom", float(self.y_bottom))
        if self.ladder_id < 0:
            raise StaticMapError(f"ladder_id 必须非负: {self.ladder_id}")
        if self.y_top > self.y_bottom:
            raise StaticMapError(
                f"梯子 {self.ladder_id} 的 y_top({self.y_top}) 必须 <= y_bottom({self.y_bottom})"
            )


@dataclass(frozen=True, slots=True)
class Portal:
    """传送门 / 地图出入口。`target_map_id` 为 None 表示本图内传送点。"""

    portal_id: int
    name: str
    x: float
    y: float
    target_map_id: str | None = None
    target_portal_name: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "x", float(self.x))
        object.__setattr__(self, "y", float(self.y))
        if self.portal_id < 0:
            raise StaticMapError(f"portal_id 必须非负: {self.portal_id}")
        if not self.name:
            raise StaticMapError("portal.name 不得为空")

    @property
    def is_cross_map(self) -> bool:
        """是否跨图传送（跨图传送在 teleport 距离未标定前不可用）。"""
        return self.target_map_id is not None


@dataclass(frozen=True, slots=True)
class StaticMap:
    """一张图的静态几何数据：平台 + 梯子 + 传送门 + 边界。"""

    map_id: str
    bounds: tuple[float, float, float, float]
    platforms: tuple[Platform, ...]
    ladders: tuple[Ladder, ...] = ()
    portals: tuple[Portal, ...] = ()
    spawn_x: float = 0.0
    spawn_y: float = 0.0
    schema_version: int = STATIC_MAP_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "platforms", tuple(self.platforms))
        object.__setattr__(self, "ladders", tuple(self.ladders))
        object.__setattr__(self, "portals", tuple(self.portals))
        object.__setattr__(self, "bounds", tuple(float(v) for v in self.bounds))

        if not self.map_id:
            raise StaticMapError("map_id 不得为空")
        if len(self.bounds) != 4:
            raise StaticMapError(f"bounds 必须是 (x_min, x_max, y_min, y_max)，实际 {self.bounds!r}")
        x_min, x_max, y_min, y_max = self.bounds
        if x_min >= x_max or y_min >= y_max:
            raise StaticMapError(f"bounds 必须是递增区间，实际 {self.bounds!r}")
        if not self.platforms:
            raise StaticMapError(f"地图 {self.map_id} 没有任何平台")

        platform_ids = [p.platform_id for p in self.platforms]
        if len(set(platform_ids)) != len(platform_ids):
            raise StaticMapError(f"地图 {self.map_id} 的 platform_id 有重复: {sorted(platform_ids)}")
        ladder_ids = [ladder.ladder_id for ladder in self.ladders]
        if len(set(ladder_ids)) != len(ladder_ids):
            raise StaticMapError(f"地图 {self.map_id} 的 ladder_id 有重复: {sorted(ladder_ids)}")
        portal_ids = [portal.portal_id for portal in self.portals]
        if len(set(portal_ids)) != len(portal_ids):
            raise StaticMapError(f"地图 {self.map_id} 的 portal_id 有重复: {sorted(portal_ids)}")

        for platform in self.platforms:
            if not (x_min <= platform.x1 <= platform.x2 <= x_max):
                raise StaticMapError(
                    f"平台 {platform.platform_id} 的 x 范围 [{platform.x1},{platform.x2}] 越出地图边界 [{x_min},{x_max}]"
                )
            if not (y_min <= platform.y <= y_max):
                raise StaticMapError(f"平台 {platform.platform_id} 的 y({platform.y}) 越出地图边界")

    # ---- 只读查询 ----

    @property
    def platforms_sorted(self) -> tuple[Platform, ...]:
        """按 platform_id 排序的平台元组（保证产物顺序确定）。"""
        return tuple(sorted(self.platforms, key=lambda p: p.platform_id))

    def platform(self, platform_id: int) -> Platform | None:
        """按 id 取平台，不存在返回 None。"""
        for item in self.platforms:
            if item.platform_id == platform_id:
                return item
        return None

    def platform_at(
        self,
        x: float,
        y: float,
        *,
        y_tolerance: float = DEFAULT_PLATFORM_Y_TOLERANCE_PX,
    ) -> Platform | None:
        """判定角色站在哪个平台上：x 命中且 |y - 平台 y| <= 容差，取最近者。"""
        best: Platform | None = None
        best_dy = y_tolerance + 1e-9
        for item in self.platforms:
            if not item.contains_x(x):
                continue
            dy = abs(y - item.y)
            if dy <= best_dy:
                best, best_dy = item, dy
        return best


def _require(raw: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in raw:
        raise StaticMapError(f"{where} 缺少字段 {key!r}")
    return raw[key]


def static_map_from_dict(payload: Mapping[str, Any]) -> StaticMap:
    """从 dict 构造 StaticMap（严格校验，不做兜底猜测）。"""
    schema_version = payload.get("schema_version", STATIC_MAP_SCHEMA_VERSION)
    if schema_version != STATIC_MAP_SCHEMA_VERSION:
        raise StaticMapError(
            f"静态地图 schema_version 不匹配：期望 {STATIC_MAP_SCHEMA_VERSION}，实际 {schema_version!r}"
        )
    bounds = _require(payload, "bounds", "StaticMap")
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
        raise StaticMapError(f"bounds 必须是长度 4 的数组，实际 {bounds!r}")

    try:
        platforms = tuple(
            Platform(
                platform_id=int(_require(item, "platform_id", "platform")),
                x1=float(_require(item, "x1", "platform")),
                x2=float(_require(item, "x2", "platform")),
                y=float(_require(item, "y", "platform")),
            )
            for item in payload.get("platforms", [])
        )
        ladders = tuple(
            Ladder(
                ladder_id=int(_require(item, "ladder_id", "ladder")),
                x=float(_require(item, "x", "ladder")),
                y_top=float(_require(item, "y_top", "ladder")),
                y_bottom=float(_require(item, "y_bottom", "ladder")),
            )
            for item in payload.get("ladders", [])
        )
        portals = tuple(
            Portal(
                portal_id=int(_require(item, "portal_id", "portal")),
                name=str(_require(item, "name", "portal")),
                x=float(_require(item, "x", "portal")),
                y=float(_require(item, "y", "portal")),
                target_map_id=item.get("target_map_id"),
                target_portal_name=item.get("target_portal_name"),
            )
            for item in payload.get("portals", [])
        )
    except (TypeError, ValueError) as exc:
        raise StaticMapError(f"静态地图字段类型非法: {exc}") from exc

    return StaticMap(
        map_id=str(_require(payload, "map_id", "StaticMap")),
        bounds=(float(bounds[0]), float(bounds[1]), float(bounds[2]), float(bounds[3])),
        platforms=platforms,
        ladders=ladders,
        portals=portals,
        spawn_x=float(payload.get("spawn_x", 0.0)),
        spawn_y=float(payload.get("spawn_y", 0.0)),
        schema_version=STATIC_MAP_SCHEMA_VERSION,
    )


def static_map_to_dict(static_map: StaticMap) -> dict[str, Any]:
    """转成可 JSON 序列化的 dict（键顺序固定，便于 diff 与人工审阅）。"""
    return {
        "schema_version": STATIC_MAP_SCHEMA_VERSION,
        "map_id": static_map.map_id,
        "bounds": [static_map.bounds[0], static_map.bounds[1], static_map.bounds[2], static_map.bounds[3]],
        "spawn_x": static_map.spawn_x,
        "spawn_y": static_map.spawn_y,
        "platforms": [
            {"platform_id": p.platform_id, "x1": p.x1, "x2": p.x2, "y": p.y}
            for p in static_map.platforms_sorted
        ],
        "ladders": [
            {"ladder_id": item.ladder_id, "x": item.x, "y_top": item.y_top, "y_bottom": item.y_bottom}
            for item in sorted(static_map.ladders, key=lambda ladder: ladder.ladder_id)
        ],
        "portals": [
            {
                "portal_id": item.portal_id,
                "name": item.name,
                "x": item.x,
                "y": item.y,
                "target_map_id": item.target_map_id,
                "target_portal_name": item.target_portal_name,
            }
            for item in sorted(static_map.portals, key=lambda portal: portal.portal_id)
        ],
    }


def load_static_map(path: str | Path) -> StaticMap:
    """从 JSON 文件读取静态地图。"""
    target = Path(path)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise StaticMapError(f"静态地图文件不存在: {target}") from exc
    except json.JSONDecodeError as exc:
        raise StaticMapError(f"静态地图 JSON 解析失败 {target}: {exc}") from exc
    if not isinstance(payload, dict):
        raise StaticMapError(f"静态地图根节点必须是对象: {target}")
    return static_map_from_dict(payload)


def save_static_map(static_map: StaticMap, path: str | Path) -> None:
    """写出静态地图 JSON（UTF-8，缩进 2，末尾换行）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(static_map_to_dict(static_map), ensure_ascii=False, indent=2) + "\n"
    target.write_text(text, encoding="utf-8")


__all__ = [
    "STATIC_MAP_SCHEMA_VERSION",
    "DEFAULT_PLATFORM_Y_TOLERANCE_PX",
    "StaticMapError",
    "Platform",
    "Ladder",
    "Portal",
    "StaticMap",
    "static_map_from_dict",
    "static_map_to_dict",
    "load_static_map",
    "save_static_map",
]
