"""真实素材标定的**回归护栏**（WingsMS 私服 1280×720 客户区）。

这些用例不依赖 ``data/samples/``（真机截图不入库），而是把"从真截图量出来的结论"
钉成可回归的断言：

1. 标定几何必须自洽（血蓝条不进小地图、名字标签 ROI 不压小地图、死亡弹窗不在 UI 掩膜里）；
2. 死亡弹窗模板必须真实存在且尺寸与 ``anomaly.death_modal`` 一致——缺文件时哨兵会静默
   退回灰屏通路（真机已证明会漏报），所以**必须让它在 CI 里炸**；
3. 哨兵用模板能在"贴了弹窗的帧"上出 ``DEATH_SUSPECT``，在日常帧上不出；
4. 模板缺失时哨兵不得抛异常，也不得假装识别。

数据来源与实测数字见 ``docs/PERCEPTION_DESIGN.md`` §15。
"""

from __future__ import annotations

import dataclasses

import cv2
import numpy as np
import pytest

from core.failcodes import FailCode
from perception.calib.loader import Calib, load_calib, resolve_asset
from perception.fast.sentinel import Sentinel, anomaly_failcodes
from perception.frame import to_bgra_view
from perception.snapshot import AnomalyKind
from perception.synth import blank_scene, build_scene, make_frame


@pytest.fixture(scope="module")
def calib() -> Calib:
    return load_calib()


def _read_template(calib: Calib) -> np.ndarray:
    cfg = calib.roi.anomaly.death_template
    assert cfg is not None, "真机标定必须带死亡弹窗模板"
    path = resolve_asset(cfg.path)
    assert path.is_file(), f"死亡弹窗模板缺失: {path}"
    image = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_COLOR)
    assert image is not None, f"死亡弹窗模板无法解码: {path}"
    return image


# ---------------------------------------------------------------------- 几何自洽


def test_bar_rois_do_not_overlap_minimap(calib: Calib) -> None:
    """血蓝条在底部 HUD，小地图在左上；两者重叠说明标定串了物。"""
    mm = calib.roi.minimap
    for name in ("hp_bar", "mp_bar"):
        roi = getattr(calib.roi, name)
        assert roi.x >= mm.x + mm.w or roi.y >= mm.y + mm.h, f"{name} 与小地图重叠"


def test_bars_share_geometry(calib: Calib) -> None:
    """同一套 HUD 皮肤下血/蓝条等宽等高、同高、左对齐血条在左（对称布局）。"""
    hp, mp = calib.roi.hp_bar, calib.roi.mp_bar
    assert (hp.w, hp.h) == (mp.w, mp.h)
    assert hp.y == mp.y
    assert hp.x < mp.x
    assert hp.fill_dir == mp.fill_dir == "ltr"


def test_name_tag_roi_covers_player_band(calib: Calib) -> None:
    """名字标签跟着角色走：ROI 必须覆盖水平中心、落在中下部的角色活动带内。

    真机两帧实测标签在 y=442~544（角色站高处/低处各一次），因此 ROI 不能只卡屏幕中线
    y=360——那会漏掉"角色在低平台"的场景（已复现：旧 ROI y≤480 在死亡样本上直接漏读）。
    """
    roi = calib.roi.name_tag
    assert roi.x <= 640 <= roi.x + roi.w
    assert roi.h >= 150
    assert roi.y >= 300 and roi.y + roi.h <= 660
    assert roi.center_priority is True


def test_death_modal_is_not_inside_ui_mask(calib: Calib) -> None:
    """死亡弹窗是**瞬态覆盖层**，一旦被算进常驻 UI 掩膜就永远报不出来。"""
    modal = calib.roi.anomaly.death_modal
    for item in calib.ui_mask:
        rect = item.rect
        overlap = not (
            rect.x + rect.w <= modal.x
            or modal.x + modal.w <= rect.x
            or rect.y + rect.h <= modal.y
            or modal.y + modal.h <= rect.y
        )
        assert not overlap, f"ui_mask[{item.reason}] 与死亡弹窗 ROI 重叠"


def test_minimap_uses_manual_border_on_fixed_ui(calib: Calib) -> None:
    """真机标定用 manual：ROI 直接是小地图内容区（避开 18% 高度的静态标题栏）。"""
    assert calib.roi.minimap.border.mode == "manual"
    assert calib.roi.minimap.border.tol <= 8


def test_budget_table_fits_measured_costs(calib: Calib) -> None:
    """预算按本机实测回填后仍须满足 §6.2 的分项/总和关系。"""
    th = calib.thresholds
    per_frame = (
        th.budget_hpms_ms * 2
        + th.budget_minimap_ms
        + th.budget_nametag_ms
        + th.budget_terrain_ms / 2
        + th.budget_sentinel_ms / th.sentinel_period_frames
    )
    assert per_frame <= th.fast_budget_ms
    assert th.budget_nametag_ms > th.budget_minimap_ms  # 名字标签 ROI 最大，实测最贵


# ---------------------------------------------------------------------- 死亡弹窗模板


def test_death_template_matches_modal_roi(calib: Calib) -> None:
    modal = calib.roi.anomaly.death_modal
    template = _read_template(calib)
    assert template.shape[:2] == (modal.h, modal.w), "模板尺寸必须与 death_modal ROI 一致（1:1 截取）"
    cfg = calib.roi.anomaly.death_template
    assert cfg is not None and 0.5 <= cfg.match_min <= 1.0
    assert 0 <= cfg.search_pad <= 16


def test_sentinel_detects_death_modal_template(calib: Calib) -> None:
    """把模板贴回标定 ROI ⇒ 连续两帧后上报 DEATH_SUSPECT（对应真机 death=1.00）。"""
    modal = calib.roi.anomaly.death_modal
    image = blank_scene(calib.capture.client_w, calib.capture.client_h)
    image[modal.y : modal.y + modal.h, modal.x : modal.x + modal.w] = _read_template(calib)
    view = to_bgra_view(make_frame(image, captured_at=0.0))
    sentinel = Sentinel(calib)
    assert sentinel.death_template_ready is True

    first = sentinel.poll(view, now=0.0, captured_at=0.0, nametag_found=True)
    assert not first.has(AnomalyKind.DEATH_SUSPECT), "单帧不报（death_confirm_frames=2）"
    second = sentinel.poll(view, now=0.1, captured_at=0.1, nametag_found=True)
    assert second.has(AnomalyKind.DEATH_SUSPECT)
    assert second.conf["death_suspect"] >= calib.roi.anomaly.death_template.match_min
    assert FailCode.HP_EMPTY_ALERT in anomaly_failcodes(second)


def test_sentinel_ignores_template_on_normal_scene(calib: Calib) -> None:
    """日常帧（合成场景）不得因模板通路误报死亡——对应真机 live=0.07 << 0.75。"""
    sentinel = Sentinel(calib)
    frame = build_scene(calib, captured_at=0.0)
    view = to_bgra_view(frame)
    for index in range(3):
        flags = sentinel.poll(view, now=index * 0.1, captured_at=index * 0.1, nametag_found=True)
        assert not flags.has(AnomalyKind.DEATH_SUSPECT)


def test_sentinel_without_template_falls_back_to_gray_rule(calib: Calib) -> None:
    """模板缺失：不抛异常、不假装识别，死亡判据只剩灰屏通路。"""
    anomaly = dataclasses.replace(calib.roi.anomaly, death_template=None)
    no_tpl = dataclasses.replace(calib, roi=dataclasses.replace(calib.roi, anomaly=anomaly))
    sentinel = Sentinel(no_tpl)
    assert sentinel.death_template_ready is False

    modal = calib.roi.anomaly.death_modal
    image = blank_scene(calib.capture.client_w, calib.capture.client_h)
    image[modal.y : modal.y + modal.h, modal.x : modal.x + modal.w] = _read_template(calib)
    view = to_bgra_view(make_frame(image, captured_at=0.0))
    for index in range(3):
        flags = sentinel.poll(view, now=index * 0.1, captured_at=index * 0.1, nametag_found=True)
        assert not flags.has(AnomalyKind.DEATH_SUSPECT)


def test_sentinel_missing_template_file_degrades_silently(calib: Calib) -> None:
    """路径指向不存在的文件：``death_template_ready`` 必须是 False（不编造模板）。"""
    cfg = calib.roi.anomaly.death_template
    assert cfg is not None
    broken = dataclasses.replace(cfg, path="perception/calib/templates/__no_such_template__.png")
    anomaly = dataclasses.replace(calib.roi.anomaly, death_template=broken)
    sentinel = Sentinel(dataclasses.replace(calib, roi=dataclasses.replace(calib.roi, anomaly=anomaly)))
    assert sentinel.death_template_ready is False
