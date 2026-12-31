"""快线算法测试：血蓝条、小地图、名字标签、异常哨兵。

全部用 ``perception.synth`` 的**纯内存合成帧**驱动，因此可以在 CI 里跑；
合成帧只验证"算法在已知输入上算得对"，不代表实机精度（实机素材缺口见交付汇报）。
"""

from __future__ import annotations

import dataclasses

import numpy as np
import pytest

from core.failcodes import FailCode
from perception.calib.loader import BorderCfg, Calib, load_calib
from perception.fast.hpmp import BarReader
from perception.fast.minimap import MinimapReader
from perception.fast.nametag import NameTagReader
from perception.fast.sentinel import Sentinel, anomaly_failcodes
from perception.frame import to_bgra_view
from perception.snapshot import AnomalyKind, Reason
from perception.synth import (
    BAR_EMPTY,
    DOT_FILL,
    HP_FILL,
    blank_scene,
    build_scene,
    make_frame,
    paint_minimap,
    paint_rect,
)

GRAY_FILL = (150, 150, 150)  # 低饱和灰：既不是血条色，也判不出颜色


@pytest.fixture(scope="module")
def calib() -> Calib:
    return load_calib()


def _bar_frame(ratio: float, *, rtl: bool = False, mode: str = "normal") -> np.ndarray:
    """画一条血条：mode=normal/empty/occluded/broken。"""
    roi = load_calib().roi.hp_bar
    image = blank_scene(1280, 720)
    inner_w = roi.w - 2 * roi.inset
    inner_h = roi.h - 2 * roi.inset
    paint_rect(image, roi.x + roi.inset, roi.y + roi.inset, inner_w, inner_h, BAR_EMPTY)
    filled = int(round(inner_w * ratio))
    x = roi.x + roi.inset if not rtl else roi.x + roi.w - roi.inset - filled
    if mode == "normal":
        paint_rect(image, x, roi.y + roi.inset, filled, inner_h, HP_FILL)
    elif mode == "occluded":
        # 只有 3 列可见：等效"被技能特效挡住大半"
        paint_rect(image, roi.x + roi.inset, roi.y + roi.inset, 3, inner_h, HP_FILL)
        paint_rect(image, roi.x + roi.inset + 3, roi.y + roi.inset, inner_w - 3, inner_h, GRAY_FILL)
    elif mode == "broken":
        # 三段断裂：位置按 ROI 宽度比例给，改标定宽度不用同步改测试
        for start, width in ((0.00, 0.28), (0.38, 0.28), (0.76, 0.19)):
            paint_rect(
                image,
                roi.x + roi.inset + int(inner_w * start),
                roi.y + roi.inset,
                max(1, int(inner_w * width)),
                inner_h,
                HP_FILL,
            )
    elif mode == "empty":
        pass
    else:  # pragma: no cover - 防御
        raise ValueError(mode)
    return make_frame(image, captured_at=0.0)


# ---------------------------------------------------------------------- 血蓝条


def test_hp_ratio_ltr(calib: Calib) -> None:
    reader = BarReader(calib.hsv.hp, calib.roi.hp_bar)
    ratio, reason = reader.read(to_bgra_view(_bar_frame(0.62)))
    assert reason is None and ratio is not None
    assert ratio.value == pytest.approx(0.62, abs=0.01)
    assert ratio.conf is None and ratio.roi_clipped is False


def test_hp_ratio_rtl(calib: Calib) -> None:
    roi = dataclasses.replace(calib.roi.hp_bar, fill_dir="rtl")
    reader = BarReader(calib.hsv.hp, roi)
    ratio, reason = reader.read(to_bgra_view(_bar_frame(0.45, rtl=True)))
    assert reason is None and ratio is not None
    assert ratio.value == pytest.approx(0.45, abs=0.01)


def test_hp_full_bar(calib: Calib) -> None:
    reader = BarReader(calib.hsv.hp, calib.roi.hp_bar)
    ratio, reason = reader.read(to_bgra_view(_bar_frame(1.0)))
    assert reason is None and ratio is not None
    assert ratio.value == pytest.approx(1.0, abs=0.005)


def test_hp_too_few_pixels_when_mostly_occluded(calib: Calib) -> None:
    reader = BarReader(calib.hsv.hp, calib.roi.hp_bar)
    ratio, reason = reader.read(to_bgra_view(_bar_frame(0.62, mode="occluded")))
    assert ratio is None and reason is Reason.TOO_FEW_PIXELS


def test_hp_broken_fill(calib: Calib) -> None:
    reader = BarReader(calib.hsv.hp, calib.roi.hp_bar)
    ratio, reason = reader.read(to_bgra_view(_bar_frame(0.62, mode="broken")))
    assert ratio is None and reason is Reason.BROKEN_FILL


def test_hp_empty_is_ambiguous_without_death_evidence(calib: Calib) -> None:
    reader = BarReader(calib.hsv.hp, calib.roi.hp_bar)
    view = to_bgra_view(_bar_frame(0.0, mode="empty"))
    for _ in range(5):
        ratio, reason = reader.read(view, death_evidence=False)
        assert ratio is None and reason is Reason.AMBIGUOUS_EMPTY


def test_hp_empty_becomes_zero_only_with_death_evidence(calib: Calib) -> None:
    reader = BarReader(calib.hsv.hp, calib.roi.hp_bar)
    view = to_bgra_view(_bar_frame(0.0, mode="empty"))
    results = [reader.read(view, death_evidence=True) for _ in range(calib.hsv.hp.empty_confirm_frames)]
    ratio, reason = results[-1]
    assert reason is None and ratio is not None and ratio.value == 0.0


def test_hp_clipped_roi_returns_none(calib: Calib) -> None:
    roi = dataclasses.replace(calib.roi.hp_bar, x=1200, w=200)
    reader = BarReader(calib.hsv.hp, roi)
    ratio, reason = reader.read(to_bgra_view(make_frame(blank_scene(1280, 720), captured_at=0.0)))
    assert ratio is None and reason is Reason.ROI_CLIPPED


# ---------------------------------------------------------------------- 小地图


def _minimap_state(reader: MinimapReader, frame, now: float):
    return reader.read(to_bgra_view(frame), now=now)


def test_minimap_dots_and_second_frame_camera(calib: Calib) -> None:
    reader = MinimapReader(calib)
    first = build_scene(calib, captured_at=0.0, minimap_offset=(0, 0), dots=((60, 40), (20, 90)))
    state, cam, reason = _minimap_state(reader, first, 0.0)
    assert state is not None and len(state.dots) == 2
    assert state.source == "scrolling" and state.conf == 0.0
    assert cam is None and reason is Reason.LOW_CONF  # 首帧只建参考，不给位移
    roi = calib.roi.minimap
    xs = sorted(round(dot.x) for dot in state.dots)
    # 合成帧把黄点画在 (roi.x + 1 + dot_x, ...) 处，4×4 块质心再 +2
    assert xs[0] == pytest.approx(roi.x + 1 + 20 + 2, abs=3)
    assert xs[1] == pytest.approx(roi.x + 1 + 60 + 2, abs=3)

    second = build_scene(calib, captured_at=0.016, minimap_offset=(10, 4), dots=((60, 40), (20, 90)))
    state2, cam2, reason2 = _minimap_state(reader, second, 0.016)
    assert state2 is not None and cam2 is not None and reason2 is None
    # 内容右移 10 / 下移 4 → 相机左移 10 / 上移 4（px_per_unit=1）
    assert cam2.x == pytest.approx(-10.0, abs=2.0)
    assert cam2.y == pytest.approx(-4.0, abs=2.0)
    assert cam2.source == "minimap" and 0.0 < cam2.conf <= 1.0


def _auto_border_calib(calib: Calib) -> Calib:
    """把标定改成"白框自动搜索"模式（真机标定默认是 manual 固定 UI）。"""
    minimap = dataclasses.replace(calib.roi.minimap, border=BorderCfg(mode="auto", tol=12))
    return dataclasses.replace(calib, roi=dataclasses.replace(calib.roi, minimap=minimap))


def test_minimap_missing_border_returns_none(calib: Calib) -> None:
    """auto 模式：找不到白框且无缓存 → 整体判空（不猜内区）。"""
    reader = MinimapReader(_auto_border_calib(calib))
    frame = make_frame(blank_scene(1280, 720), captured_at=0.0)
    state, cam, reason = _minimap_state(reader, frame, 0.0)
    assert state is None and cam is None and reason is Reason.LOW_CONF


def test_minimap_manual_mode_trusts_calibrated_roi(calib: Calib) -> None:
    """manual 模式（真机 WingsMS 标定）：ROI 即内区，不做白框搜索。

    私服小地图面板位置固定，白框搜索会把标题栏并进内区、污染滚动估计；
    代价是"面板被拖动/缩放"必须重新标定，因此这里把内区必须等于 ROI 钉死。
    """
    reader = MinimapReader(calib)
    roi = calib.roi.minimap
    frame = make_frame(blank_scene(1280, 720), captured_at=0.0)
    state, cam, reason = _minimap_state(reader, frame, 0.0)
    assert state is not None
    assert state.inner_rect == (roi.x, roi.y, roi.x + roi.w, roi.y + roi.h)
    assert state.dots == () and cam is None and reason is Reason.LOW_CONF


def test_minimap_static_mode_reports_no_camera(calib: Calib) -> None:
    static_calib = dataclasses.replace(
        calib, minimap=dataclasses.replace(calib.minimap, mode="static_map")
    )
    reader = MinimapReader(static_calib)
    frame = build_scene(static_calib, captured_at=0.0)
    state, cam, reason = _minimap_state(reader, frame, 0.0)
    assert state is not None and state.source == "static_map" and state.conf == 0.0
    assert cam is None and reason is Reason.LOW_CONF


def test_minimap_yellow_icon_ignored_when_too_large(calib: Calib) -> None:
    """面积超过 area_max 的黄色区域不算标记点（例如地图大图标）。"""
    image = blank_scene(1280, 720)
    paint_minimap(image, calib, dots=())
    roi = calib.roi.minimap
    paint_rect(image, roi.x + 20, roi.y + 20, 30, 30, DOT_FILL)  # 900 px² > 400
    reader = MinimapReader(calib)
    state, _cam, _reason = _minimap_state(reader, make_frame(image, captured_at=0.0), 0.0)
    assert state is not None and state.dots == ()


# ---------------------------------------------------------------------- 名字标签


def test_nametag_found_near_screen_center(calib: Calib) -> None:
    reader = NameTagReader(calib)
    frame = build_scene(calib, captured_at=0.0, nametag=True)
    tag, reason = reader.read(to_bgra_view(frame))
    assert reason is None and tag is not None
    roi = calib.roi.name_tag
    # 合成帧把名字标签画在 ROI 正中（见 synth.build_scene）
    assert tag.center[0] == pytest.approx(roi.x + roi.w // 2, abs=4)
    assert tag.center[1] == pytest.approx(roi.y + roi.h // 2, abs=4)
    assert tag.conf is None  # 无字符模板，不编造置信度


def test_nametag_missing_returns_none(calib: Calib) -> None:
    reader = NameTagReader(calib)
    frame = build_scene(calib, captured_at=0.0, nametag=False)
    tag, reason = reader.read(to_bgra_view(frame))
    assert tag is None and reason is Reason.TOO_FEW_PIXELS


# ---------------------------------------------------------------------- 异常哨兵


def _flat_frame(color: tuple[int, int, int], captured_at: float = 0.0):
    image = np.empty((720, 1280, 3), dtype=np.uint8)
    image[:, :] = color
    return make_frame(image, captured_at=captured_at)


def test_sentinel_black_screen_needs_sustained_darkness(calib: Calib) -> None:
    sentinel = Sentinel(calib)
    dark = to_bgra_view(_flat_frame((0, 0, 0), captured_at=0.0))
    flags = sentinel.poll(dark, now=0.0, captured_at=0.0, nametag_found=True)
    assert not flags.has(AnomalyKind.BLACK_SCREEN)  # 时长不够，不报
    flags = sentinel.poll(dark, now=1.7, captured_at=1.7, nametag_found=True)
    assert flags.has(AnomalyKind.BLACK_SCREEN)
    assert FailCode.SENSOR_LOST in anomaly_failcodes(flags)


def test_sentinel_capture_stalled(calib: Calib) -> None:
    sentinel = Sentinel(calib)
    frame = to_bgra_view(_flat_frame((40, 40, 40), captured_at=0.0))
    flags = sentinel.poll(frame, now=0.8, captured_at=0.0, nametag_found=True)
    assert flags.has(AnomalyKind.CAPTURE_STALLED)
    assert flags.conf["capture_stalled"] > 0.0


def test_sentinel_death_requires_confirmation(calib: Calib) -> None:
    sentinel = Sentinel(calib)
    gray = to_bgra_view(_flat_frame(GRAY_FILL, captured_at=0.0))
    first = sentinel.poll(gray, now=0.0, captured_at=0.0, nametag_found=False)
    assert not first.has(AnomalyKind.DEATH_SUSPECT)
    second = sentinel.poll(gray, now=0.1, captured_at=0.1, nametag_found=False)
    assert second.has(AnomalyKind.DEATH_SUSPECT)
    assert FailCode.HP_EMPTY_ALERT in anomaly_failcodes(second)


def test_sentinel_modal_suspected_maps_to_unknown(calib: Calib) -> None:
    sentinel = Sentinel(calib)
    image = np.empty((720, 1280, 3), dtype=np.uint8)
    image[:, :] = (20, 20, 20)
    roi = calib.roi.anomaly.lie_modal
    paint_rect(image, roi.x + 20, roi.y + 20, roi.w - 40, roi.h - 40, (250, 250, 250))
    view = to_bgra_view(make_frame(image, captured_at=0.0))
    sentinel.poll(view, now=0.0, captured_at=0.0, nametag_found=True)
    flags = sentinel.poll(view, now=0.1, captured_at=0.1, nametag_found=True)
    assert flags.has(AnomalyKind.MODAL_SUSPECTED)
    assert anomaly_failcodes(flags) == (FailCode.UNKNOWN,)


def test_sentinel_normal_frame_reports_nothing(calib: Calib) -> None:
    sentinel = Sentinel(calib)
    frame = build_scene(calib, captured_at=0.0)
    flags = sentinel.poll(to_bgra_view(frame), now=0.016, captured_at=0.0, nametag_found=True)
    assert flags.bits == 0
    assert anomaly_failcodes(flags) == ()
