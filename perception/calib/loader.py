"""标定配置加载器（M1）：严格校验 → 归一化为只读 dataclass。

规矩（源自 ``docs/PERCEPTION_DESIGN.md`` §7.1）：
1. **未知字段报错**：拼写错误必须立刻炸，绝不静默失效；
2. **缺字段即报错**：运行期不允许隐式 fallback（宁可启动失败，也不要静默用错阈值）；
3. 加载后运行时只剩 dataclass，**不再出现 dict 访问**；
4. 配置自带 `hash`（规范化 JSON 的 sha256），replay_v2 用它做"同帧同配置同结果"校验。

标定的 ``schema_version``（字符串 ``perception.calib/1``）与
``core.contracts.SCHEMA_VERSION``（整数契约版本）是两套独立版本，不得互相替代。
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

SCHEMA_VERSION = "perception.calib/1"
DEFAULT_PROFILE_ID = "win10_1280x720_100pct_default"
DEFAULT_CALIB_PATH = Path(__file__).resolve().parent / f"calib_{DEFAULT_PROFILE_ID}.json"
#: 仓库根：标定里的资产路径（模板 PNG 等）一律相对它，避免依赖当前工作目录。
REPO_ROOT = Path(__file__).resolve().parents[2]


def resolve_asset(path: str | Path) -> Path:
    """把标定里的相对路径解析成绝对路径（绝对路径原样返回）。"""
    candidate = Path(path)
    return candidate if candidate.is_absolute() else REPO_ROOT / candidate


_FILL_DIRS = ("ltr", "rtl", "ttb", "btb")
_MINIMAP_MODES = ("scrolling", "static_map")
_BORDER_MODES = ("auto", "manual")
_SLOT_ORDERS = ("ltr", "rtl")
_BACKENDS = ("openvino", "dml", "cpu")
_WINDOW_MODES = ("windowed", "borderless")
#: 送进模型的通道顺序（训练时用 rgb 导出的 ONNX 必须给 rgb，否则颜色全反、召回骤降）。
_CHANNEL_ORDERS = ("bgr", "rgb")
#: YOLO 输出张量布局：``auto`` 按维度大小推断，否则强按指定布局解。
_OUTPUT_LAYOUTS = ("auto", "nc_major", "n_major")


class CalibError(ValueError):
    """标定配置非法（字段缺失/未知/取值越界/hash 不符）。"""


# --------------------------------------------------------------------------------------
# 归一化后的只读结构
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CaptureCfg:
    window_title_regex: str
    client_w: int
    client_h: int
    dpi_scale: float
    window_mode: str


@dataclass(frozen=True, slots=True)
class Roi:
    """通用 ROI（客户区像素）；``inset`` 去掉描边/圆角，``fill_dir`` 决定填充方向。"""

    x: int
    y: int
    w: int
    h: int
    inset: int = 0
    fill_dir: str = "ltr"


@dataclass(frozen=True, slots=True)
class BorderCfg:
    mode: str
    tol: int


@dataclass(frozen=True, slots=True)
class MinimapRoi:
    x: int
    y: int
    w: int
    h: int
    border: BorderCfg


@dataclass(frozen=True, slots=True)
class NameTagRoi:
    x: int
    y: int
    w: int
    h: int
    center_priority: bool


@dataclass(frozen=True, slots=True)
class SlotCfg:
    size: int
    pitch: int
    count: int
    order: str


@dataclass(frozen=True, slots=True)
class BuffBarRoi:
    x: int
    y: int
    w: int
    h: int
    slot: SlotCfg


@dataclass(frozen=True, slots=True)
class Rect:
    x: int
    y: int
    w: int
    h: int


@dataclass(frozen=True, slots=True)
class ModalTemplateCfg:
    """弹窗模板（真截图截取）：``path`` 相对仓库根，``match_min`` 是 NCC 门限。

    ``search_pad`` 允许模板在 ROI 内小幅平移（私服弹窗位置固定，但换分辨率/皮肤会偏，
    留几像素余量比"位置偏 1px 就漏报"划算）。
    """

    path: str
    match_min: float
    search_pad: int


@dataclass(frozen=True, slots=True)
class AnomalyRoi:
    death_modal: Rect
    lie_modal: Rect
    disconnect_modal: Rect
    death_template: ModalTemplateCfg | None = None


@dataclass(frozen=True, slots=True)
class RoiCfg:
    hp_bar: Roi
    mp_bar: Roi
    minimap: MinimapRoi
    name_tag: NameTagRoi
    buff_bar: BuffBarRoi
    detect_rect: Rect
    anomaly: AnomalyRoi


@dataclass(frozen=True, slots=True)
class UiMaskItem:
    rect: Rect
    reason: str


@dataclass(frozen=True, slots=True)
class HsvRange:
    """单个 HSV 区间：``(h_min, h_max, s_min, s_max, v_min, v_max)``。"""

    lo: tuple[int, int, int]
    hi: tuple[int, int, int]


@dataclass(frozen=True, slots=True)
class BarHsv:
    ranges: tuple[HsvRange, ...]
    min_col_ratio: float
    min_occupancy: float
    empty_confirm_frames: int


@dataclass(frozen=True, slots=True)
class BorderHsv:
    s_max: int
    v_min: int


@dataclass(frozen=True, slots=True)
class DotHsv:
    ranges: tuple[HsvRange, ...]
    area_min: int
    area_max: int


@dataclass(frozen=True, slots=True)
class NameTagHsv:
    s_max: int
    v_min: int
    row_h_min: int
    row_h_max: int


@dataclass(frozen=True, slots=True)
class HsvCfg:
    hp: BarHsv
    mp: BarHsv
    minimap_border: BorderHsv
    minimap_dot: DotHsv
    name_tag: NameTagHsv


@dataclass(frozen=True, slots=True)
class Thresholds:
    """全部阈值（物理含义见设计 §5.3 / §3）；代码里禁止再出现裸数字。"""

    det_conf: float
    nms_iou: float
    #: 反变换回客户区像素后的最小边长（px）：小到只有几像素的框必然是 UI 噪点/特效残渣。
    det_min_box_px: int
    ui_mask_iou: float
    ui_mask_cover: float
    buff_icon_match_min: float
    buff_empty_match_min: float
    buff_absent_frames: int
    buff_absent_ms: float
    buff_present_frames: int
    cam_conf_min: float
    minimap_psr_min: float
    terrain_psr_min: float
    stale_fast_ms: float
    stale_mobs_ms: float
    stale_mobs_hard_ms: float
    stale_buff_ms: float
    stale_cam_ms: float
    black_luma: float
    black_ms: float
    capture_stall_ms: float
    fast_budget_ms: float
    budget_hpms_ms: float
    budget_minimap_ms: float
    budget_nametag_ms: float
    budget_terrain_ms: float
    budget_sentinel_ms: float
    budget_factor: float
    minimap_relocalize_ms: float
    minimap_max_dotless_frames: int
    minimap_max_align_fail_frames: int
    minimap_search_radius: int
    minimap_downsample_w: int
    minimap_downsample_h: int
    minimap_border_white_ratio: float
    minimap_border_max_offset: int
    minimap_border_close_ratio: float
    nametag_min_row_aspect: float
    sentinel_period_frames: int
    gray_sat_max: int
    gray_ratio_min: float
    death_confirm_frames: int
    modal_bright_ratio_min: float
    modal_contrast_min: float
    modal_confirm_frames: int
    terrain_max_fail_frames: int
    terrain_retry_ms: float
    terrain_patch_w: int
    terrain_patch_h: int


@dataclass(frozen=True, slots=True)
class MinimapCfg:
    """小地图语义（非纯数值参数）：是否滚动、小地图像素→世界单位比例。"""

    mode: str
    px_per_unit: float


@dataclass(frozen=True, slots=True)
class TerrainCfg:
    map_id: int
    plate: str
    meta: str
    px_per_unit: float
    origin: tuple[int, int]
    search_radius: int
    enabled_when_minimap_down: bool


@dataclass(frozen=True, slots=True)
class ModelCfg:
    """模型与推理参数；``path`` 相对仓库根（缺失即"未产出"，绝不返回空检测框）。

    ``intra_op_threads``：ORT 的算子内并行线程数。实测 6 线程 → 1 线程慢 2.2×，
    但集显笔记本上把 6 核吃满会抢游戏线程，因此必须显式配置而不是交给 ORT 默认值。
    """

    path: str
    input_size: tuple[int, int]
    classes: tuple[str, ...]
    normalize_in_graph: bool
    backend_preference: tuple[str, ...]
    intra_op_threads: int
    pad_value: int
    channel_order: str
    output_layout: str


@dataclass(frozen=True, slots=True)
class BuffsCfg:
    """Buff 图标素材**配置口**（M2 只登记素材是否存在，不做匹配）。

    ``templates``：``icon_id -> 模板 PNG 相对路径``，允许为空（= 还没素材）；
    ``empty_template``：空槽参考图路径，空串表示未提供。
    没有素材时任何调用都必须报"未产出"，**不允许为没有的图标编造模板**。
    """

    templates: Mapping[str, str]
    empty_template: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "templates", MappingProxyType(dict(self.templates)))


@dataclass(frozen=True, slots=True)
class Calib:
    """一份完整标定；``hash`` 为规范化 JSON（去掉 hash 字段本身）的 sha256。"""

    schema_version: str
    profile_id: str
    created_at: str
    author: str
    capture: CaptureCfg
    roi: RoiCfg
    ui_mask: tuple[UiMaskItem, ...]
    hsv: HsvCfg
    minimap: MinimapCfg
    thresholds: Thresholds
    terrain: TerrainCfg
    model: ModelCfg
    buffs: BuffsCfg
    hash: str


# --------------------------------------------------------------------------------------
# 校验小工具
# --------------------------------------------------------------------------------------


def _keys(raw: Any, path: str, *, required: tuple[str, ...], optional: tuple[str, ...] = ()) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        raise CalibError(f"{path} 必须是 JSON 对象，实际 {type(raw).__name__}")
    keys = set(raw)
    unknown = sorted(keys - set(required) - set(optional))
    if unknown:
        raise CalibError(f"{path} 存在未知字段: {unknown}")
    missing = sorted(set(required) - keys)
    if missing:
        raise CalibError(f"{path} 缺少必需字段: {missing}")
    return raw


def _int(raw: Mapping[str, Any], key: str, path: str, lo: int | None = None, hi: int | None = None) -> int:
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise CalibError(f"{path}.{key} 必须是整数，实际 {value!r}")
    if lo is not None and value < lo:
        raise CalibError(f"{path}.{key} 必须 ≥ {lo}，实际 {value}")
    if hi is not None and value > hi:
        raise CalibError(f"{path}.{key} 必须 ≤ {hi}，实际 {value}")
    return value


def _float(raw: Mapping[str, Any], key: str, path: str, lo: float | None = None, hi: float | None = None) -> float:
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CalibError(f"{path}.{key} 必须是数值，实际 {value!r}")
    value = float(value)
    if not math.isfinite(value):
        raise CalibError(f"{path}.{key} 必须是有限数值，实际 {value!r}")
    if lo is not None and value < lo:
        raise CalibError(f"{path}.{key} 必须 ≥ {lo}，实际 {value}")
    if hi is not None and value > hi:
        raise CalibError(f"{path}.{key} 必须 ≤ {hi}，实际 {value}")
    return value


def _str(raw: Mapping[str, Any], key: str, path: str, allowed: tuple[str, ...] | None = None) -> str:
    value = raw[key]
    if not isinstance(value, str):
        raise CalibError(f"{path}.{key} 必须是字符串，实际 {value!r}")
    if allowed is not None and value not in allowed:
        raise CalibError(f"{path}.{key} 只能取 {list(allowed)}，实际 {value!r}")
    return value


def _bool(raw: Mapping[str, Any], key: str, path: str) -> bool:
    value = raw[key]
    if not isinstance(value, bool):
        raise CalibError(f"{path}.{key} 必须是布尔值，实际 {value!r}")
    return value


def _int_pair(raw: Mapping[str, Any], key: str, path: str) -> tuple[int, int]:
    value = raw[key]
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise CalibError(f"{path}.{key} 必须是长度为 2 的整数数组，实际 {value!r}")
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise CalibError(f"{path}.{key} 只接受整数，实际 {value!r}")
    return int(value[0]), int(value[1])


# --------------------------------------------------------------------------------------
# 分段解析
# --------------------------------------------------------------------------------------


def _parse_capture(raw: Any, path: str = "capture") -> CaptureCfg:
    _keys(raw, path, required=("window_title_regex", "client_size", "dpi_scale", "window_mode"))
    width, height = _int_pair(raw, "client_size", path)
    if width <= 0 or height <= 0:
        raise CalibError(f"{path}.client_size 必须为正，实际 {(width, height)}")
    regex = _str(raw, "window_title_regex", path)
    if not regex:
        raise CalibError(f"{path}.window_title_regex 不能为空")
    return CaptureCfg(
        window_title_regex=regex,
        client_w=width,
        client_h=height,
        dpi_scale=_float(raw, "dpi_scale", path, 0.1, 10.0),
        window_mode=_str(raw, "window_mode", path, _WINDOW_MODES),
    )


def _parse_roi(raw: Any, path: str) -> Roi:
    _keys(raw, path, required=("x", "y", "w", "h", "inset", "fill_dir"))
    return Roi(
        x=_int(raw, "x", path, 0),
        y=_int(raw, "y", path, 0),
        w=_int(raw, "w", path, 1),
        h=_int(raw, "h", path, 1),
        inset=_int(raw, "inset", path, 0),
        fill_dir=_str(raw, "fill_dir", path, _FILL_DIRS),
    )


def _parse_rect(raw: Any, path: str) -> Rect:
    _keys(raw, path, required=("x", "y", "w", "h"))
    return Rect(
        x=_int(raw, "x", path, 0),
        y=_int(raw, "y", path, 0),
        w=_int(raw, "w", path, 1),
        h=_int(raw, "h", path, 1),
    )


def _parse_minimap_roi(raw: Any, path: str) -> MinimapRoi:
    _keys(raw, path, required=("x", "y", "w", "h", "border"))
    border_path = f"{path}.border"
    _keys(raw["border"], border_path, required=("mode", "tol"))
    return MinimapRoi(
        x=_int(raw, "x", path, 0),
        y=_int(raw, "y", path, 0),
        w=_int(raw, "w", path, 1),
        h=_int(raw, "h", path, 1),
        border=BorderCfg(
            mode=_str(raw["border"], "mode", border_path, _BORDER_MODES),
            tol=_int(raw["border"], "tol", border_path, 0),
        ),
    )


def _parse_buff_bar(raw: Any, path: str) -> BuffBarRoi:
    _keys(raw, path, required=("x", "y", "w", "h", "slot"))
    slot_path = f"{path}.slot"
    slot_raw = raw["slot"]
    _keys(slot_raw, slot_path, required=("size", "pitch", "count", "order"))
    slot = SlotCfg(
        size=_int(slot_raw, "size", slot_path, 1),
        pitch=_int(slot_raw, "pitch", slot_path, 1),
        count=_int(slot_raw, "count", slot_path, 1),
        order=_str(slot_raw, "order", slot_path, _SLOT_ORDERS),
    )
    bar = BuffBarRoi(
        x=_int(raw, "x", path, 0),
        y=_int(raw, "y", path, 0),
        w=_int(raw, "w", path, 1),
        h=_int(raw, "h", path, 1),
        slot=slot,
    )
    # 自洽性：槽位必须能完整摆进条内，否则加载即失败（设计 §7.3）
    if slot.count * slot.pitch > bar.w:
        raise CalibError(
            f"{path}.slot: count×pitch={slot.count * slot.pitch} 超出 buff_bar 宽度 {bar.w}"
        )
    if slot.size > slot.pitch:
        raise CalibError(f"{path}.slot: size({slot.size}) 不得大于 pitch({slot.pitch})")
    return bar


def _parse_modal_template(raw: Any, path: str) -> ModalTemplateCfg:
    _keys(raw, path, required=("path", "match_min", "search_pad"))
    return ModalTemplateCfg(
        path=_str(raw, "path", path),
        match_min=_float(raw, "match_min", path, 0.0, 1.0),
        search_pad=_int(raw, "search_pad", path, 0),
    )


def _parse_roi_cfg(raw: Any) -> RoiCfg:
    path = "roi"
    _keys(
        raw,
        path,
        required=("hp_bar", "mp_bar", "minimap", "name_tag", "buff_bar", "detect_rect", "anomaly"),
    )
    anomaly_path = f"{path}.anomaly"
    anomaly_raw = raw["anomaly"]
    _keys(
        anomaly_raw,
        anomaly_path,
        required=("death_modal", "lie_modal", "disconnect_modal"),
        optional=("death_template",),
    )
    template = (
        _parse_modal_template(anomaly_raw["death_template"], f"{anomaly_path}.death_template")
        if "death_template" in anomaly_raw
        else None
    )
    return RoiCfg(
        hp_bar=_parse_roi(raw["hp_bar"], f"{path}.hp_bar"),
        mp_bar=_parse_roi(raw["mp_bar"], f"{path}.mp_bar"),
        minimap=_parse_minimap_roi(raw["minimap"], f"{path}.minimap"),
        name_tag=_parse_name_tag_roi(raw["name_tag"], f"{path}.name_tag"),
        buff_bar=_parse_buff_bar(raw["buff_bar"], f"{path}.buff_bar"),
        detect_rect=_parse_rect(raw["detect_rect"], f"{path}.detect_rect"),
        anomaly=AnomalyRoi(
            death_modal=_parse_rect(anomaly_raw["death_modal"], f"{anomaly_path}.death_modal"),
            lie_modal=_parse_rect(anomaly_raw["lie_modal"], f"{anomaly_path}.lie_modal"),
            disconnect_modal=_parse_rect(
                anomaly_raw["disconnect_modal"], f"{anomaly_path}.disconnect_modal"
            ),
            death_template=template,
        ),
    )


def _parse_name_tag_roi(raw: Any, path: str) -> NameTagRoi:
    _keys(raw, path, required=("x", "y", "w", "h", "center_priority"))
    return NameTagRoi(
        x=_int(raw, "x", path, 0),
        y=_int(raw, "y", path, 0),
        w=_int(raw, "w", path, 1),
        h=_int(raw, "h", path, 1),
        center_priority=_bool(raw, "center_priority", path),
    )


def _parse_ui_mask(raw: Any) -> tuple[UiMaskItem, ...]:
    if not isinstance(raw, list) or not raw:
        raise CalibError("ui_mask 必须是非空数组")
    items: list[UiMaskItem] = []
    for index, item in enumerate(raw):
        path = f"ui_mask[{index}]"
        _keys(item, path, required=("x", "y", "w", "h", "reason"))
        reason = _str(item, "reason", path)
        if not reason:
            raise CalibError(f"{path}.reason 不能为空")
        items.append(
            UiMaskItem(
                rect=Rect(
                    x=_int(item, "x", path, 0),
                    y=_int(item, "y", path, 0),
                    w=_int(item, "w", path, 1),
                    h=_int(item, "h", path, 1),
                ),
                reason=reason,
            )
        )
    return tuple(items)


def _parse_hsv_range(raw: Any, path: str) -> HsvRange:
    if not isinstance(raw, (list, tuple)) or len(raw) != 6:
        raise CalibError(f"{path} 必须是长度为 6 的数组 [h_min,h_max,s_min,s_max,v_min,v_max]")
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, int):
            raise CalibError(f"{path} 只接受整数，实际 {raw!r}")
    h_min, h_max, s_min, s_max, v_min, v_max = (int(v) for v in raw)
    if not (0 <= h_min <= h_max <= 180):
        raise CalibError(f"{path} 的 H 必须满足 0 ≤ h_min ≤ h_max ≤ 180，实际 {raw!r}")
    if not (0 <= s_min <= s_max <= 255):
        raise CalibError(f"{path} 的 S 必须满足 0 ≤ s_min ≤ s_max ≤ 255，实际 {raw!r}")
    if not (0 <= v_min <= v_max <= 255):
        raise CalibError(f"{path} 的 V 必须满足 0 ≤ v_min ≤ v_max ≤ 255，实际 {raw!r}")
    return HsvRange(lo=(h_min, s_min, v_min), hi=(h_max, s_max, v_max))


def _parse_ranges(raw: Mapping[str, Any], path: str) -> tuple[HsvRange, ...]:
    ranges = raw["ranges"]
    if not isinstance(ranges, list) or not ranges:
        raise CalibError(f"{path}.ranges 必须是非空数组")
    return tuple(_parse_hsv_range(item, f"{path}.ranges[{i}]") for i, item in enumerate(ranges))


def _parse_bar_hsv(raw: Any, path: str) -> BarHsv:
    _keys(raw, path, required=("ranges", "min_col_ratio", "min_occupancy", "empty_confirm_frames"))
    return BarHsv(
        ranges=_parse_ranges(raw, path),
        min_col_ratio=_float(raw, "min_col_ratio", path, 0.0, 1.0),
        min_occupancy=_float(raw, "min_occupancy", path, 0.0, 1.0),
        empty_confirm_frames=_int(raw, "empty_confirm_frames", path, 1),
    )


def _parse_hsv_cfg(raw: Any) -> HsvCfg:
    path = "hsv"
    _keys(raw, path, required=("hp", "mp", "minimap_border", "minimap_dot", "name_tag"))
    border_path = f"{path}.minimap_border"
    _keys(raw["minimap_border"], border_path, required=("s_max", "v_min"))
    dot_path = f"{path}.minimap_dot"
    _keys(raw["minimap_dot"], dot_path, required=("ranges", "area_min", "area_max"))
    tag_path = f"{path}.name_tag"
    _keys(raw["name_tag"], tag_path, required=("s_max", "v_min", "row_h_min", "row_h_max"))
    area_min = _int(raw["minimap_dot"], "area_min", dot_path, 1)
    area_max = _int(raw["minimap_dot"], "area_max", dot_path, 1)
    if area_min > area_max:
        raise CalibError(f"{dot_path} 必须满足 area_min ≤ area_max，实际 {(area_min, area_max)}")
    row_h_min = _int(raw["name_tag"], "row_h_min", tag_path, 1)
    row_h_max = _int(raw["name_tag"], "row_h_max", tag_path, 1)
    if row_h_min > row_h_max:
        raise CalibError(f"{tag_path} 必须满足 row_h_min ≤ row_h_max，实际 {(row_h_min, row_h_max)}")
    return HsvCfg(
        hp=_parse_bar_hsv(raw["hp"], f"{path}.hp"),
        mp=_parse_bar_hsv(raw["mp"], f"{path}.mp"),
        minimap_border=BorderHsv(
            s_max=_int(raw["minimap_border"], "s_max", border_path, 0, 255),
            v_min=_int(raw["minimap_border"], "v_min", border_path, 0, 255),
        ),
        minimap_dot=DotHsv(
            ranges=_parse_ranges(raw["minimap_dot"], dot_path),
            area_min=area_min,
            area_max=area_max,
        ),
        name_tag=NameTagHsv(
            s_max=_int(raw["name_tag"], "s_max", tag_path, 0, 255),
            v_min=_int(raw["name_tag"], "v_min", tag_path, 0, 255),
            row_h_min=row_h_min,
            row_h_max=row_h_max,
        ),
    )


#: thresholds 字段表：key -> (类型, 下限, 上限)；``i`` = int，``f`` = float。
_THRESHOLD_SPEC: Mapping[str, tuple[str, float | None, float | None]] = {
    "det_conf": ("f", 0.0, 1.0),
    "nms_iou": ("f", 0.0, 1.0),
    "det_min_box_px": ("i", 1, None),
    "ui_mask_iou": ("f", 0.0, 1.0),
    "ui_mask_cover": ("f", 0.0, 1.0),
    "buff_icon_match_min": ("f", 0.0, 1.0),
    "buff_empty_match_min": ("f", 0.0, 1.0),
    "buff_absent_frames": ("i", 1, None),
    "buff_absent_ms": ("f", 0.0, None),
    "buff_present_frames": ("i", 1, None),
    "cam_conf_min": ("f", 0.0, 1.0),
    "minimap_psr_min": ("f", 1.0, None),
    "terrain_psr_min": ("f", 1.0, None),
    "stale_fast_ms": ("f", 1.0, None),
    "stale_mobs_ms": ("f", 1.0, None),
    "stale_mobs_hard_ms": ("f", 1.0, None),
    "stale_buff_ms": ("f", 1.0, None),
    "stale_cam_ms": ("f", 1.0, None),
    "black_luma": ("f", 0.0, 255.0),
    "black_ms": ("f", 0.0, None),
    "capture_stall_ms": ("f", 1.0, None),
    "fast_budget_ms": ("f", 0.1, None),
    "budget_hpms_ms": ("f", 0.01, None),
    "budget_minimap_ms": ("f", 0.01, None),
    "budget_nametag_ms": ("f", 0.01, None),
    "budget_terrain_ms": ("f", 0.01, None),
    "budget_sentinel_ms": ("f", 0.01, None),
    "budget_factor": ("f", 1.0, None),
    "minimap_relocalize_ms": ("f", 0.0, None),
    "minimap_max_dotless_frames": ("i", 1, None),
    "minimap_max_align_fail_frames": ("i", 1, None),
    "minimap_search_radius": ("i", 1, None),
    "minimap_downsample_w": ("i", 8, None),
    "minimap_downsample_h": ("i", 8, None),
    "minimap_border_white_ratio": ("f", 0.1, 1.0),
    "minimap_border_max_offset": ("i", 0, None),
    "minimap_border_close_ratio": ("f", 0.1, 1.0),
    "nametag_min_row_aspect": ("f", 1.0, None),
    "sentinel_period_frames": ("i", 1, None),
    "gray_sat_max": ("i", 0, 255),
    "gray_ratio_min": ("f", 0.0, 1.0),
    "death_confirm_frames": ("i", 1, None),
    "modal_bright_ratio_min": ("f", 0.0, 1.0),
    "modal_contrast_min": ("f", 0.0, 255.0),
    "modal_confirm_frames": ("i", 1, None),
    "terrain_max_fail_frames": ("i", 1, None),
    "terrain_retry_ms": ("f", 0.0, None),
    "terrain_patch_w": ("i", 32, None),
    "terrain_patch_h": ("i", 32, None),
}


def _parse_thresholds(raw: Any) -> Thresholds:
    path = "thresholds"
    _keys(raw, path, required=tuple(_THRESHOLD_SPEC))
    values: dict[str, float] = {}
    for key, (kind, lo, hi) in _THRESHOLD_SPEC.items():
        if kind == "i":
            values[key] = _int(raw, key, path, None if lo is None else int(lo), None if hi is None else int(hi))
        else:
            values[key] = _float(raw, key, path, lo, hi)
    fields = Thresholds.__dataclass_fields__  # noqa: SLF001 - 用表驱动构造，避免 50 行样板
    return Thresholds(**{name: values[name] for name in fields})


def _parse_minimap_cfg(raw: Any) -> MinimapCfg:
    path = "minimap"
    _keys(raw, path, required=("mode", "px_per_unit"))
    return MinimapCfg(
        mode=_str(raw, "mode", path, _MINIMAP_MODES),
        px_per_unit=_float(raw, "px_per_unit", path, 0.01, 100.0),
    )


def _parse_terrain(raw: Any) -> TerrainCfg:
    path = "terrain"
    _keys(
        raw,
        path,
        required=(
            "map_id",
            "plate",
            "meta",
            "px_per_unit",
            "origin",
            "search_radius",
            "enabled_when_minimap_down",
        ),
    )
    return TerrainCfg(
        map_id=_int(raw, "map_id", path, 0),
        plate=_str(raw, "plate", path),
        meta=_str(raw, "meta", path),
        px_per_unit=_float(raw, "px_per_unit", path, 0.01, 100.0),
        origin=_int_pair(raw, "origin", path),
        search_radius=_int(raw, "search_radius", path, 1),
        enabled_when_minimap_down=_bool(raw, "enabled_when_minimap_down", path),
    )


def _parse_model(raw: Any) -> ModelCfg:
    path = "model"
    _keys(
        raw,
        path,
        required=(
            "path",
            "input_size",
            "classes",
            "normalize_in_graph",
            "backend_preference",
            "intra_op_threads",
            "pad_value",
            "channel_order",
            "output_layout",
        ),
    )
    size = _int_pair(raw, "input_size", path)
    if size[0] % 32 or size[1] % 32:
        raise CalibError(f"{path}.input_size 必须是 32 的倍数，实际 {size}")
    classes = raw["classes"]
    if not isinstance(classes, list) or not classes or not all(isinstance(c, str) and c for c in classes):
        raise CalibError(f"{path}.classes 必须是非空字符串数组")
    prefs = raw["backend_preference"]
    if not isinstance(prefs, list) or not prefs:
        raise CalibError(f"{path}.backend_preference 必须是非空数组")
    for pref in prefs:
        if pref not in _BACKENDS:
            raise CalibError(f"{path}.backend_preference 只能取 {list(_BACKENDS)}，实际 {pref!r}")
    return ModelCfg(
        path=_str(raw, "path", path),
        input_size=size,
        classes=tuple(classes),
        normalize_in_graph=_bool(raw, "normalize_in_graph", path),
        backend_preference=tuple(prefs),
        intra_op_threads=_int(raw, "intra_op_threads", path, 1, 64),
        pad_value=_int(raw, "pad_value", path, 0, 255),
        channel_order=_str(raw, "channel_order", path, _CHANNEL_ORDERS),
        output_layout=_str(raw, "output_layout", path, _OUTPUT_LAYOUTS),
    )


def _parse_buffs(raw: Any) -> BuffsCfg:
    """Buff 图标配置口：只登记路径，**不校验文件存在**（缺失由 ``BuffIconCatalog`` 如实上报）。"""
    path = "buffs"
    _keys(raw, path, required=("templates", "empty_template"))
    templates = raw["templates"]
    if not isinstance(templates, Mapping):
        raise CalibError(f"{path}.templates 必须是 JSON 对象（icon_id → 相对路径），实际 {type(templates).__name__}")
    cleaned: dict[str, str] = {}
    for icon_id, rel_path in templates.items():
        if not isinstance(icon_id, str) or not icon_id:
            raise CalibError(f"{path}.templates 的键必须是非空字符串，实际 {icon_id!r}")
        if not isinstance(rel_path, str) or not rel_path:
            raise CalibError(f"{path}.templates.{icon_id} 必须是非空字符串路径，实际 {rel_path!r}")
        cleaned[icon_id] = rel_path
    return BuffsCfg(templates=cleaned, empty_template=_str(raw, "empty_template", path))


def _validate_roi_inside(rect: Any, client_w: int, client_h: int, path: str) -> None:
    if rect.x + rect.w > client_w or rect.y + rect.h > client_h:
        raise CalibError(
            f"{path} 超出客户区 {client_w}x{client_h}: "
            f"x={rect.x}, y={rect.y}, w={rect.w}, h={rect.h}"
        )


def _cross_check(calib: Calib) -> None:
    """跨字段自洽性校验：ROI 越界、槽位排布、阈值相对关系。"""
    width = calib.capture.client_w
    height = calib.capture.client_h
    roi = calib.roi
    _validate_roi_inside(roi.hp_bar, width, height, "roi.hp_bar")
    _validate_roi_inside(roi.mp_bar, width, height, "roi.mp_bar")
    _validate_roi_inside(roi.minimap, width, height, "roi.minimap")
    _validate_roi_inside(roi.name_tag, width, height, "roi.name_tag")
    _validate_roi_inside(roi.buff_bar, width, height, "roi.buff_bar")
    _validate_roi_inside(roi.detect_rect, width, height, "roi.detect_rect")
    _validate_roi_inside(roi.anomaly.death_modal, width, height, "roi.anomaly.death_modal")
    _validate_roi_inside(roi.anomaly.lie_modal, width, height, "roi.anomaly.lie_modal")
    _validate_roi_inside(roi.anomaly.disconnect_modal, width, height, "roi.anomaly.disconnect_modal")
    for index, item in enumerate(calib.ui_mask):
        _validate_roi_inside(item.rect, width, height, f"ui_mask[{index}]")
    for name, bar in (("hp_bar", roi.hp_bar), ("mp_bar", roi.mp_bar)):
        if bar.inset * 2 >= min(bar.w, bar.h):
            raise CalibError(f"roi.{name}.inset({bar.inset}) 过大，内缩后无有效区域")
    th = calib.thresholds
    if not (th.stale_mobs_ms <= th.stale_mobs_hard_ms):
        raise CalibError(
            f"thresholds 必须满足 stale_mobs_ms({th.stale_mobs_ms}) ≤ "
            f"stale_mobs_hard_ms({th.stale_mobs_hard_ms})"
        )
    if th.terrain_psr_min > 0 and th.minimap_psr_min <= 1.0:
        raise CalibError("thresholds.minimap_psr_min 必须 > 1.0")


# --------------------------------------------------------------------------------------
# hash 与加载入口
# --------------------------------------------------------------------------------------


def canonical_json(payload: Mapping[str, Any]) -> str:
    """规范化 JSON（键排序、无多余空白），保证跨平台 hash 稳定。"""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_hash(payload: Mapping[str, Any]) -> str:
    """计算标定 hash：先剔除 ``hash`` 字段本身，避免自指。"""
    body = {k: v for k, v in payload.items() if k != "hash"}
    digest = hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def parse_calib(payload: Mapping[str, Any], *, verify_hash: bool = True) -> Calib:
    """把已解析的 JSON 字典归一化为 ``Calib``（不做 IO）。"""
    _keys(
        payload,
        "$",
        required=(
            "schema_version",
            "profile_id",
            "created_at",
            "author",
            "capture",
            "roi",
            "ui_mask",
            "hsv",
            "minimap",
            "thresholds",
            "terrain",
            "model",
            "buffs",
            "hash",
        ),
    )
    schema_version = _str(payload, "schema_version", "$")
    if schema_version != SCHEMA_VERSION:
        raise CalibError(
            f"schema_version 不支持: {schema_version!r}（本实现只认 {SCHEMA_VERSION!r}）"
        )
    declared = _str(payload, "hash", "$")
    if verify_hash:
        expected = compute_hash(payload)
        if declared != expected:
            raise CalibError(f"hash 不符：声明 {declared}，实际 {expected}（改过配置就要重算 hash）")
    calib = Calib(
        schema_version=schema_version,
        profile_id=_str(payload, "profile_id", "$"),
        created_at=_str(payload, "created_at", "$"),
        author=_str(payload, "author", "$"),
        capture=_parse_capture(payload["capture"]),
        roi=_parse_roi_cfg(payload["roi"]),
        ui_mask=_parse_ui_mask(payload["ui_mask"]),
        hsv=_parse_hsv_cfg(payload["hsv"]),
        minimap=_parse_minimap_cfg(payload["minimap"]),
        thresholds=_parse_thresholds(payload["thresholds"]),
        terrain=_parse_terrain(payload["terrain"]),
        model=_parse_model(payload["model"]),
        buffs=_parse_buffs(payload["buffs"]),
        hash=declared,
    )
    _cross_check(calib)
    return calib


def load_calib(path: str | Path | None = None, *, verify_hash: bool = True) -> Calib:
    """从磁盘加载并校验标定；默认读取仓库内置的 1280×720 标定。"""
    target = Path(path) if path is not None else DEFAULT_CALIB_PATH
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CalibError(f"标定文件不存在: {target}") from exc
    except json.JSONDecodeError as exc:
        raise CalibError(f"标定文件不是合法 JSON: {target}（{exc}）") from exc
    return parse_calib(raw, verify_hash=verify_hash)


if __name__ == "__main__":  # pragma: no cover - 离线工具：打印/校验规范化 hash
    import sys

    calib_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_CALIB_PATH
    raw_payload = json.loads(calib_path.read_text(encoding="utf-8"))
    print(f"文件: {calib_path}")
    print(f"声明 hash: {raw_payload.get('hash', '(缺失)')}")
    print(f"实际 hash: {compute_hash(raw_payload)}")
