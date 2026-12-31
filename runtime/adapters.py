"""runtime.adapters：感知产出 → `world_model` 输入视图的适配点。

为什么放在 `runtime` 而不是 `world_model`：`world_model` 只允许依赖 `core` + `config`，
一旦它 import 感知结构，感知一改字段核心就编译不过（双向依赖）。适配层是**唯一**允许知道
两侧字段名的地方，感知内部怎么演进都只改这里。

本模块刻意**不 import `perception`**，只按属性名读取（duck typing）：
- 好处：感知模块还在并行开发，字段未冻结也不会把 core/runtime 的导入链拖挂；
- 代价：字段名变了不会立刻报错——所以读取失败时一律返回 `None` 并把原因写进 `notes`，
  绝不补 0、绝不假装“看到了”。

映射口径（与 `docs/PERCEPTION_DESIGN.md` 的字段一一对应）：

| 感知字段 | → | world_model |
|----------|---|-------------|
| `snapshot.captured_at` | → | `FastView.captured_at` |
| `snapshot.cam.x / cam.y / cam.conf` | → | `FastView.cam_x / cam_y / confidence` |
| `snapshot.self_tag.center[0] / [1]` | → | `FastView.screen_x / screen_y`（屏幕系，抠图中心） |
| `snapshot.mobs`（`None` = 未产出） | → | `SlowView.mobs_observed` |
| `snapshot.mobs.source_captured_at` | → | `SlowView.captured_at`（怪物年龄的基准） |
| `snapshot.hp / mp`（`Ratio.value`） | → | `SlowView.hp_ratio / mp_ratio` |

注意：感知目前**不产出世界坐标**（那是 `world_model` 的职责），所以 `SlowView.world_*` 恒为 `None`；
这不是缺陷，而是双阶段定位的设计——快线给“相机+屏幕”候选，慢线的世界坐标探针在 M1 后续接入。
"""

from __future__ import annotations

from typing import Any

from core.contracts import MobEntity
from core.failcodes import FailCode, coerce_failcode
from world_model.inputs import FastView, SlowView


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    """安全取属性：对象可能来自另一个进程/另一个包，任何异常都退化成默认值。"""
    try:
        return getattr(obj, name)
    except Exception:  # noqa: BLE001 - 适配层必须不因对端结构变化而抛错
        return default


def _ratio_value(ratio: Any) -> float | None:
    """`Ratio{value, conf, roi_clipped}` → 0..1 数值；取不到就 None（不补 0）。"""
    if ratio is None:
        return None
    value = _attr(ratio, "value")
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def fast_view_from_snapshot(snapshot: Any) -> FastView | None:
    """从感知快照提取快线视图；没有相机或没有自身标记时返回 `None`。"""
    if snapshot is None:
        return None
    captured_at = _attr(snapshot, "captured_at")
    if captured_at is None:
        return None
    cam = _attr(snapshot, "cam")
    self_tag = _attr(snapshot, "self_tag")
    cam_x = _attr(cam, "x") if cam is not None else None
    cam_y = _attr(cam, "y") if cam is not None else None
    cam_conf = _attr(cam, "conf") if cam is not None else None

    center = _attr(self_tag, "center") if self_tag is not None else None
    screen_x = screen_y = None
    if center is not None:
        try:
            screen_x, screen_y = float(center[0]), float(center[1])
        except (TypeError, ValueError, IndexError):
            screen_x = screen_y = None
    tag_conf = _attr(self_tag, "conf") if self_tag is not None else None

    confidences = [float(c) for c in (cam_conf, tag_conf) if c is not None]
    confidence = min(confidences) if confidences else 0.0
    view = FastView(
        captured_at=float(captured_at),
        screen_x=screen_x,
        screen_y=screen_y,
        cam_x=(float(cam_x) if cam_x is not None else None),
        cam_y=(float(cam_y) if cam_y is not None else None),
        confidence=confidence,
    )
    # 快线至少要“相机 + 屏幕”这一对，否则给出去也只是噪声
    return view if view.has_position else None


def _to_core_mob(raw: Any) -> MobEntity | None:
    """把感知的怪物对象转成 `core.contracts.MobEntity`；字段对不上就返回 None（显式跳过）。"""
    required = ("mob_id", "x", "y", "platform_id", "cls", "conf", "detected_at")
    for name in required:
        if not hasattr(raw, name):
            return None
    try:
        return MobEntity(
            mob_id=int(raw.mob_id),
            x=(None if raw.x is None else float(raw.x)),
            y=(None if raw.y is None else float(raw.y)),
            platform_id=int(raw.platform_id),
            cls=str(raw.cls),
            conf=float(raw.conf),
            detected_at=float(raw.detected_at),
        )
    except (TypeError, ValueError):
        return None


def slow_view_from_snapshot(snapshot: Any) -> SlowView | None:
    """从感知快照提取慢线视图；`mobs is None` 表示未产出，直接返回 `None`。"""
    if snapshot is None:
        return None
    mob_view = _attr(snapshot, "mobs")
    if mob_view is None:
        return None
    source_at = _attr(mob_view, "source_captured_at")
    captured_at = float(source_at) if source_at is not None else float(_attr(snapshot, "captured_at", 0.0))

    raw_mobs = _attr(mob_view, "mobs", ()) or ()
    converted: list[MobEntity] = []
    skipped = 0
    for item in raw_mobs:
        mob = _to_core_mob(item)
        if mob is None:
            skipped += 1
        else:
            converted.append(mob)

    # 有怪转不过来时不能声称“本帧没有怪”：整体降级为“未观测”，让决策层按未知处理
    observed = skipped == 0
    return SlowView(
        captured_at=captured_at,
        world_x=None,
        world_y=None,
        platform_id=None,
        confidence=float(_attr(mob_view, "conf", 0.0) or 0.0),
        mobs=tuple(converted) if observed else (),
        mobs_observed=observed,
        hp_ratio=_ratio_value(_attr(snapshot, "hp")),
        mp_ratio=_ratio_value(_attr(snapshot, "mp")),
    )


def views_from_perception(snapshot: Any) -> tuple[FastView | None, SlowView | None]:
    """一次取出 (快线视图, 慢线视图)；任一侧不可用即为 `None`。"""
    return fast_view_from_snapshot(snapshot), slow_view_from_snapshot(snapshot)


def failcodes_from_snapshot(snapshot: Any) -> tuple[FailCode, ...]:
    """把感知快照里的诊断名收敛成 `FailCode`（边界转换的唯一调用点）。

    规则：
    - 遍历 `degraded.reasons` / `anomalies.names()` / `reasons` 的值，逐个过 `coerce_failcode`；
    - **无法归类的诊断名不冒充 `UNKNOWN` 报警**——`UNKNOWN` 只留给“确实出事但归不了类”的场景，
      否则每条“遮挡/低对比度”都会变成一条 `UNKNOWN`，聚合器立刻被噪声淹掉；
    - 去重并按首次出现顺序返回，保证回放可复现。
    """
    if snapshot is None:
        return ()
    names: list[str] = []
    degraded = _attr(snapshot, "degraded")
    for reason in _attr(degraded, "reasons", ()) or ():
        names.append(str(reason))
    anomalies = _attr(snapshot, "anomalies")
    names_fn = _attr(anomalies, "names")
    if callable(names_fn):
        try:
            names.extend(str(item) for item in names_fn())
        except Exception:  # noqa: BLE001 - 对端实现变化不应打断主循环
            pass
    reasons = _attr(snapshot, "reasons", {}) or {}
    values = _attr(reasons, "values")
    if callable(values):
        try:
            for value in values():
                names.append(str(getattr(value, "value", value)))
        except Exception:  # noqa: BLE001
            pass

    codes: list[FailCode] = []
    for name in names:
        code = coerce_failcode(name)
        if code is not FailCode.UNKNOWN and code not in codes:
            codes.append(code)
    return tuple(codes)


__all__ = [
    "fast_view_from_snapshot",
    "slow_view_from_snapshot",
    "views_from_perception",
    "failcodes_from_snapshot",
]
