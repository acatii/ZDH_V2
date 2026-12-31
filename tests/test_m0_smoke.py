"""M0 冒烟测试：契约不可变/字段完整性、参数账单、脏标记、单槽、失效码、物理底座、几何桶。

与 ``tests/test_m0_contracts.py`` 的分工：
- ``test_m0_contracts.py`` 验证“数值算得对”（标定值、缩放、桶格式样例）；
- 本文件验证“骨架不会塌”：契约字段快照、全字段写入必抛异常、格式冻结、
  单槽语义、失效码兜底、物理真相源计数、桶键隔离。

本模块零 IO（只读 ``config/physics_profile.json`` 做真相源校验）、不开线程、不写盘。
字段快照断言是**故意的门禁**：改契约字段必须同时改本文件 + ``SCHEMA_VERSION`` + 架构文档。
"""

from __future__ import annotations

import dataclasses
import json
import math
from pathlib import Path
from typing import Callable

import pytest

from config import physics_resolver
from config.physics_resolver import (
    PROFILE_SCHEMA_VERSION,
    SOURCE_CALIBRATED,
    SOURCE_FALLBACK,
    SOURCE_UI,
    SOURCE_UNCALIBRATED,
    load_profile,
    resolve_percent,
    resolve_physics,
)
from core import contracts as C
from core.contracts import (
    SCHEMA_VERSION,
    EdgeKind,
    HoldMode,
    RestState,
    SkillKind,
    SkillParamLedger,
    TriggerSource,
)
from core.failcodes import FailCode, FailCodeAggregator
from core.slots import LatestSlot
from memory.geom_bucket import (
    ACTION_CLIMB_UP,
    ACTION_JUMP_ACROSS,
    ACTION_JUMP_UP,
    EDGE_LABELS,
    GRID_H_PX,
    GRID_V_PX,
    beta_smooth_rate,
    classify_climb_edge,
    make_bucket_key,
    make_geom_key,
    px_bucket,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PROFILE_PATH = REPO_ROOT / "config" / "physics_profile.json"

# 架构文档 §11 登记的 7 项实测字段（唯一真相源口径）。
MEASURED_FIELDS: dict[str, float] = {
    "max_speed": 125.0,
    "push_accel": 1400.0,
    "drag_accel": 800.0,
    "jump_speed": 555.0,
    "gravity": 2000.0,
    "climb_speed": 110.0,
    "obs_lag": 0.03333333333333333,
}

# 架构文档 §11 明确“未标定、禁止填猜测值”的字段。
UNCALIBRATED_FIELDS: tuple[str, ...] = (
    "teleport_dist",
    "air_control_accel",
    "climb_mount_tolerance_px",
    "attack_anim_lock_sec",
    "mob_hitbox_pad_px",
    "landing_tolerance_px",
)


# --------------------------------------------------------------------------------------
# 契约字段快照：字段名 + 顺序（改契约必须改这里，形成显式门禁）
# --------------------------------------------------------------------------------------

EXPECTED_FIELDS: dict[str, tuple[str, ...]] = {
    "FramePacket": (
        "frame_seq",
        "captured_at",
        "width",
        "height",
        "is_black",
        "window_focused",
        "source_name",
    ),
    "MobEntity": ("mob_id", "x", "y", "platform_id", "cls", "conf", "detected_at"),
    "WorldState": (
        "world_x",
        "world_y",
        "vx",
        "vy",
        "cam_x",
        "cam_y",
        "platform_id",
        "loc_source",
        "vr_clamped_x",
        "vr_clamped_y",
        "bounds_valid",
        "probe_y_disagreement",
        "teleport_expected",
        "confidence",
    ),
    "MotionPrediction": ("predicted_x", "predicted_y", "vx", "vy", "confidence", "horizon_sec"),
    "WorldSnapshot": (
        "snapshot_seq",
        "captured_at",
        "map_id",
        "window_focused",
        "user_yielded",
        "world",
        "mobs",
        "mobs_age_ms",
        "hp_ratio",
        "mp_ratio",
        "energy",
        "rest_state",
        "physics_signature",
        "platform_mob_density",
        "prediction",
    ),
    "EdgeSummary": (
        "edge_id",
        "kind",
        "src_platform",
        "dst_platform",
        "geom_key",
        "dynamic_sensitivity",
        "can_drop_down",
        "timeout_sec",
    ),
    "EdgePrecondition": ("tag", "details"),
    "EdgeSpec": (
        "edge_id",
        "kind",
        "src_platform",
        "dst_platform",
        "takeoff_window",
        "precondition",
        "expected_airtime_sec",
        "landing_range",
        "timeout_sec",
        "dynamic_sensitivity",
        "can_drop_down",
        "geom_key",
    ),
    "SafeRestSpot": ("platform_id", "x", "y", "kind"),
    "EdgeBook": (
        "map_id",
        "physics_signature",
        "summary",
        "specs",
        "safe_rest_spots",
        "built_at",
        "schema_version",
    ),
    "SkillKeySpec": (
        "key",
        "kind",
        "hold_mode",
        "hold_ms_range",
        "release_grace_ms",
        "direction",
        "range_min_max",
        "combo_steps",
        "jump_attack_prob",
        "requires_mob",
        "mp_cost",
        "cd_ms",
    ),
    "SkillParamLedger": (
        "skill_id",
        "physics_signature",
        "geom_key",
        "physics_base",
        "global_prior",
        "skill_lib_residual",
        "final_params",
        "applied_sources",
        "skipped_reasons",
    ),
    "SkillRequest": (
        "request_id",
        "skill_id",
        "spec",
        "issued_at",
        "target_x",
        "target_mob_ids",
        "deadline_at",
        "reason",
    ),
    "SkillOutcome": (
        "request_id",
        "skill_id",
        "reason_code",
        "finished_at",
        "timed_out",
        "externally_interrupted",
        "success",
        "resume_hint",
    ),
    "KeyPulse": ("key", "delay_ms", "hold_ms"),
    "ShellCommand": (
        "cmd_id",
        "priority",
        "desired_holds",
        "pulses",
        "hold_exempt_keys",
        "charge_keys",
        "max_hold_guard_ms",
        "release_all",
        "trigger_source",
        "raw_pin_level",
        "issued_at",
    ),
    "ShellFeedback": (
        "cmd_id",
        "received_at",
        "acked",
        "applied_holds",
        "released_keys",
        "trigger_source",
        "raw_pin_level",
        "watchdog_expired",
        "ack_latency_ms",
    ),
    "ReplayRecord": (
        "schema_version",
        "session_id",
        "snapshot_seq",
        "captured_at",
        "map_id",
        "physics_signature",
        "geom_key",
        "dirty",
        "dirty_reasons",
        "energy",
        "rest_state",
        "external_interference",
        "rng_seed",
        "state_tag",
        "active_edge_id",
    ),
    "StepOutput": ("ideal_cmd", "ledger", "active_edge_id", "state_tag"),
}


# --------------------------------------------------------------------------------------
# 每份契约的最小合法构造（用于全字段写入拒绝测试）
# --------------------------------------------------------------------------------------


def _world_state() -> C.WorldState:
    return C.WorldState(
        world_x=100.0,
        world_y=200.0,
        vx=0.0,
        vy=0.0,
        cam_x=0.0,
        cam_y=0.0,
        platform_id=1,
        loc_source=C.LocSource.FUSED,
        vr_clamped_x=None,
        vr_clamped_y=None,
        bounds_valid=True,
        probe_y_disagreement=0.0,
        teleport_expected=False,
        confidence=0.9,
    )


def _edge_spec() -> C.EdgeSpec:
    return C.EdgeSpec(
        edge_id="e1",
        kind=EdgeKind.JUMP_UP,
        src_platform=1,
        dst_platform=2,
        takeoff_window=(0.0, 0.05),
        precondition=C.EdgePrecondition(tag="mp_ok"),
        expected_airtime_sec=0.5,
        landing_range=(-8.0, 8.0),
        timeout_sec=1.2,
        dynamic_sensitivity=0.3,
        can_drop_down=True,
        geom_key="jump_up|dx=128|dy=-64",
    )


def _skill_spec() -> C.SkillKeySpec:
    return C.SkillKeySpec(
        key="a",
        kind=SkillKind.SINGLE,
        hold_mode=HoldMode.TAP,
        hold_ms_range=(30, 60),
        release_grace_ms=10,
        direction="right",
        range_min_max=(0.0, 240.0),
        combo_steps=1,
        jump_attack_prob=0.0,
        requires_mob=True,
        mp_cost=10.0,
        cd_ms=600,
    )


def _ledger() -> SkillParamLedger:
    return SkillParamLedger(
        skill_id="fire",
        physics_signature="abcdef0123",
        geom_key="jump_up|dx=128|dy=0",
        physics_base={"hold_ms": 100.0},
        final_params={"hold_ms": 110.0},
    )


def _shell_command() -> C.ShellCommand:
    return C.ShellCommand(
        cmd_id=7,
        priority=10,
        desired_holds=("a",),
        pulses=(C.KeyPulse(key="b", delay_ms=0, hold_ms=30),),
        hold_exempt_keys=(),
        max_hold_guard_ms=300,
        release_all=False,
        trigger_source=TriggerSource.SW_CMD,
        raw_pin_level=0,
        issued_at=12.5,
    )


def _replay_record() -> C.ReplayRecord:
    return C.ReplayRecord(
        schema_version=SCHEMA_VERSION,
        session_id="s1",
        snapshot_seq=1,
        captured_at=1.0,
        map_id="map_0",
        physics_signature="abcdef0123",
        geom_key="jump_up|dx=128|dy=0",
        dirty=False,
        dirty_reasons=(),
        energy=0.8,
        rest_state=RestState.ACTIVE,
        external_interference=False,
        rng_seed=1234,
    )


SAMPLE_FACTORIES: dict[str, Callable[[], object]] = {
    "FramePacket": lambda: C.FramePacket(
        frame_seq=1,
        captured_at=1.0,
        width=1920,
        height=1080,
        is_black=False,
        window_focused=True,
        source_name="dxgi",
    ),
    "MobEntity": lambda: C.MobEntity(
        mob_id=1, x=10.0, y=20.0, platform_id=1, cls="snail", conf=0.9, detected_at=1.0
    ),
    "WorldState": _world_state,
    "MotionPrediction": lambda: C.MotionPrediction(
        predicted_x=1.0, predicted_y=2.0, vx=0.0, vy=0.0, confidence=0.5
    ),
    "WorldSnapshot": lambda: C.WorldSnapshot(
        snapshot_seq=1,
        captured_at=1.0,
        map_id="map_0",
        window_focused=True,
        user_yielded=False,
        world=_world_state(),
        mobs=(C.MobEntity(1, 10.0, 20.0, 1, "snail", 0.9, 1.0),),
        platform_mob_density={1: 1.0},
    ),
    "EdgeSummary": lambda: C.EdgeSummary(
        edge_id="e1",
        kind=EdgeKind.JUMP_UP,
        src_platform=1,
        dst_platform=2,
        geom_key="jump_up|dx=128|dy=-64",
        dynamic_sensitivity=0.3,
        can_drop_down=True,
        timeout_sec=1.2,
    ),
    "EdgePrecondition": lambda: C.EdgePrecondition(tag="mp_ok"),
    "EdgeSpec": _edge_spec,
    "SafeRestSpot": lambda: C.SafeRestSpot(platform_id=1, x=0.0, y=0.0),
    "EdgeBook": lambda: C.EdgeBook(
        map_id="map_0",
        physics_signature="abcdef0123",
        summary=(),
        specs={"e1": _edge_spec()},
        safe_rest_spots=(C.SafeRestSpot(1, 0.0, 0.0),),
    ),
    "SkillKeySpec": _skill_spec,
    "SkillParamLedger": _ledger,
    "SkillRequest": lambda: C.SkillRequest(
        request_id=1, skill_id="fire", spec=_skill_spec(), issued_at=1.0
    ),
    "SkillOutcome": lambda: C.SkillOutcome(
        request_id=1, skill_id="fire", reason_code=C.SkillExitReason.COMPLETED, finished_at=2.0
    ),
    "KeyPulse": lambda: C.KeyPulse(key="a"),
    "ShellCommand": _shell_command,
    "ShellFeedback": lambda: C.ShellFeedback(
        cmd_id=7, received_at=1.0, acked=True, applied_holds=("a",)
    ),
    "ReplayRecord": _replay_record,
    "StepOutput": lambda: C.StepOutput(
        ideal_cmd=_shell_command(), ledger=_ledger(), active_edge_id="e1", state_tag="walk"
    ),
}


def _public_contracts() -> dict[str, type]:
    """``core.contracts.__all__`` 里所有 dataclass（新增契约自动纳入门禁）。"""
    return {
        name: obj
        for name in C.__all__
        if isinstance(obj := getattr(C, name), type) and dataclasses.is_dataclass(obj)
    }


# --------------------------------------------------------------------------------------
# 1. 契约：注册完整性 / 字段快照 / 不可变
# --------------------------------------------------------------------------------------


def test_all_public_names_exist_and_are_unique() -> None:
    assert len(C.__all__) == len(set(C.__all__)), "__all__ 存在重复项"
    for name in C.__all__:
        assert hasattr(C, name), f"__all__ 声明了不存在的名字: {name}"


def test_contract_registry_matches_expectation() -> None:
    """契约清单与测试登记表必须逐一对齐：漏登记=漏测试。"""
    assert set(_public_contracts()) == set(EXPECTED_FIELDS), (
        "契约增删必须同步 tests/test_m0_smoke.py 的 EXPECTED_FIELDS 与 SCHEMA_VERSION"
    )
    assert set(SAMPLE_FACTORIES) == set(EXPECTED_FIELDS), "每个契约都必须有最小合法构造"


@pytest.mark.parametrize("name", sorted(EXPECTED_FIELDS))
def test_contract_field_snapshot(name: str) -> None:
    """字段名与顺序快照：字段增删/重排必须显式改这里（回放兼容性的第一道闸）。"""
    cls = getattr(C, name)
    actual = tuple(f.name for f in dataclasses.fields(cls))
    assert actual == EXPECTED_FIELDS[name], f"{name} 字段快照变化，需同步 SCHEMA_VERSION 与架构文档"


@pytest.mark.parametrize("name", sorted(EXPECTED_FIELDS))
def test_contract_is_frozen_slots_without_dict(name: str) -> None:
    cls = getattr(C, name)
    assert cls.__dataclass_params__.frozen is True, f"{name} 必须 frozen"
    assert "__slots__" in cls.__dict__, f"{name} 必须 slots"
    sample = SAMPLE_FACTORIES[name]()
    assert not hasattr(sample, "__dict__"), f"{name} 不得带 __dict__（slots 失效）"


@pytest.mark.parametrize("name", sorted(EXPECTED_FIELDS))
def test_contract_every_field_rejects_assignment(name: str) -> None:
    """逐字段尝试写入：任何一个字段可写就说明“只读黑板”破防。"""
    sample = SAMPLE_FACTORIES[name]()
    for f in dataclasses.fields(sample):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(sample, f.name, None)
    with pytest.raises((dataclasses.FrozenInstanceError, AttributeError)):
        setattr(sample, "not_a_contract_field", 1)


def test_frozen_error_is_not_silent_for_nested_contract() -> None:
    """嵌套引用也必须不可变（冻结要传到底，不能只冻结外层）。"""
    book = SAMPLE_FACTORIES["EdgeBook"]()
    spec = book.spec("e1")
    assert spec is not None
    with pytest.raises(dataclasses.FrozenInstanceError):
        spec.timeout_sec = 99.0  # type: ignore[misc]
    with pytest.raises(TypeError):
        book.specs["e2"] = _edge_spec()  # type: ignore[index]


def test_contract_tuple_fields_are_tuples_not_lists() -> None:
    """容器字段一律 tuple（列表会被下游顺手 append）。"""
    snapshot = C.WorldSnapshot(
        snapshot_seq=1,
        captured_at=1.0,
        map_id="map_0",
        window_focused=True,
        user_yielded=False,
        world=_world_state(),
        mobs=[C.MobEntity(1, 0.0, 0.0, 1, "snail", 0.9, 1.0)],  # type: ignore[arg-type]
    )
    assert isinstance(snapshot.mobs, tuple)
    command = C.ShellCommand(
        cmd_id=1,
        priority=1,
        desired_holds=["a"],  # type: ignore[arg-type]
        pulses=[C.KeyPulse("b")],  # type: ignore[list-item]
        hold_exempt_keys=["a"],  # type: ignore[arg-type]
        charge_keys=["a"],  # type: ignore[arg-type]
        max_hold_guard_ms=1200,
    )
    assert isinstance(command.desired_holds, tuple)
    assert isinstance(command.pulses, tuple)
    assert isinstance(command.hold_exempt_keys, tuple)
    assert isinstance(command.charge_keys, tuple)
    record = _replay_record()
    assert isinstance(record.dirty_reasons, tuple)


# --------------------------------------------------------------------------------------
# 2. SkillKeySpec 三语义 / ShellCommand 豁免字段
# --------------------------------------------------------------------------------------


def test_hold_mode_has_exactly_three_semantics() -> None:
    assert {mode.value for mode in HoldMode} == {"tap", "hold", "charge"}


@pytest.mark.parametrize("mode", [HoldMode.TAP, HoldMode.HOLD, HoldMode.CHARGE])
def test_skill_key_spec_accepts_each_hold_mode(mode: HoldMode) -> None:
    spec = C.SkillKeySpec(
        key="a",
        kind=SkillKind.SINGLE,
        hold_mode=mode,
        hold_ms_range=(30, 60),
        release_grace_ms=10,
        direction="right",
        range_min_max=(0.0, 240.0),
        combo_steps=1,
        jump_attack_prob=0.0,
        requires_mob=True,
        mp_cost=10.0,
        cd_ms=600,
    )
    assert spec.hold_mode == mode
    lo, hi = spec.hold_ms_range
    assert lo <= hi, "hold_ms_range 必须是 (下限, 上限)"
    assert spec.release_grace_ms >= 0
    # 三语义各自的判别字段必须齐全，否则 FSM 无法分派
    assert {"key", "hold_mode", "direction", "cd_ms"} <= {f.name for f in dataclasses.fields(spec)}


def test_shell_command_default_has_no_hold_exemption() -> None:
    """默认指令不带豁免：豁免只能由 charge 语义显式申请。"""
    command = C.ShellCommand(cmd_id=1, priority=0)
    assert command.hold_exempt_keys == ()
    assert command.desired_holds == ()
    assert command.pulses == ()
    assert command.max_hold_guard_ms == 0
    assert command.release_all is False
    assert command.trigger_source == TriggerSource.SW_CMD


def test_shell_command_charge_exemption_is_explicit() -> None:
    charge = C.ShellCommand(
        cmd_id=2,
        priority=10,
        desired_holds=("skill",),
        hold_exempt_keys=("skill",),
        charge_keys=("skill",),
        max_hold_guard_ms=1200,
    )
    assert charge.hold_exempt_keys == ("skill",)
    assert set(charge.hold_exempt_keys) <= set(charge.desired_holds), "豁免键必须是本指令按住的键"
    assert charge.max_hold_guard_ms > 0


def test_shell_command_release_all_is_available() -> None:
    panic = C.ShellCommand(cmd_id=3, priority=999, release_all=True)
    assert panic.release_all is True
    assert panic.desired_holds == () and panic.pulses == ()


# --------------------------------------------------------------------------------------
# 3. SkillParamLedger.format_one_line 固定格式
# --------------------------------------------------------------------------------------


def _format_sample() -> SkillParamLedger:
    return SkillParamLedger(
        skill_id="fire",
        physics_signature="abcdef0123",
        geom_key="jump_up|dx=128|dy=0",
        physics_base={"hold_ms": 100.0, "trigger_x": 16.0},
        global_prior={"hold_ms": 120.0},
        skill_lib_residual={},
        final_params={"hold_ms": 110.0, "trigger_x": 16.0},
        applied_sources=(SOURCE_CALIBRATED, "ui:speed_pct=120"),
        skipped_reasons=("skill_lib_residual:样本不足",),
    )


def test_ledger_one_line_exact_format() -> None:
    """逐字符锁定格式：改格式必须改这条断言（排障脚本/日志解析依赖它）。"""
    expected = (
        "ledger skill=fire phys=abcdef0123 geom=jump_up|dx=128|dy=0 "
        "src=实测|ui:speed_pct=120 skip=skill_lib_residual:样本不足 "
        "base=hold_ms=100.000,trigger_x=16.000 prior=hold_ms=120.000 residual=- "
        "final=hold_ms=110.000,trigger_x=16.000"
    )
    assert _format_sample().format_one_line() == expected


def test_ledger_one_line_is_single_line_and_repeatable() -> None:
    ledger = _format_sample()
    line = ledger.format_one_line()
    assert "\n" not in line and "\r" not in line
    assert line == ledger.format_one_line()


def test_ledger_one_line_ignores_mapping_order() -> None:
    a = SkillParamLedger(
        skill_id="s",
        physics_signature="sig",
        geom_key="jump_up|dx=0|dy=0",
        physics_base={"b": 2.0, "a": 1.0},
        final_params={"b": 2.0, "a": 1.0},
    )
    b = SkillParamLedger(
        skill_id="s",
        physics_signature="sig",
        geom_key="jump_up|dx=0|dy=0",
        physics_base={"a": 1.0, "b": 2.0},
        final_params={"a": 1.0, "b": 2.0},
    )
    assert a.format_one_line() == b.format_one_line()
    assert a.format_one_line().index("a=1.000") < a.format_one_line().index("b=2.000")


def test_ledger_empty_fields_render_dash() -> None:
    empty = SkillParamLedger(skill_id="s", physics_signature="sig", geom_key="g")
    line = empty.format_one_line()
    assert "src=-" in line
    assert "skip=-" in line
    assert "base=-" in line and "prior=-" in line and "residual=-" in line and "final=-" in line


def test_ledger_maps_are_read_only() -> None:
    ledger = _format_sample()
    for field_name in ("physics_base", "global_prior", "skill_lib_residual", "final_params"):
        container = getattr(ledger, field_name)
        with pytest.raises(TypeError):
            container["hold_ms"] = 1.0  # type: ignore[index]


# --------------------------------------------------------------------------------------
# 4. ReplayRecord 脏标记与指纹字段
# --------------------------------------------------------------------------------------


def test_replay_record_dirty_has_no_default() -> None:
    """``dirty`` 不许有默认值：默认 False 会把脏样本洗成干净样本。"""
    kwargs = {
        "schema_version": SCHEMA_VERSION,
        "session_id": "s1",
        "snapshot_seq": 1,
        "captured_at": 1.0,
        "map_id": "map_0",
        "physics_signature": "abcdef0123",
        "geom_key": "jump_up|dx=128|dy=0",
        "dirty_reasons": (),
        "energy": 0.8,
        "rest_state": RestState.ACTIVE,
        "external_interference": False,
        "rng_seed": 1234,
    }
    with pytest.raises(TypeError):
        C.ReplayRecord(**kwargs)  # type: ignore[arg-type]


def test_replay_record_fingerprint_fields_present() -> None:
    record = _replay_record()
    assert record.schema_version == SCHEMA_VERSION
    assert record.physics_signature and record.geom_key
    assert isinstance(record.rng_seed, int)
    assert isinstance(record.dirty, bool)
    assert isinstance(record.external_interference, bool)
    # 桶键可由记录无损拆回：M5 巩固器按 {physics_signature}|{geom_key} 分桶的前提
    bucket_key = make_bucket_key(record.physics_signature, record.geom_key)
    signature, _, geom = bucket_key.partition("|")
    assert signature == record.physics_signature
    assert geom == record.geom_key


def test_replay_record_dirty_reasons_are_auditable() -> None:
    dirty = C.ReplayRecord(
        schema_version=SCHEMA_VERSION,
        session_id="s1",
        snapshot_seq=2,
        captured_at=2.0,
        map_id="map_0",
        physics_signature="abcdef0123",
        geom_key="jump_up|dx=128|dy=0",
        dirty=True,
        dirty_reasons=(FailCode.SERIAL_DISCONNECT.value, FailCode.USER_YIELDED.value),
        energy=0.5,
        rest_state=RestState.RECOVERING,
        external_interference=True,
        rng_seed=99,
    )
    assert dirty.dirty is True
    assert dirty.external_interference is True
    assert all(reason in {code.value for code in FailCode} for reason in dirty.dirty_reasons)
    assert "SERIAL_DISCONNECT" in dirty.dirty_reasons


def test_replay_record_dirty_reasons_accepts_sequence_and_freezes() -> None:
    record = C.ReplayRecord(
        schema_version=SCHEMA_VERSION,
        session_id="s1",
        snapshot_seq=3,
        captured_at=3.0,
        map_id="map_0",
        physics_signature="abcdef0123",
        geom_key="jump_up|dx=128|dy=0",
        dirty=True,
        dirty_reasons=["a", "b"],  # type: ignore[arg-type]
        energy=0.5,
        rest_state=RestState.ACTIVE,
        external_interference=False,
        rng_seed=1,
    )
    assert record.dirty_reasons == ("a", "b")


# --------------------------------------------------------------------------------------
# 5. LatestSlot 覆盖 / 过期 / invalidate
# --------------------------------------------------------------------------------------


def test_latest_slot_overwrite_returns_previous_and_bumps_version() -> None:
    slot: LatestSlot[int] = LatestSlot("frame")
    assert slot.name == "frame"
    assert slot.get() is None
    assert slot.version == 0
    assert slot.put(1) is None
    assert slot.version == 1
    assert slot.put(2) == 1, "put 必须返回被覆盖的旧值（丢帧审计依赖它）"
    assert slot.version == 2
    assert slot.get() == 2


def test_latest_slot_read_does_not_clear() -> None:
    """读取不清空：消费者必须靠 version 判断“我读的是不是同一帧”。"""
    slot: LatestSlot[str] = LatestSlot()
    slot.put("v1")
    seen_version = slot.version
    assert slot.get() == "v1"
    assert slot.get() == "v1"
    assert slot.version == seen_version


def test_latest_slot_invalidate_makes_value_stale() -> None:
    slot: LatestSlot[str] = LatestSlot("pos")
    slot.put("v1")
    before = slot.version
    slot.invalidate()
    assert slot.get() is None, "作废后必须读不到旧值（传感器丢失场景）"
    assert slot.version > before, "作废也要推进版本，消费者才能发现数据已过期"
    assert slot.put("v2") is None, "作废后再写入不应把旧值当 previous 返回"
    assert slot.get() == "v2"


def test_latest_slot_never_queues_old_frames() -> None:
    """容量恒为 1：连续写入只保留最后一帧，绝不堆积。"""
    slot: LatestSlot[int] = LatestSlot()
    for i in range(100):
        slot.put(i)
    assert slot.get() == 99
    assert slot.version == 100


# --------------------------------------------------------------------------------------
# 6. FailCode 未知码兜底与分钟聚合
# --------------------------------------------------------------------------------------


def test_failcode_has_unknown_fallback_member() -> None:
    assert FailCode.UNKNOWN.value == "UNKNOWN"
    assert FailCode("UNKNOWN") is FailCode.UNKNOWN
    # 未知/自造字符串不会被静默转成 UNKNOWN，必须显式失败（避免告警被吞）
    with pytest.raises(ValueError):
        FailCode("NOT_A_REAL_CODE")


def test_failcode_vocabulary_is_complete_for_m0() -> None:
    expected = {
        "STUCK",
        "INPUT_UNFOCUSED",
        "USER_YIELDED",
        "DOUBLE_ZERO_MOTION",
        "BOUNDS_REJECTED",
        "PROBE_DISAGREE",
        "SENSOR_LOST",
        "LIE_DETECT",
        "HP_EMPTY_ALERT",
        "MAP_CHANGED",
        "SKILL_TIMEOUT",
        "SERIAL_DISCONNECT",
        "UNKNOWN",
    }
    assert {code.value for code in FailCode} == expected


def test_aggregator_rejects_unknown_code_type() -> None:
    """禁止自造字符串：聚合器只接受枚举。"""
    agg = FailCodeAggregator()
    with pytest.raises(TypeError):
        agg.record("STUCK", ts_sec=0.0)  # type: ignore[arg-type]


def test_aggregator_minute_boundary_and_window() -> None:
    agg = FailCodeAggregator(window_minutes=1)
    agg.record(FailCode.STUCK, ts_sec=0.0)
    agg.record(FailCode.STUCK, ts_sec=59.9)
    assert agg.last_minute_snapshot(59.9) == {FailCode.STUCK: 2}
    # 60.0 进入下一分钟：上一分钟滚出 1 分钟窗口
    assert agg.last_minute_snapshot(60.0) == {}
    assert agg.snapshot(60.0) == {}
    agg.record(FailCode.SENSOR_LOST, ts_sec=60.0)
    assert agg.snapshot(60.0) == {FailCode.SENSOR_LOST: 1}
    assert agg.total(60.0) == 1


def test_aggregator_accumulates_multiple_codes_and_counts() -> None:
    agg = FailCodeAggregator(window_minutes=5)
    agg.record(FailCode.STUCK, ts_sec=10.0, count=3)
    agg.record(FailCode.STUCK, ts_sec=20.0)
    agg.record(FailCode.PROBE_DISAGREE, ts_sec=130.0)
    snapshot = agg.snapshot(130.0)
    assert snapshot[FailCode.STUCK] == 4
    assert snapshot[FailCode.PROBE_DISAGREE] == 1
    assert agg.last_minute_snapshot(130.0) == {FailCode.PROBE_DISAGREE: 1}
    assert agg.total(130.0) == 5
    agg.reset()
    assert agg.snapshot(130.0) == {}


def test_aggregator_rejects_illegal_arguments() -> None:
    with pytest.raises(ValueError):
        FailCodeAggregator(window_minutes=0)
    agg = FailCodeAggregator()
    with pytest.raises(ValueError):
        agg.record(FailCode.STUCK, ts_sec=0.0, count=-1)
    agg.record(FailCode.STUCK, ts_sec=0.0, count=0)
    assert agg.total(0.0) == 0, "count=0 必须被忽略，不产生空桶"
    with pytest.raises(ValueError):
        agg.snapshot(float("nan"))


def test_aggregator_is_replay_deterministic() -> None:
    """同一事件序列必得同一聚合结果（时间由调用方传入，不读墙上时钟）。"""
    events = [(FailCode.STUCK, 5.0, 1), (FailCode.STUCK, 65.0, 2), (FailCode.MAP_CHANGED, 130.0, 1)]

    def run() -> dict[FailCode, int]:
        agg = FailCodeAggregator(window_minutes=3)
        for code, ts, count in events:
            agg.record(code, ts_sec=ts, count=count)
        return agg.snapshot(140.0)

    assert run() == run()


# --------------------------------------------------------------------------------------
# 7. 物理真相源：恰好 7 项实测
# --------------------------------------------------------------------------------------


def _raw_profile() -> dict:
    return json.loads(PROFILE_PATH.read_text(encoding="utf-8"))


def test_profile_json_declares_exactly_seven_measured_fields() -> None:
    payload = _raw_profile()
    assert payload["schema_version"] == PROFILE_SCHEMA_VERSION
    fields = payload["fields"]
    measured = {
        name: entry["value"] for name, entry in fields.items() if entry.get("source") == SOURCE_CALIBRATED
    }
    assert len(measured) == 7, f"实测字段必须恰好 7 项，实际 {sorted(measured)}"
    assert set(measured) == set(MEASURED_FIELDS)
    for name, expected in MEASURED_FIELDS.items():
        assert measured[name] == pytest.approx(expected), f"{name} 实测值被改动"


def test_profile_uncalibrated_fields_have_no_guessed_value() -> None:
    fields = _raw_profile()["fields"]
    uncalibrated = {
        name: entry for name, entry in fields.items() if entry.get("source") == SOURCE_UNCALIBRATED
    }
    assert set(uncalibrated) == set(UNCALIBRATED_FIELDS), "未标定项清单变化需同步文档"
    for name, entry in uncalibrated.items():
        assert entry["value"] is None, f"{name} 未标定却填了值，禁止猜测"


def test_profile_loader_agrees_with_json() -> None:
    profile = load_profile()
    assert profile.schema_version == PROFILE_SCHEMA_VERSION
    assert dict(profile.values) == pytest.approx(MEASURED_FIELDS)
    assert profile.uncalibrated == tuple(sorted(UNCALIBRATED_FIELDS))
    # 每个字段都必须声明单位，否则下游只能靠猜
    raw_fields = set(_raw_profile()["fields"])
    assert raw_fields <= set(profile.units)


def test_profile_rejects_guessed_value(tmp_path: Path) -> None:
    """真相源自身也要过校验：未标定项填了数字必须直接报错。"""
    payload = _raw_profile()
    payload["fields"]["teleport_dist"]["value"] = 120.0
    bad = tmp_path / "bad_profile.json"
    bad.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="未标定"):
        physics_resolver.load_profile(bad)


# --------------------------------------------------------------------------------------
# 8. 物理解析器：合法换算 / 非法兜底 / 指纹敏感
# --------------------------------------------------------------------------------------


def test_legal_percent_scales_only_documented_keys() -> None:
    resolved = resolve_physics(120, 90)
    assert resolved.speed_pct == 120.0 and resolved.jump_pct == 90.0
    assert resolved.values["max_speed"] == pytest.approx(MEASURED_FIELDS["max_speed"] * 1.2)
    assert resolved.values["climb_speed"] == pytest.approx(MEASURED_FIELDS["climb_speed"] * 1.2)
    assert resolved.values["jump_speed"] == pytest.approx(MEASURED_FIELDS["jump_speed"] * 0.9)
    # 工程假设：重力/阻尼/推动加速度不随 UI 百分比变化
    for key in ("gravity", "drag_accel", "push_accel", "obs_lag"):
        assert resolved.values[key] == pytest.approx(MEASURED_FIELDS[key]), f"{key} 不应被 UI 缩放"
    assert resolved.fallback_notes == ()
    assert dict(resolved.base_values) == pytest.approx(MEASURED_FIELDS)


@pytest.mark.parametrize("raw, expected", [(10, 10.0), (10.5, 10.5), (300, 300.0), ("300%", 300.0)])
def test_percent_boundaries_are_legal(raw: object, expected: float) -> None:
    resolution = resolve_percent(raw)
    assert resolution.value == pytest.approx(expected)
    assert resolution.source == SOURCE_UI
    assert resolution.fell_back is False


@pytest.mark.parametrize("raw", [None, "abc", "", True, False, float("nan"), float("inf"), 0.0, 9.9, 300.1, -5, [], {}])
def test_illegal_percent_falls_back_with_explicit_evidence(raw: object) -> None:
    resolution = resolve_percent(raw, name="speed_pct")
    assert resolution.value == 100.0
    assert resolution.source == SOURCE_FALLBACK
    assert resolution.fell_back is True
    assert "speed_pct" in resolution.reason, "回退必须写明是哪一项，便于 Dashboard 提示"


def test_illegal_percent_propagates_to_resolved_physics() -> None:
    broken = resolve_physics("oops", 100)
    assert broken.speed_pct == 100.0
    assert broken.values == pytest.approx(MEASURED_FIELDS), "回退后必须回到 100% 基线"
    assert SOURCE_FALLBACK in broken.applied_sources
    assert any("speed_pct" in note for note in broken.fallback_notes)

    both = resolve_physics("oops", "bad")
    assert len(both.fallback_notes) == 2
    assert both.values == pytest.approx(MEASURED_FIELDS)


def test_missing_percent_defaults_to_hundred() -> None:
    default = resolve_physics()
    assert default.speed_pct == 100.0 and default.jump_pct == 100.0
    assert default.values == pytest.approx(MEASURED_FIELDS)
    assert default.physics_signature == resolve_physics(100, 100).physics_signature


def test_signature_differs_for_different_speed_and_jump() -> None:
    base = resolve_physics(100, 100).physics_signature
    faster = resolve_physics(120, 100).physics_signature
    higher = resolve_physics(100, 110).physics_signature
    both = resolve_physics(120, 110).physics_signature
    assert len({base, faster, higher, both}) == 4, "不同移速/跳跃必须产出不同指纹"
    assert all(len(sig) == 10 and int(sig, 16) >= 0 for sig in (base, faster, higher, both))


def test_signature_only_depends_on_values_and_percent() -> None:
    """同值不同 dict 顺序必须同指纹：指纹是桶隔离依据，不能随机。"""
    a = resolve_physics(130, 105)
    b = resolve_physics(130, 105)
    assert a.physics_signature == b.physics_signature
    # 百分比不同但缩放后数值恰好相等的极端情形也要区分（指纹里显式带 pct）
    assert physics_resolver.compute_physics_signature({"max_speed": 125.0}, 100.0, 100.0) != (
        physics_resolver.compute_physics_signature({"max_speed": 125.0}, 100.0, 101.0)
    )


def test_resolved_physics_is_read_only() -> None:
    resolved = resolve_physics(110, 100)
    with pytest.raises(TypeError):
        resolved.values["max_speed"] = 1.0  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        resolved.speed_pct = 1.0  # type: ignore[misc]


# --------------------------------------------------------------------------------------
# 9. 几何桶：三类动作键 / 绳底 5 档 / 指纹隔离 / Beta 平滑
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "action, kwargs, expected",
    [
        (ACTION_CLIMB_UP, {"dx": 20.0, "h": 130.0}, "climb_up|dx=16|edge=mid|h=128"),
        (ACTION_CLIMB_UP, {"dx": -20.0, "h": 130.0}, "climb_up|dx=-32|edge=mid|h=128"),
        (ACTION_JUMP_UP, {"dx": 128.0, "dy": -70.0}, "jump_up|dx=128|dy=-128"),
        (ACTION_JUMP_ACROSS, {"gap": 100.0, "dy": 0.0}, "jump_across|gap=96|dy=0"),
    ],
)
def test_three_action_bucket_key_formats(action: str, kwargs: dict, expected: str) -> None:
    assert make_geom_key(action, **kwargs) == expected


def test_geom_key_grid_alignment() -> None:
    """水平 16px、垂直 64px，且一律 floor 对齐下界。"""
    key = make_geom_key(ACTION_JUMP_UP, dx=15.9, dy=63.9)
    assert key == "jump_up|dx=0|dy=0"
    assert px_bucket(15.9, GRID_H_PX) == 0
    assert px_bucket(63.9, GRID_V_PX) == 0
    assert px_bucket(-0.1, GRID_H_PX) == -16


@pytest.mark.parametrize(
    "offset, expected",
    [
        (None, "unk"),
        (0.0, "safe"),
        (16.0, "safe"),
        (16.1, "mid"),
        (32.0, "mid"),
        (32.1, "tight"),
        (48.0, "tight"),
        (48.1, "off_near"),
        (96.0, "off_near"),
        (96.1, "off_far"),
        (-200.0, "off_far"),
        (float("nan"), "unk"),
    ],
)
def test_climb_edge_five_tiers(offset: float | None, expected: str) -> None:
    assert classify_climb_edge(offset) == expected


def test_climb_edge_tiers_cover_all_labels() -> None:
    observed = {
        classify_climb_edge(None),
        classify_climb_edge(0.0),
        classify_climb_edge(20.0),
        classify_climb_edge(40.0),
        classify_climb_edge(70.0),
        classify_climb_edge(200.0),
    }
    assert observed == set(EDGE_LABELS), "5 档 + unk 必须全部可达"
    assert len(EDGE_LABELS) == 6


def test_geom_key_rejects_bad_arguments() -> None:
    with pytest.raises(ValueError):
        make_geom_key("dash", dx=1.0, dy=1.0)
    with pytest.raises(ValueError):
        make_geom_key(ACTION_CLIMB_UP, dx=1.0)
    with pytest.raises(ValueError):
        make_geom_key(ACTION_JUMP_UP, dx=1.0)
    with pytest.raises(ValueError):
        make_geom_key(ACTION_JUMP_ACROSS, gap=1.0)
    with pytest.raises(ValueError):
        make_geom_key(ACTION_CLIMB_UP, dx=1.0, h=1.0, edge_label="unknown_label")
    with pytest.raises(ValueError):
        px_bucket(float("nan"), GRID_H_PX)
    with pytest.raises(ValueError):
        px_bucket(1.0, 0.0)


def test_bucket_isolation_by_physics_signature() -> None:
    """换物理参数即换桶：旧指纹下的经验不得串到新指纹。"""
    geom = make_geom_key(ACTION_CLIMB_UP, dx=20.0, h=130.0)
    sig_100 = resolve_physics(100, 100).physics_signature
    sig_120 = resolve_physics(120, 100).physics_signature
    assert sig_100 != sig_120

    key_100 = make_bucket_key(sig_100, geom)
    key_120 = make_bucket_key(sig_120, geom)
    assert key_100 != key_120
    assert key_100.endswith(geom) and key_120.endswith(geom)
    assert key_100.partition("|")[0] == sig_100
    assert key_120.partition("|")[0] == sig_120


def test_bucket_key_rejects_empty_or_ambiguous_signature() -> None:
    geom = make_geom_key(ACTION_JUMP_UP, dx=0.0, dy=0.0)
    with pytest.raises(ValueError):
        make_bucket_key("", geom)
    with pytest.raises(ValueError):
        make_bucket_key("  ", geom)
    with pytest.raises(ValueError):
        make_bucket_key("a|b", geom)
    with pytest.raises(ValueError):
        make_bucket_key("sig", "")


@pytest.mark.parametrize(
    "success, total, expected",
    [
        (0, 0, 0.5),
        (0, 1, 1.0 / 3.0),
        (1, 1, 2.0 / 3.0),
        (3, 3, 4.0 / 5.0),
        (9, 10, 10.0 / 12.0),
        (-5, 10, 1.0 / 12.0),
        (20, 10, 11.0 / 12.0),
        (0, -10, 0.5),
    ],
)
def test_beta_smooth_rate_math(success: float, total: float, expected: float) -> None:
    assert beta_smooth_rate(success, total) == pytest.approx(expected)


def test_beta_smooth_rate_rejects_non_finite() -> None:
    with pytest.raises(ValueError):
        beta_smooth_rate(float("nan"), 10)
    with pytest.raises(ValueError):
        beta_smooth_rate(1, float("inf"))


def test_beta_smooth_rate_never_reports_perfect_certainty() -> None:
    """1/1 不允许等于 1.0，否则单次成功就被当成可靠经验。"""
    assert beta_smooth_rate(1, 1) < 0.7
    assert beta_smooth_rate(1000, 1000) < 1.0
    assert math.isclose(beta_smooth_rate(1000, 1000), 1001.0 / 1002.0, rel_tol=1e-12)
