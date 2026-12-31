"""标定加载器测试：严格校验、跨字段自洽、hash 一致性。

这些用例故意**构造非法配置**：任何"静默兜底"都会让这里失败。
"""

from __future__ import annotations

import copy
import json

import pytest

from perception.calib.loader import (
    DEFAULT_CALIB_PATH,
    SCHEMA_VERSION,
    BuffsCfg,
    Calib,
    CalibError,
    compute_hash,
    load_calib,
    parse_calib,
)


def _raw() -> dict:
    return json.loads(DEFAULT_CALIB_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def calib() -> Calib:
    return load_calib()


def test_default_calib_loads(calib: Calib) -> None:
    assert calib.schema_version == SCHEMA_VERSION
    assert calib.profile_id == "win10_1280x720_100pct_default"
    assert (calib.capture.client_w, calib.capture.client_h) == (1280, 720)
    assert calib.roi.hp_bar.fill_dir == "ltr"
    assert calib.roi.buff_bar.slot.count == 10
    assert calib.minimap.mode == "scrolling"
    assert calib.model.backend_preference == ("openvino", "dml", "cpu")
    # 阈值必须是"物理量"而不是魔法数字：抽查几个关键值的单位口径
    assert calib.thresholds.fast_budget_ms <= 4.0
    assert calib.thresholds.stale_mobs_ms <= calib.thresholds.stale_mobs_hard_ms


def test_calib_hash_matches_canonical_json(calib: Calib) -> None:
    raw = _raw()
    assert calib.hash == compute_hash(raw)
    assert calib.hash.startswith("sha256:") and len(calib.hash) == len("sha256:") + 64


def test_hash_ignores_key_order() -> None:
    raw = _raw()
    reordered = {key: raw[key] for key in reversed(list(raw))}
    assert compute_hash(raw) == compute_hash(reordered)


def test_unknown_field_rejected() -> None:
    raw = _raw()
    raw["roi"]["hp_bar"]["fill_dri"] = "ltr"  # 故意拼错
    with pytest.raises(CalibError, match="未知字段"):
        parse_calib(raw, verify_hash=False)


def test_missing_field_rejected() -> None:
    raw = _raw()
    del raw["thresholds"]["det_conf"]
    with pytest.raises(CalibError, match="缺少必需字段"):
        parse_calib(raw, verify_hash=False)


def test_unknown_top_level_field_rejected() -> None:
    raw = _raw()
    raw["extra_section"] = {}
    with pytest.raises(CalibError, match="未知字段"):
        parse_calib(raw, verify_hash=False)


def test_hash_mismatch_rejected() -> None:
    raw = _raw()
    raw["thresholds"]["det_conf"] = 0.99  # 改了值但没重算 hash
    with pytest.raises(CalibError, match="hash 不符"):
        parse_calib(raw)


def test_schema_version_checked() -> None:
    raw = _raw()
    raw["schema_version"] = "perception.calib/99"
    with pytest.raises(CalibError, match="schema_version"):
        parse_calib(raw, verify_hash=False)


def test_hsv_range_order_rejected() -> None:
    raw = copy.deepcopy(_raw())
    raw["hsv"]["hp"]["ranges"][0] = [10, 4, 120, 255, 90, 255]  # h_min > h_max
    with pytest.raises(CalibError, match="h_min"):
        parse_calib(raw, verify_hash=False)


def test_buff_slot_overflow_rejected() -> None:
    raw = copy.deepcopy(_raw())
    raw["roi"]["buff_bar"]["slot"]["count"] = 11  # 11 × 36 > 372
    with pytest.raises(CalibError, match="count×pitch"):
        parse_calib(raw, verify_hash=False)


def test_roi_outside_client_rejected() -> None:
    raw = copy.deepcopy(_raw())
    raw["roi"]["hp_bar"]["w"] = 4000
    with pytest.raises(CalibError, match="超出客户区"):
        parse_calib(raw, verify_hash=False)


def test_ui_mask_outside_client_rejected() -> None:
    raw = copy.deepcopy(_raw())
    raw["ui_mask"][0]["h"] = 5000
    with pytest.raises(CalibError, match="超出客户区"):
        parse_calib(raw, verify_hash=False)


def test_model_input_size_must_align_32() -> None:
    raw = copy.deepcopy(_raw())
    raw["model"]["input_size"] = [641, 352]
    with pytest.raises(CalibError, match="32"):
        parse_calib(raw, verify_hash=False)


def test_threshold_must_be_finite() -> None:
    raw = copy.deepcopy(_raw())
    raw["thresholds"]["cam_conf_min"] = 2.0  # 比例越界
    with pytest.raises(CalibError, match="cam_conf_min"):
        parse_calib(raw, verify_hash=False)


def test_missing_calib_file_reports_error() -> None:
    with pytest.raises(CalibError, match="不存在"):
        load_calib(DEFAULT_CALIB_PATH.parent / "no_such_calib.json")


# ---------------------------------------------------------------------- M2 新增字段


def test_model_inference_fields_are_explicit(calib: Calib) -> None:
    """推理参数必须来自标定，不允许代码里出现隐形默认值。"""
    model = calib.model
    assert model.intra_op_threads >= 1
    assert 0 <= model.pad_value <= 255
    assert model.channel_order in ("bgr", "rgb")
    assert model.output_layout in ("auto", "nc_major", "n_major")
    assert calib.thresholds.det_min_box_px >= 1


def test_buffs_config_port_can_be_empty(calib: Calib) -> None:
    """没有素材是合法状态：只登记配置口，绝不编造模板路径。"""
    assert isinstance(calib.buffs, BuffsCfg)
    assert dict(calib.buffs.templates) == {}
    assert calib.buffs.empty_template == ""


def test_channel_order_typo_rejected() -> None:
    raw = copy.deepcopy(_raw())
    raw["model"]["channel_order"] = "rbg"
    with pytest.raises(CalibError, match="channel_order"):
        parse_calib(raw, verify_hash=False)


def test_output_layout_typo_rejected() -> None:
    raw = copy.deepcopy(_raw())
    raw["model"]["output_layout"] = "nchw"
    with pytest.raises(CalibError, match="output_layout"):
        parse_calib(raw, verify_hash=False)


def test_buffs_templates_must_be_mapping() -> None:
    raw = copy.deepcopy(_raw())
    raw["buffs"]["templates"] = ["snail.png"]
    with pytest.raises(CalibError, match="templates"):
        parse_calib(raw, verify_hash=False)


def test_det_min_box_px_must_be_positive() -> None:
    raw = copy.deepcopy(_raw())
    raw["thresholds"]["det_min_box_px"] = 0
    with pytest.raises(CalibError, match="det_min_box_px"):
        parse_calib(raw, verify_hash=False)


def test_buffs_section_is_required() -> None:
    raw = copy.deepcopy(_raw())
    del raw["buffs"]
    with pytest.raises(CalibError, match="缺少必需字段"):
        parse_calib(raw, verify_hash=False)
