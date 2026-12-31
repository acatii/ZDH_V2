"""M2 只读遥测字段自检：当前边 / 决策状态 / 精力剩余 / 参数账单一行文本。

验收口径（与本轮任务书一致）：

- 字段缺失 → ``None``（不编造默认值），且 ``None`` 原样透传；
- 更高版本 → 拒绝并提示升级；未知字段 → 忽略；
- ``ledger_line`` 必须与 ``SkillParamLedger.format_one_line()`` 逐字一致（本层不重新格式化）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.contracts import SkillParamLedger
from ui.overlay.recording import dump_recording, load_recording
from ui.protocol.snapshot_codec import (
    SUMMARY_SCHEMA_VERSION,
    CurrentEdge,
    DecisionState,
    MobMark,
    SummaryDecodeError,
    WorldSnapshotSummary,
    from_world_snapshot,
    summary_from_dict,
    summary_to_dict,
)
from ui.protocol.telemetry import PAYLOAD_VERSION, TelemetryError, decode_payload, encode_payload


def _base(**overrides: object) -> WorldSnapshotSummary:
    base: dict[str, object] = {
        "snapshot_seq": 3,
        "captured_at": 1.0,
        "map_id": "map_0",
        "window_focused": True,
        "user_yielded": False,
        "world_x": 120.0,
        "world_y": 540.0,
        "vx": 0.0,
        "vy": 0.0,
        "cam_x": 0.0,
        "cam_y": 0.0,
        "platform_id": 2,
        "loc_source": "fused",
        "confidence": 0.9,
    }
    base.update(overrides)
    return WorldSnapshotSummary(**base)  # type: ignore[arg-type]


def _ledger() -> SkillParamLedger:
    return SkillParamLedger(
        skill_id="double_jump",
        physics_signature="phys-A",
        geom_key="g-1",
        physics_base={"jump_speed": 1.25},
        global_prior={"hold_ms": 80.0},
        skill_lib_residual={"hold_ms": -4.0},
        final_params={"hold_ms": 76.0, "jump_speed": 1.25},
        applied_sources=("physics", "global_prior"),
        skipped_reasons=("skill_lib: low_samples",),
    )


# --------------------------------------------------------------------------------------
# 字段形状与校验
# --------------------------------------------------------------------------------------


def test_new_fields_default_to_none_without_fabrication() -> None:
    summary = _base()
    assert summary.current_edge is None
    assert summary.decision is None
    assert summary.energy_remaining_sec is None
    assert summary.ledger_line is None


def test_current_edge_requires_edge_id() -> None:
    with pytest.raises(SummaryDecodeError, match="edge_id"):
        CurrentEdge(edge_id="")


@pytest.mark.parametrize("platform", [True, 1.5, "3"])
def test_current_edge_rejects_bool_or_non_int_platform(platform: object) -> None:
    with pytest.raises(SummaryDecodeError, match="dst_platform"):
        CurrentEdge(edge_id="e1", dst_platform=platform)  # type: ignore[arg-type]


def test_decision_rejects_negative_ttl() -> None:
    with pytest.raises(SummaryDecodeError, match="不得为负"):
        DecisionState(state_tag="running", blacklist_ttl_remaining_sec=-0.5)


@pytest.mark.parametrize("value", [-1.0, float("nan"), float("inf")])
def test_energy_remaining_must_be_finite_non_negative(value: float) -> None:
    with pytest.raises(SummaryDecodeError):
        _base(energy_remaining_sec=value)


def test_empty_ledger_line_is_rejected() -> None:
    with pytest.raises(SummaryDecodeError, match="ledger_line"):
        _base(ledger_line="")


def test_wrong_block_type_is_rejected() -> None:
    with pytest.raises(SummaryDecodeError, match="current_edge"):
        _base(current_edge={"edge_id": "e1"})


# --------------------------------------------------------------------------------------
# 编解码：缺失/None 保真、版本与未知字段
# --------------------------------------------------------------------------------------


def test_roundtrip_preserves_all_m2_fields() -> None:
    summary = _base(
        current_edge=CurrentEdge(
            edge_id="e-42", dst_platform=7, src_platform=2, kind="jump_up", geom_key="g-9"
        ),
        decision=DecisionState(
            state_tag="run/camp", blacklist_target="e-13", blacklist_ttl_remaining_sec=37.5
        ),
        energy_remaining_sec=6120.0,
        ledger_line=_ledger().format_one_line(),
    )
    decoded = summary_from_dict(summary_to_dict(summary))
    assert decoded == summary
    assert decoded.current_edge is not None and decoded.current_edge.dst_platform == 7
    assert decoded.decision is not None and decoded.decision.blacklist_ttl_remaining_sec == 37.5


def test_ledger_line_matches_format_one_line_verbatim() -> None:
    ledger = _ledger()
    summary = _base(ledger_line=ledger.format_one_line())
    decoded = summary_from_dict(json.loads(json.dumps(summary_to_dict(summary))))
    assert decoded.ledger_line == ledger.format_one_line(), "本层不得重新格式化账单"


def test_v1_data_without_new_fields_decodes_to_none() -> None:
    payload = summary_to_dict(_base())
    for key in ("current_edge", "decision", "energy_remaining_sec", "ledger_line"):
        payload.pop(key)
    payload["schema_version"] = 1
    decoded = summary_from_dict(payload)
    assert decoded.current_edge is None and decoded.decision is None
    assert decoded.energy_remaining_sec is None and decoded.ledger_line is None


def test_higher_schema_version_is_rejected_with_upgrade_hint() -> None:
    payload = summary_to_dict(_base())
    payload["schema_version"] = SUMMARY_SCHEMA_VERSION + 1
    with pytest.raises(SummaryDecodeError, match="升级客户端"):
        summary_from_dict(payload)


def test_unknown_fields_are_ignored() -> None:
    payload = summary_to_dict(_base())
    payload["future_block"] = {"whatever": 1}
    payload["decision"] = {"state_tag": "rest", "future_flag": True}
    decoded = summary_from_dict(payload)
    assert decoded.decision is not None and decoded.decision.state_tag == "rest"


def test_current_edge_block_without_edge_id_is_rejected() -> None:
    payload = summary_to_dict(_base())
    payload["current_edge"] = {"dst_platform": 7}
    with pytest.raises(SummaryDecodeError, match="edge_id"):
        summary_from_dict(payload)


def test_nulls_in_wire_format_stay_null() -> None:
    payload = summary_to_dict(_base())
    assert payload["current_edge"] is None and payload["decision"] is None
    assert payload["ledger_line"] is None


# --------------------------------------------------------------------------------------
# 遥测负载与录制链路
# --------------------------------------------------------------------------------------


def test_payload_version_bumped_and_old_envelope_rejected() -> None:
    assert PAYLOAD_VERSION == 2
    summary = _base(ledger_line=_ledger().format_one_line())
    assert decode_payload(encode_payload(summary)) == summary

    stale = json.dumps({"payload_version": 1, "summary": summary_to_dict(summary)}).encode("utf-8")
    with pytest.raises(TelemetryError, match="版本"):
        decode_payload(stale)


def test_recording_roundtrip_keeps_m2_fields(tmp_path: Path) -> None:
    summary = _base(
        current_edge=CurrentEdge(edge_id="e-7", dst_platform=4),
        decision=DecisionState(state_tag="rest", blacklist_ttl_remaining_sec=0.0),
        energy_remaining_sec=15.0,
        ledger_line=_ledger().format_one_line(),
        mobs=(MobMark(1, None, None, -1, "slime", 0.2, 1.0),),
    )
    path = dump_recording(tmp_path / "m2.jsonl", (summary,))
    loaded = load_recording(path)
    assert loaded[0] == summary
    assert loaded[0].decision is not None
    assert loaded[0].decision.blacklist_ttl_remaining_sec == 0.0, "0 是合法值，不能被当成 None"


# --------------------------------------------------------------------------------------
# 契约适配入口
# --------------------------------------------------------------------------------------


def _world_snapshot() -> object:
    from core.contracts import LocSource, MobEntity, WorldSnapshot, WorldState

    return WorldSnapshot(
        snapshot_seq=9,
        captured_at=2.0,
        map_id="m",
        window_focused=True,
        user_yielded=False,
        world=WorldState(
            world_x=10.0,
            world_y=20.0,
            vx=0.0,
            vy=0.0,
            cam_x=0.0,
            cam_y=0.0,
            platform_id=1,
            loc_source=LocSource.FUSED,
            vr_clamped_x=None,
            vr_clamped_y=None,
            bounds_valid=True,
            probe_y_disagreement=0.0,
            teleport_expected=False,
            confidence=0.8,
        ),
        mobs=(MobEntity(mob_id=1, x=None, y=None, platform_id=1, cls="slime", conf=0.3, detected_at=1.0),),
    )


def test_from_world_snapshot_carries_m2_extras_and_keeps_none() -> None:
    snapshot = _world_snapshot()
    detailed = from_world_snapshot(
        snapshot,  # type: ignore[arg-type]
        current_edge=CurrentEdge(edge_id="e-1", dst_platform=3),
        decision=DecisionState(state_tag="run/patrol"),
        energy_remaining_sec=100.0,
        ledger_line="ledger skill=x",
    )
    assert detailed.current_edge is not None and detailed.current_edge.edge_id == "e-1"
    assert detailed.ledger_line == "ledger skill=x"

    plain = from_world_snapshot(snapshot)  # type: ignore[arg-type]
    assert plain.current_edge is None and plain.decision is None
    assert plain.energy_remaining_sec is None and plain.ledger_line is None
    assert plain.mobs[0].x is None and plain.mobs[0].y is None, "None 必须原样保留"
