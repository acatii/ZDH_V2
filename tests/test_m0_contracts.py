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
    EdgeSpec,
    EdgeSummary,
    ShellCommand,
    SkillParamLedger,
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
