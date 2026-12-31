"""M0 地基冒烟测试：只验证契约不可变、几何桶编码、物理回退与指纹稳定性。

本模块不抓屏、不开串口、不写盘，保证 `python -m pytest -q` 在任意机器上可跑。
"""

from __future__ import annotations

import dataclasses

import pytest

from config import physics_resolver, timing
from config.physics_resolver import (
    SOURCE_FALLBACK,
    SOURCE_UI,
    compute_physics_signature,
    load_profile,
    resolve_percent,
    resolve_physics,
)
from core.contracts import (
    SCHEMA_VERSION,
    EdgeBook,
    EdgePrecondition,
    EdgeSpec,
    EdgeSummary,
    KeyPulse,
    MobEntity,
    ShellCommand,
    SkillKeySpec,
    SkillParamLedger,
    SkillRequest,
    StepOutput,
    WorldSnapshot,
    WorldState,
)
from core.failcodes import FailCode, FailCodeAggregator
from core.random_source import RandomSource
from core.slots import LatestSlot
from memory.geom_bucket import (
    BUCKET_EMA_ALPHA,
    BUCKET_MIN_SAMPLES,
    RELEASE_LEAD_LIMIT,
    TRIGGER_X_OFFSET_LIMIT,
    beta_smooth_rate,
    classify_climb_edge,
    make_bucket_key,
    make_geom_key,
    px_bucket,
)


def _dummy_world_state() -> WorldState:
    return WorldState(
        world_x=100.0,
        world_y=200.0,
        vx=0.0,
        vy=0.0,
        cam_x=0.0,
        cam_y=0.0,
        platform_id=1,
        loc_source="fused",
        vr_clamped_x=None,
        vr_clamped_y=None,
        bounds_valid=True,
        probe_y_disagreement=0.0,
        teleport_expected=False,
        confidence=0.9,
    )


# --------------------------------------------------------------------------------------
# 契约
# --------------------------------------------------------------------------------------


def test_schema_version_is_one() -> None:
    assert SCHEMA_VERSION == 1


def test_contracts_are_frozen_and_slotted() -> None:
    for cls in (WorldState, WorldSnapshot, EdgeSpec, EdgeSummary, EdgeBook, ShellCommand, StepOutput):
        assert dataclasses.is_dataclass(cls)
        params = cls.__dataclass_params__
        assert params.frozen is True, f"{cls.__name__} 必须 frozen"
        assert "__slots__" in cls.__dict__, f"{cls.__name__} 必须 slots"


def test_world_state_is_immutable() -> None:
    state = _dummy_world_state()
    with pytest.raises(dataclasses.FrozenInstanceError):
        state.world_x = 1.0  # type: ignore[misc]


def test_snapshot_density_is_read_only() -> None:
    snapshot = WorldSnapshot(
        snapshot_seq=1,
        captured_at=1.0,
        map_id="map_0",
        window_focused=True,
        user_yielded=False,
        world=_dummy_world_state(),
        platform_mob_density={1: 2.0},
    )
    assert snapshot.platform_mob_density[1] == 2.0
    with pytest.raises(TypeError):
        snapshot.platform_mob_density[2] = 1.0  # type: ignore[index]


def test_ledger_one_line_is_stable() -> None:
    ledger = SkillParamLedger(
        skill_id="fire",
        physics_signature="0123456789",
        geom_key="jump_up|dx=128|dy=0",
        physics_base={"hold_ms": 100.0, "trigger_x": 16.0},
        global_prior={"hold_ms": 120.0},
        final_params={"hold_ms": 110.0, "trigger_x": 16.0},
        applied_sources=("实测", "global_prior"),
        skipped_reasons=("skill_lib_residual:样本不足",),
    )
    line = ledger.format_one_line()
    assert "\n" not in line
    assert ledger.format_one_line() == line
    assert "hold_ms=110.000" in line
    assert line.index("base=") < line.index("final=")


# --------------------------------------------------------------------------------------
# 单槽 / 失效码 / 随机源
# --------------------------------------------------------------------------------------


def test_latest_slot_keeps_only_newest() -> None:
    slot: LatestSlot[int] = LatestSlot("test")
    assert slot.get() is None
    slot.put(1)
    assert slot.put(2) == 1
    assert slot.get() == 2
    slot.invalidate()
    assert slot.get() is None


def test_failcode_aggregator_minute_window() -> None:
    agg = FailCodeAggregator(window_minutes=2)
    agg.record(FailCode.STUCK, ts_sec=0.0)
    agg.record(FailCode.STUCK, ts_sec=70.0, count=2)
    assert agg.last_minute_snapshot(70.0) == {FailCode.STUCK: 2}
    # 到第 200 秒时，第 0 分钟已滚出 2 分钟窗口
    assert agg.snapshot(200.0) == {}


def test_random_source_is_reproducible() -> None:
    a = RandomSource(1234)
    b = RandomSource(1234)
    assert [a.uniform(0.0, 1.0) for _ in range(5)] == [b.uniform(0.0, 1.0) for _ in range(5)]
    # chance 无论概率都消耗一次抽样
    rng = RandomSource(7)
    rng.chance(0.0)
    assert rng.draws == 1
    assert RandomSource(7).derive(1).seed == RandomSource(7).derive(1).seed


# --------------------------------------------------------------------------------------
# 时间常量
# --------------------------------------------------------------------------------------


def test_timing_constants_and_frame_conversion() -> None:
    assert timing.DASHBOARD_LEASE_GRACE_SEC == 2.5
    assert timing.WATCHDOG_TIMEOUT_SEC == 0.4
    assert timing.BLACKBOX_TRACE_WINDOW_SEC == 60.0
    assert timing.DROP_PRESS_SEC == 0.10
    assert timing.DROP_JUMP_MS == 60
    assert timing.DROP_POST_JUMP_SEC == 0.08
    assert timing.DROP_AIR_LOCK_SEC == 0.25
    assert timing.WATCHDOG_TIMEOUT_FRAMES == 24
    assert timing.BLACKBOX_TRACE_WINDOW_FRAMES == 3600
    assert timing.DROP_AIR_LOCK_FRAMES == 15
    assert timing.sec_to_frames(timing.WATCHDOG_TIMEOUT_SEC) == timing.WATCHDOG_TIMEOUT_FRAMES
    assert timing.frames_to_sec(60) == pytest.approx(1.0)


# --------------------------------------------------------------------------------------
# 物理底座
# --------------------------------------------------------------------------------------


def test_profile_only_contains_measured_values() -> None:
    profile = load_profile()
    assert profile.schema_version == 1
    assert profile.values["max_speed"] == 125.0
    assert profile.values["push_accel"] == 1400.0
    assert profile.values["drag_accel"] == 800.0
    assert profile.values["jump_speed"] == 555.0
    assert profile.values["gravity"] == 2000.0
    assert profile.values["climb_speed"] == 110.0
    assert profile.values["obs_lag"] == pytest.approx(0.03333333333333333)
    assert "teleport_dist" in profile.uncalibrated


@pytest.mark.parametrize("raw", [None, "abc", "", True, float("nan"), 0.0, 1000.0, -5])
def test_illegal_percent_falls_back_to_default(raw: object) -> None:
    resolved = resolve_percent(raw)
    assert resolved.value == 100.0
    assert resolved.source == SOURCE_FALLBACK
    assert resolved.reason


def test_legal_percent_is_tagged_as_ui() -> None:
    assert resolve_percent("120%").value == 120.0
    assert resolve_percent("120%").source == SOURCE_UI
    assert resolve_percent(150).value == 150.0


def test_resolve_physics_scales_and_flags_fallback() -> None:
    normal = resolve_physics(120, 90)
    assert normal.values["max_speed"] == pytest.approx(125.0 * 1.2)
    assert normal.values["climb_speed"] == pytest.approx(110.0 * 1.2)
    assert normal.values["jump_speed"] == pytest.approx(555.0 * 0.9)
    assert normal.values["gravity"] == 2000.0
    assert normal.fallback_notes == ()

    broken = resolve_physics("oops", 100)
    assert broken.speed_pct == 100.0
    assert any("speed_pct" in note for note in broken.fallback_notes)
    assert SOURCE_FALLBACK in broken.applied_sources


def test_physics_signature_is_stable_and_sensitive() -> None:
    values = {"max_speed": 125.0, "jump_speed": 555.0}
    sig_a = compute_physics_signature(values, 100.0, 100.0)
    sig_b = compute_physics_signature(dict(reversed(list(values.items()))), 100.0, 100.0)
    assert sig_a == sig_b
    assert len(sig_a) == 10
    assert sig_a != compute_physics_signature(values, 110.0, 100.0)


# --------------------------------------------------------------------------------------
# 几何桶
# --------------------------------------------------------------------------------------


def test_bucket_constants() -> None:
    assert BUCKET_MIN_SAMPLES == 3
    assert BUCKET_EMA_ALPHA == 0.3
    assert TRIGGER_X_OFFSET_LIMIT == 48.0
    assert RELEASE_LEAD_LIMIT == 32.0


def test_px_bucket_floors_to_grid() -> None:
    assert px_bucket(0.0, 16.0) == 0
    assert px_bucket(15.9, 16.0) == 0
    assert px_bucket(16.0, 16.0) == 16
    assert px_bucket(-1.0, 16.0) == -16
    assert px_bucket(-130.0, 64.0) == -192


def test_geom_key_formats() -> None:
    assert make_geom_key("climb_up", dx=20.0, h=130.0) == "climb_up|dx=16|edge=mid|h=128"
    assert make_geom_key("climb_up", dx=200.0, h=0.0) == "climb_up|dx=192|edge=off_far|h=0"
    assert make_geom_key("jump_up", dx=128.0, dy=-70.0) == "jump_up|dx=128|dy=-128"
    assert make_geom_key("jump_across", gap=100.0, dy=0.0) == "jump_across|gap=96|dy=0"
    with pytest.raises(ValueError):
        make_geom_key("dash", dx=1.0, dy=1.0)


def test_classify_climb_edge_thresholds() -> None:
    assert classify_climb_edge(None) == "unk"
    assert classify_climb_edge(8.0) == "safe"
    assert classify_climb_edge(24.0) == "mid"
    assert classify_climb_edge(40.0) == "tight"
    assert classify_climb_edge(80.0) == "off_near"
    assert classify_climb_edge(200.0) == "off_far"


def test_bucket_key_roundtrip() -> None:
    geom = make_geom_key("jump_up", dx=128.0, dy=0.0)
    key = make_bucket_key("abcdef0123", geom)
    signature, _, rest = key.partition("|")
    assert signature == "abcdef0123"
    assert rest == geom
    with pytest.raises(ValueError):
        make_bucket_key("", geom)
    with pytest.raises(ValueError):
        make_bucket_key("bad|sig", geom)


def test_beta_smooth_rate_shrinks_small_samples() -> None:
    assert beta_smooth_rate(0, 0) == 0.5
    assert beta_smooth_rate(1, 1) == pytest.approx(2.0 / 3.0)
    assert beta_smooth_rate(9, 10) == pytest.approx(10.0 / 12.0)
    # 计数错乱时被夹住，不抛异常也不返回负数
    assert beta_smooth_rate(-5, 10) == pytest.approx(1.0 / 12.0)


# --------------------------------------------------------------------------------------
# 评审整改回归：时序不变式 / 区间归一化 / 安全壳构造校验
# --------------------------------------------------------------------------------------


def test_drop_total_frames_is_derived_from_seconds() -> None:
    """总帧必须由秒派生，不允许手写，否则 0.24s 与 15 帧(0.25s) 互相矛盾。"""
    assert timing.DROP_TOTAL_FRAMES == timing.sec_to_frames(timing.DROP_TOTAL_SEC)
    assert abs(timing.frames_to_sec(timing.DROP_TOTAL_FRAMES) - timing.DROP_TOTAL_SEC) <= (
        0.5 / timing.FRAME_HZ + 1e-9
    )
    segment_frames = timing.DROP_PRESS_FRAMES + timing.DROP_JUMP_FRAMES + timing.DROP_POST_JUMP_FRAMES
    assert abs(timing.DROP_TOTAL_FRAMES - segment_frames) <= timing.SEGMENT_FRAME_ROUNDING_TOLERANCE
    assert timing.DROP_TOTAL_SEC == pytest.approx(
        timing.DROP_PRESS_SEC + timing.DROP_JUMP_MS / 1000.0 + timing.DROP_POST_JUMP_SEC
    )
    assert timing.DROP_AIR_LOCK_SEC >= timing.DROP_TOTAL_SEC


def test_timing_module_self_check_passes_on_import() -> None:
    timing._assert_timing_invariants()  # 幂等，且不依赖 pytest 的断言改写


def _edge_spec_kwargs() -> dict[str, object]:
    return {
        "edge_id": "e1",
        "kind": "jump_up",
        "src_platform": 1,
        "dst_platform": 2,
        "takeoff_window": (0.0, 0.05),
        "precondition": EdgePrecondition(tag="none"),
        "expected_airtime_sec": 0.5,
        "landing_range": (-8.0, 8.0),
        "timeout_sec": 1.2,
        "dynamic_sensitivity": 0.3,
        "can_drop_down": False,
        "geom_key": "jump_up|dx=128|dy=0",
    }


def test_edge_spec_normalizes_ranges_to_tuples() -> None:
    kwargs = _edge_spec_kwargs()
    kwargs["takeoff_window"] = [0, 0.05]  # type: ignore[assignment]
    kwargs["landing_range"] = [-8, 8]  # type: ignore[assignment]
    spec = EdgeSpec(**kwargs)  # type: ignore[arg-type]
    assert spec.takeoff_window == (0.0, 0.05)
    assert spec.landing_range == (-8.0, 8.0)
    assert isinstance(spec.takeoff_window, tuple) and isinstance(spec.landing_range, tuple)


@pytest.mark.parametrize("field_name", ["takeoff_window", "landing_range"])
def test_edge_spec_rejects_inverted_or_malformed_range(field_name: str) -> None:
    kwargs = _edge_spec_kwargs()
    kwargs[field_name] = (1.0, -1.0)
    with pytest.raises(ValueError):
        EdgeSpec(**kwargs)  # type: ignore[arg-type]
    kwargs[field_name] = (0.0, 1.0, 2.0)
    with pytest.raises(ValueError):
        EdgeSpec(**kwargs)  # type: ignore[arg-type]


def test_edge_precondition_details_are_deep_copied() -> None:
    source = [["min_mp", "50"]]
    pre = EdgePrecondition(tag="mp_ok", details=source)  # type: ignore[arg-type]
    source.append(["late", "mutation"])
    source[0][1] = "0"
    assert pre.details == (("min_mp", "50"),)
    assert isinstance(pre.details, tuple) and isinstance(pre.details[0], tuple)


def test_skill_key_spec_hold_range_is_normalized_and_validated() -> None:
    kwargs: dict[str, object] = {
        "key": "a",
        "kind": "single",
        "hold_mode": "tap",
        "hold_ms_range": (30, 60),
        "release_grace_ms": 10,
        "direction": "front",
        "range_min_max": (0.0, 240.0),
        "combo_steps": 1,
        "jump_attack_prob": 0.0,
        "requires_mob": True,
        "mp_cost": 10.0,
        "cd_ms": 600,
    }
    kwargs["hold_ms_range"] = [30, 60]  # type: ignore[assignment]
    spec = SkillKeySpec(**kwargs)  # type: ignore[arg-type]
    assert spec.hold_ms_range == (30, 60)
    assert isinstance(spec.hold_ms_range, tuple)

    kwargs["hold_ms_range"] = (60, 30)
    with pytest.raises(ValueError):
        SkillKeySpec(**kwargs)  # type: ignore[arg-type]


def test_shell_command_rejects_exemption_without_charge_semantics() -> None:
    """没声明 charge 就申请豁免 = 绕过看门狗，必须构造期直接拒绝。"""
    with pytest.raises(ValueError):
        ShellCommand(cmd_id=1, priority=1, desired_holds=("a",), hold_exempt_keys=("a",))


def test_shell_command_rejects_charge_key_that_is_not_held() -> None:
    with pytest.raises(ValueError):
        ShellCommand(cmd_id=1, priority=1, desired_holds=("a",), charge_keys=("b",))


def test_shell_command_rejects_exempt_key_outside_charge_keys() -> None:
    with pytest.raises(ValueError):
        ShellCommand(
            cmd_id=1,
            priority=1,
            desired_holds=("a", "b"),
            charge_keys=("a",),
            hold_exempt_keys=("b",),
        )


def test_shell_command_accepts_bound_charge_exemption() -> None:
    cmd = ShellCommand(
        cmd_id=1,
        priority=1,
        desired_holds=["skill"],
        charge_keys=["skill"],
        hold_exempt_keys=["skill"],
        max_hold_guard_ms=1200,
    )
    assert cmd.desired_holds == ("skill",)
    assert cmd.charge_keys == ("skill",)
    assert cmd.hold_exempt_keys == ("skill",)
    assert set(cmd.hold_exempt_keys) <= set(cmd.charge_keys) <= set(cmd.desired_holds)


# --------------------------------------------------------------------------------------
# M0.1：N1 / N2 / T5
# --------------------------------------------------------------------------------------


def _skill_key_spec_kwargs() -> dict[str, object]:
    return {
        "key": "a",
        "kind": "single",
        "hold_mode": "tap",
        "hold_ms_range": (30, 60),
        "release_grace_ms": 10,
        "direction": "front",
        "range_min_max": (0.0, 240.0),
        "combo_steps": 1,
        "jump_attack_prob": 0.0,
        "requires_mob": True,
        "mp_cost": 10.0,
        "cd_ms": 600,
    }


def test_skill_key_spec_range_min_max_normalized_and_validated() -> None:
    kwargs = _skill_key_spec_kwargs()
    kwargs["range_min_max"] = [0, 240]  # type: ignore[assignment]
    spec = SkillKeySpec(**kwargs)  # type: ignore[arg-type]
    assert spec.range_min_max == (0.0, 240.0)
    assert isinstance(spec.range_min_max, tuple)

    kwargs["range_min_max"] = (240.0, 0.0)
    with pytest.raises(ValueError):
        SkillKeySpec(**kwargs)  # type: ignore[arg-type]
    kwargs["range_min_max"] = (0.0, 1.0, 2.0)
    with pytest.raises(ValueError):
        SkillKeySpec(**kwargs)  # type: ignore[arg-type]


def _skill_request_kwargs() -> dict[str, object]:
    return {
        "request_id": 1,
        "skill_id": "fire",
        "spec": SkillKeySpec(**_skill_key_spec_kwargs()),  # type: ignore[arg-type]
        "issued_at": 10.0,
    }


def test_skill_request_target_mob_ids_normalized_to_tuple() -> None:
    kwargs = _skill_request_kwargs()
    kwargs["target_mob_ids"] = [3, 1]  # type: ignore[assignment]
    request = SkillRequest(**kwargs)  # type: ignore[arg-type]
    assert request.target_mob_ids == (3, 1)
    assert isinstance(request.target_mob_ids, tuple)


@pytest.mark.parametrize("bad", [(1, 1), (-1,), (True,), ("3",), (3.0,)])
def test_skill_request_rejects_illegal_target_mob_ids(bad: object) -> None:
    kwargs = _skill_request_kwargs()
    kwargs["target_mob_ids"] = bad
    with pytest.raises(ValueError):
        SkillRequest(**kwargs)  # type: ignore[arg-type]


def test_mob_entity_xy_may_be_none_and_fails_loudly_downstream() -> None:
    mob = MobEntity(mob_id=1, x=None, y=20.0, platform_id=1, cls="snail", conf=0.5, detected_at=1.0)
    assert mob.x is None
    assert mob.y == 20.0
    # 忘判空的代价必须是立刻崩，而不是静默算出错误落点
    with pytest.raises(TypeError):
        _ = mob.x + 1.0  # type: ignore[operator]


def test_shell_command_rejects_pulse_overlapping_held_key() -> None:
    """同一键既持续按住又定时脉冲没有可判定语义，构造期必须拒绝。"""
    with pytest.raises(ValueError):
        ShellCommand(cmd_id=1, priority=1, desired_holds=("a",), pulses=(KeyPulse("a"),))


def test_shell_command_allows_pulse_on_key_not_held() -> None:
    cmd = ShellCommand(cmd_id=1, priority=1, desired_holds=("a",), pulses=(KeyPulse("b"),))
    assert cmd.desired_holds == ("a",)
    assert cmd.pulses[0].key == "b"
    # 同一键重复脉冲是合法连击；只要它没被按住
    combo = ShellCommand(cmd_id=2, priority=1, pulses=(KeyPulse("a"), KeyPulse("a", delay_ms=50)))
    assert combo.desired_holds == ()
    assert len(combo.pulses) == 2
