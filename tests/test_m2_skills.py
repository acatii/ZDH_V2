"""M2 技能：`drop_down` 三段时序 / 空中锁定 / 走跳爬完成条件 / 三语义按键 / 抢占与冷却。

所有时间推进都靠 `snapshot.captured_at`，用例里没有任何 `sleep`——这正是要验证的性质：
FSM 必须只由快照驱动，离线回放才能逐帧复现。
"""

from __future__ import annotations

import pytest

from config.timing import (
    CHARGE_GUARD_CEIL_MS,
    COMBO_STEP_GAP_MS,
    DEFAULT_MAX_HOLD_GUARD_MS,
    DROP_AIR_LOCK_FRAMES,
    DROP_AIR_LOCK_SEC,
    DROP_JUMP_FRAMES,
    DROP_JUMP_MS,
    DROP_POST_JUMP_FRAMES,
    DROP_POST_JUMP_SEC,
    DROP_PRESS_FRAMES,
    DROP_PRESS_SEC,
    DROP_TOTAL_FRAMES,
    DROP_TOTAL_SEC,
    sec_to_frames,
)
from core.contracts import HoldMode, SkillExitReason, SkillKind, SkillKeySpec, SkillRequest
from core.random_source import RandomSource
from skills.engine import SkillEngine
from skills.motion import DropDownSkill, make_motion_skill
from tests.m2_support import baked_book, mob, snapshot


def _book():
    return baked_book()


def _spec(**overrides: object) -> SkillKeySpec:
    kwargs: dict[str, object] = {
        "key": "attack",
        "kind": SkillKind.SINGLE,
        "hold_mode": HoldMode.TAP,
        "hold_ms_range": (30, 60),
        "release_grace_ms": 80,
        "direction": "right",
        "range_min_max": (0.0, 240.0),
        "combo_steps": 1,
        "jump_attack_prob": 0.0,
        "requires_mob": True,
        "mp_cost": 0.0,
        "cd_ms": 600,
    }
    kwargs.update(overrides)
    return SkillKeySpec(**kwargs)  # type: ignore[arg-type]


def _request(spec: SkillKeySpec, *, now: float = 0.0, target_x: float | None = None) -> SkillRequest:
    return SkillRequest(
        request_id=1, skill_id="primary", spec=spec, issued_at=now, target_x=target_x
    )


# --------------------------------------------------------------------------------------
# 1. drop_down 三段时序（顺序敏感）
# --------------------------------------------------------------------------------------


def _drop_skill() -> DropDownSkill:
    edge = _book().spec("drop-0p-6p")
    assert edge is not None
    return DropDownSkill(edge, request_id=1, issued_at=0.0)


def test_drop_down_three_phase_timing() -> None:
    skill = _drop_skill()
    skill.enter(snapshot(now=0.0, x=170.0, platform_id=0))

    phase1 = skill.tick(snapshot(now=0.0, x=170.0, platform_id=0))
    assert phase1.desired_holds == ("down",) and phase1.pulses == ()
    assert skill.sequence_started_at == pytest.approx(0.0)

    phase2 = skill.tick(snapshot(now=0.10, x=170.0, platform_id=0))
    assert phase2.desired_holds == ("down",)
    assert len(phase2.pulses) == 1 and phase2.pulses[0].key == "jump"

    phase2_again = skill.tick(snapshot(now=0.14, x=170.0, platform_id=0))
    assert phase2_again.pulses == (), "跳跃键只能点一次，重复脉冲会打断腾空轨迹"

    phase3 = skill.tick(snapshot(now=0.17, x=170.0, platform_id=0))
    assert phase3.desired_holds == ("down",)

    released = skill.tick(snapshot(now=DROP_TOTAL_SEC + 0.01, x=170.0, platform_id=0))
    assert released.desired_holds == () and released.pulses == ()


def test_drop_down_blocks_jump_until_air_lock_expires() -> None:
    skill = _drop_skill()
    skill.enter(snapshot(now=0.0, x=170.0, platform_id=0))
    skill.tick(snapshot(now=0.0, x=170.0, platform_id=0))
    assert skill.blocks_jump(0.0) is True
    assert skill.blocks_jump(DROP_AIR_LOCK_SEC - 0.01) is True
    assert skill.blocks_jump(DROP_AIR_LOCK_SEC + 0.01) is False


def test_drop_down_waits_for_approach_before_starting_sequence() -> None:
    """站在坑外（x=10）时必须先走过去，三段时序不得提前开跑。"""
    skill = _drop_skill()
    skill.enter(snapshot(now=0.0, x=10.0, platform_id=0))
    intent = skill.tick(snapshot(now=0.0, x=10.0, platform_id=0))
    assert intent.desired_holds == ("right",)
    assert skill.sequence_started_at is None, "没进入起跳窗口就不许开始计时"
    assert skill.blocks_jump(0.0) is False


def test_drop_down_completes_when_platform_changes() -> None:
    skill = _drop_skill()
    skill.enter(snapshot(now=0.0, x=170.0, platform_id=0))
    skill.tick(snapshot(now=0.0, x=170.0, platform_id=0))
    done = skill.tick(snapshot(now=0.3, x=170.0, platform_id=6))
    assert done.done is True and done.outcome is not None
    assert done.outcome.reason_code is SkillExitReason.COMPLETED
    assert done.outcome.success is True


def test_drop_down_times_out_only_after_its_own_sequence() -> None:
    """`EdgeSpec.timeout_sec` 小于 DROP_TOTAL_SEC 时也必须撑满动作段才判超时。"""
    edge = _book().spec("drop-0p-6p")
    assert edge is not None
    short = type(edge)(
        edge_id=edge.edge_id,
        kind=edge.kind,
        src_platform=edge.src_platform,
        dst_platform=edge.dst_platform,
        takeoff_window=edge.takeoff_window,
        precondition=edge.precondition,
        expected_airtime_sec=edge.expected_airtime_sec,
        landing_range=edge.landing_range,
        timeout_sec=0.1,
        dynamic_sensitivity=edge.dynamic_sensitivity,
        can_drop_down=edge.can_drop_down,
        geom_key=edge.geom_key,
    )
    skill = DropDownSkill(short, request_id=1, issued_at=0.0)
    skill.enter(snapshot(now=0.0, x=170.0, platform_id=0))
    for step in range(1, 12):
        intent = skill.tick(snapshot(now=step * 0.02, x=170.0, platform_id=0))
        assert not intent.done, "动作段没走完就不许超时"
    late = skill.tick(snapshot(now=DROP_TOTAL_SEC, x=170.0, platform_id=0))
    assert not late.done


# --------------------------------------------------------------------------------------
# 2. 走 / 跳 / 爬
# --------------------------------------------------------------------------------------


def test_walk_completes_when_crossing_landing_range() -> None:
    edge = _book().spec("walk-0p-1p")
    assert edge is not None
    skill = make_motion_skill(edge, request_id=1, issued_at=0.0)
    skill.enter(snapshot(now=0.0, x=300.0, platform_id=0))
    moving = skill.tick(snapshot(now=0.0, x=300.0, platform_id=0))
    assert moving.desired_holds == ("right",)
    done = skill.tick(snapshot(now=0.2, x=325.0, platform_id=1))
    assert done.done is True and done.outcome is not None
    assert done.outcome.reason_code is SkillExitReason.COMPLETED


def test_jump_skill_approaches_then_jumps_once() -> None:
    edge = _book().spec("jumpacross-2p-5p")
    assert edge is not None
    skill = make_motion_skill(edge, request_id=1, issued_at=0.0)
    skill.enter(snapshot(now=0.0, x=400.0, platform_id=2))

    approach = skill.tick(snapshot(now=0.0, x=400.0, platform_id=2))
    assert approach.desired_holds == ("right",) and approach.pulses == ()

    inside = 620.0
    fired = skill.tick(snapshot(now=0.3, x=inside, platform_id=2))
    assert [pulse.key for pulse in fired.pulses] == ["jump"]
    assert fired.desired_holds == ("right",)

    again = skill.tick(snapshot(now=0.4, x=inside, platform_id=2))
    assert again.pulses == (), "跳跃只能点一次"

    landed = skill.tick(snapshot(now=0.7, x=inside, platform_id=5))
    assert landed.done is True and landed.outcome is not None
    assert landed.outcome.reason_code is SkillExitReason.COMPLETED


def test_climb_skill_holds_up_until_platform_changes() -> None:
    edge = _book().spec("climb-l1")
    assert edge is not None
    skill = make_motion_skill(edge, request_id=1, issued_at=0.0)
    skill.enter(snapshot(now=0.0, x=460.0, platform_id=2, y=400.0))
    climbing = skill.tick(snapshot(now=0.0, x=460.0, platform_id=2, y=390.0))
    assert climbing.desired_holds == ("up",)
    done = skill.tick(snapshot(now=1.5, x=460.0, platform_id=4, y=250.0))
    assert done.done is True and done.outcome is not None


def test_motion_skill_rejects_wrong_source_platform() -> None:
    edge = _book().spec("jumpup-0p-3p")
    assert edge is not None
    skill = make_motion_skill(edge, request_id=1, issued_at=0.0)
    skill.enter(snapshot(now=0.0, x=150.0, platform_id=5))
    rejected = skill.tick(snapshot(now=0.0, x=150.0, platform_id=5))
    assert rejected.done is True and rejected.outcome is not None
    assert rejected.outcome.reason_code is SkillExitReason.PRECONDITION_FAILED
    assert "起点平台" in rejected.outcome.resume_hint


def test_motion_skill_times_out_when_goal_never_reached() -> None:
    edge = _book().spec("walk-0p-1p")
    assert edge is not None
    skill = make_motion_skill(edge, request_id=1, issued_at=0.0)
    skill.enter(snapshot(now=0.0, x=300.0, platform_id=0))
    skill.tick(snapshot(now=0.0, x=300.0, platform_id=0))
    late = skill.tick(snapshot(now=edge.timeout_sec + 0.01, x=300.0, platform_id=0))
    assert late.done is True and late.outcome is not None
    assert late.outcome.reason_code is SkillExitReason.TIMEOUT
    assert late.outcome.timed_out is True


# --------------------------------------------------------------------------------------
# 3. 三语义（tap / hold / charge）
# --------------------------------------------------------------------------------------


def test_tap_combo_emits_steps_with_gap_and_completes() -> None:
    engine = SkillEngine(rng=RandomSource(7))
    engine.submit_skill(_request(_spec(combo_steps=2), now=0.0))
    snap = snapshot(now=0.0, mobs=(mob(1, 100.0),))

    first = engine.tick(snap)
    assert first.intent is not None and len(first.intent.pulses) == 1
    assert first.intent.pulses[0].key == "attack"

    waiting = engine.tick(snapshot(now=0.05, seq=2, mobs=(mob(1, 100.0),)))
    assert waiting.intent is not None and waiting.intent.pulses == ()

    second = engine.tick(
        snapshot(now=COMBO_STEP_GAP_MS / 1000.0 + 0.01, seq=3, mobs=(mob(1, 100.0),))
    )
    assert second.intent is not None and len(second.intent.pulses) == 1

    finished = engine.tick(
        snapshot(now=COMBO_STEP_GAP_MS / 1000.0 * 2 + 0.02, seq=4, mobs=(mob(1, 100.0),))
    )
    assert finished.outcome is not None
    assert finished.outcome.reason_code is SkillExitReason.COMPLETED
    assert engine.is_idle


def test_hold_command_carries_non_zero_guard() -> None:
    engine = SkillEngine(rng=RandomSource(11))
    engine.submit_skill(
        _request(_spec(hold_mode=HoldMode.HOLD, hold_ms_range=(300, 300)), now=0.0)
    )
    tick = engine.tick(snapshot(now=0.0, mobs=(mob(1, 100.0),)))
    assert tick.intent is not None
    assert tick.intent.desired_holds == ("attack",)
    assert tick.intent.max_hold_guard_ms >= DEFAULT_MAX_HOLD_GUARD_MS
    assert tick.intent.charge_keys == (), "hold 语义不申请蓄力豁免"


def test_charge_intent_declares_charge_and_exemption() -> None:
    engine = SkillEngine(rng=RandomSource(13))
    engine.submit_skill(
        _request(_spec(hold_mode=HoldMode.CHARGE, hold_ms_range=(400, 400)), now=0.0)
    )
    tick = engine.tick(snapshot(now=0.0, mobs=(mob(1, 100.0),)))
    intent = tick.intent
    assert intent is not None
    assert intent.charge_keys == ("attack",)
    assert intent.hold_exempt_keys == ("attack",)
    assert 0 < intent.max_hold_guard_ms <= CHARGE_GUARD_CEIL_MS
    assert intent.max_hold_guard_ms >= 400, "守卫必须覆盖蓄力时长"


def test_charge_beyond_guard_ceiling_fails_instead_of_lowering_ceiling() -> None:
    engine = SkillEngine(rng=RandomSource(17))
    engine.submit_skill(
        _request(_spec(hold_mode=HoldMode.CHARGE, hold_ms_range=(2950, 2950)), now=0.0)
    )
    tick = engine.tick(snapshot(now=0.0, mobs=(mob(1, 100.0),)))
    assert tick.outcome is not None
    assert tick.outcome.reason_code is SkillExitReason.PRECONDITION_FAILED
    assert "拆段" in tick.outcome.resume_hint


def test_skill_without_mob_reports_no_target() -> None:
    engine = SkillEngine(rng=RandomSource(19))
    engine.submit_skill(_request(_spec(), now=0.0))
    tick = engine.tick(snapshot(now=0.0, mobs=()))
    assert tick.outcome is not None
    assert tick.outcome.reason_code is SkillExitReason.NO_TARGET


def test_skill_reports_low_mp_only_when_ratio_is_known() -> None:
    engine = SkillEngine(rng=RandomSource(23))
    engine.submit_skill(_request(_spec(mp_cost=0.5), now=0.0))
    tick = engine.tick(snapshot(now=0.0, mobs=(mob(1, 100.0),), mp=0.2))
    assert tick.outcome is not None
    assert tick.outcome.reason_code is SkillExitReason.LOW_MP

    unknown = SkillEngine(rng=RandomSource(23))
    unknown.submit_skill(_request(_spec(mp_cost=0.5), now=0.0))
    allowed = unknown.tick(snapshot(now=0.0, mobs=(mob(1, 100.0),), mp=None))
    assert allowed.outcome is None, "MP 未知时不得凭空判定不足"


def test_mp_cost_above_ratio_scale_is_not_enforced() -> None:
    """`mp_cost` 写成绝对值（>1）时运行期无法判定，必须放行而不是误杀。"""
    engine = SkillEngine(rng=RandomSource(29))
    engine.submit_skill(_request(_spec(mp_cost=10.0), now=0.0))
    tick = engine.tick(snapshot(now=0.0, mobs=(mob(1, 100.0),), mp=0.9))
    assert tick.outcome is None


# --------------------------------------------------------------------------------------
# 4. 引擎：抢占 / 冷却 / 空中锁定 / 确定性
# --------------------------------------------------------------------------------------


def test_new_request_aborts_running_skill() -> None:
    engine = SkillEngine(rng=RandomSource(31))
    edge = _book().spec("walk-0p-1p")
    assert edge is not None
    engine.submit_edge(edge, now=0.0)
    engine.tick(snapshot(now=0.0, x=300.0, platform_id=0))

    aborted = engine.submit_edge(edge, now=0.1)
    assert len(aborted) == 1
    assert aborted[0].reason_code is SkillExitReason.ABORTED_BY_DECISION
    assert aborted[0].externally_interrupted is True


def test_engine_rejects_jump_edge_during_air_lock() -> None:
    book = _book()
    engine = SkillEngine(rng=RandomSource(37))
    drop = book.spec("drop-0p-6p")
    jump = book.spec("jumpup-0p-3p")
    assert drop is not None and jump is not None

    engine.submit_edge(drop, now=0.0)
    engine.tick(snapshot(now=0.0, x=170.0, platform_id=0))

    rejected = engine.submit_edge(jump, now=0.01)
    assert len(rejected) == 1
    assert rejected[0].reason_code is SkillExitReason.PRECONDITION_FAILED
    assert "空中锁定" in rejected[0].resume_hint
    assert engine.active_skill_id == drop.edge_id, "被拒的跳跃请求不得顶掉正在执行的下跳"


def test_engine_reports_cooldown_after_finish() -> None:
    engine = SkillEngine(rng=RandomSource(41))
    engine.submit_skill(_request(_spec(combo_steps=1, cd_ms=1000), now=0.0))
    engine.tick(snapshot(now=0.0, mobs=(mob(1, 100.0),)))
    engine.tick(
        snapshot(now=COMBO_STEP_GAP_MS / 1000.0 + 0.01, seq=2, mobs=(mob(1, 100.0),))
    )
    assert engine.is_idle
    rejected = engine.submit_skill(_request(_spec(combo_steps=1, cd_ms=1000), now=0.2))
    assert len(rejected) == 1
    assert rejected[0].reason_code is SkillExitReason.COOLDOWN
    assert engine.cooldown_remaining_ms("primary", 0.2) > 0.0


def test_engine_is_deterministic_for_same_seed() -> None:
    def run() -> tuple[int, bool]:
        engine = SkillEngine(rng=RandomSource(1234))
        engine.submit_skill(
            _request(_spec(hold_ms_range=(30, 60), jump_attack_prob=0.5), now=0.0)
        )
        engine.tick(snapshot(now=0.0, mobs=(mob(1, 100.0),)))
        skill = engine._active  # noqa: SLF001 - 测试需要读取抽样结果
        return int(skill.hold_ms), bool(skill.with_jump_attack)

    assert run() == run()


def test_engine_idle_tick_returns_no_intent() -> None:
    engine = SkillEngine(rng=RandomSource(1))
    tick = engine.tick(snapshot(now=0.0))
    assert tick.intent is None and tick.outcome is None and tick.active_skill_id is None
    assert tick.idle is True


def test_edge_without_motion_skill_is_rejected_explicitly() -> None:
    from core.contracts import EdgeKind, EdgePrecondition, EdgeSpec

    teleport = EdgeSpec(
        edge_id="tp",
        kind=EdgeKind.TELEPORT,
        src_platform=0,
        dst_platform=1,
        takeoff_window=(0.0, 10.0),
        precondition=EdgePrecondition(tag="teleport_calibrated"),
        expected_airtime_sec=0.0,
        landing_range=(0.0, 10.0),
        timeout_sec=0.5,
        dynamic_sensitivity=0.1,
        can_drop_down=False,
        geom_key="teleport|dx=0|dy=0",
    )
    engine = SkillEngine(rng=RandomSource(2))
    rejected = engine.submit_edge(teleport, now=0.0)
    assert len(rejected) == 1
    assert rejected[0].reason_code is SkillExitReason.PRECONDITION_FAILED
    assert "teleport" in rejected[0].resume_hint


def test_snapshot_time_regression_is_rejected() -> None:
    edge = _book().spec("walk-0p-1p")
    assert edge is not None
    skill = make_motion_skill(edge, request_id=1, issued_at=0.0)
    skill.enter(snapshot(now=1.0, x=300.0, platform_id=0))
    skill.tick(snapshot(now=1.0, x=300.0, platform_id=0))
    with pytest.raises(ValueError, match="时间倒退"):
        skill.tick(snapshot(now=0.5, x=300.0, platform_id=0))


# --------------------------------------------------------------------------------------
# 5. 下跳三段时序的“数值本身”（实测值 + 帧派生，差一帧就是另一个动作）
# --------------------------------------------------------------------------------------


def test_drop_down_constants_are_measured_values_with_derived_frames() -> None:
    """三段秒值是实测结论，帧值必须由秒派生：手写 6+4+5=15 会与 0.24s 自相矛盾。"""
    assert DROP_PRESS_SEC == 0.10
    assert DROP_JUMP_MS == 60
    assert DROP_POST_JUMP_SEC == 0.08
    assert DROP_AIR_LOCK_SEC == 0.25
    assert DROP_TOTAL_SEC == pytest.approx(0.24, abs=1e-12)
    assert DROP_PRESS_FRAMES == sec_to_frames(DROP_PRESS_SEC) == 6
    assert DROP_JUMP_FRAMES == sec_to_frames(DROP_JUMP_MS / 1000.0) == 4
    assert DROP_POST_JUMP_FRAMES == sec_to_frames(DROP_POST_JUMP_SEC) == 5
    assert DROP_AIR_LOCK_FRAMES == sec_to_frames(DROP_AIR_LOCK_SEC) == 15
    assert DROP_TOTAL_FRAMES == sec_to_frames(DROP_TOTAL_SEC) == 14
    assert DROP_AIR_LOCK_FRAMES >= DROP_TOTAL_FRAMES, "空中锁定必须覆盖整个动作段"


def test_drop_down_phase_boundaries_are_exact() -> None:
    """边界按 0.10 / 0.16 / 0.24 三段切：早一帧会多点跳跃，晚一帧会漏点跳跃。"""
    skill = _drop_skill()
    skill.enter(snapshot(now=0.0, x=170.0, platform_id=0))
    assert skill.tick(snapshot(now=0.0, x=170.0, platform_id=0)).desired_holds == ("down",)

    # ① 段末尾（0.10 前一毫秒）不得点跳
    assert skill.tick(snapshot(now=DROP_PRESS_SEC - 0.001, x=170.0, platform_id=0)).pulses == ()

    # ② 段起点：点一次跳，保持 DROP_JUMP_MS，「下」不松手
    tapped = skill.tick(snapshot(now=DROP_PRESS_SEC, x=170.0, platform_id=0))
    assert tapped.desired_holds == ("down",)
    assert [(p.key, p.delay_ms, p.hold_ms) for p in tapped.pulses] == [
        ("jump", 0, DROP_JUMP_MS)
    ]

    # ② 段末尾（0.16 前一毫秒）不得重复点跳
    assert skill.tick(snapshot(now=0.159, x=170.0, platform_id=0)).pulses == ()

    # ③ 段起点（0.16）：继续按住「下」，不再有脉冲
    phase3_at = DROP_PRESS_SEC + DROP_JUMP_MS / 1000.0
    phase3 = skill.tick(snapshot(now=phase3_at, x=170.0, platform_id=0))
    assert phase3.desired_holds == ("down",) and phase3.pulses == ()

    # ③ 段末尾（0.24 前一毫秒）仍按住
    assert (
        skill.tick(snapshot(now=DROP_TOTAL_SEC - 0.001, x=170.0, platform_id=0)).desired_holds
        == ("down",)
    )

    # 动作段结束：全松，但尚未判完成（完成只看平台是否变化）
    released = skill.tick(snapshot(now=DROP_TOTAL_SEC, x=170.0, platform_id=0))
    assert released.desired_holds == () and released.pulses == ()
    assert released.done is False


# --------------------------------------------------------------------------------------
# 6. charge 非阻塞：逐帧比较时长，不用 sleep，随时可被抢占
# --------------------------------------------------------------------------------------


def _charge_engine(seed: int, hold_ms: int) -> SkillEngine:
    engine = SkillEngine(rng=RandomSource(seed))
    engine.submit_skill(
        _request(_spec(hold_mode=HoldMode.CHARGE, hold_ms_range=(hold_ms, hold_ms)), now=0.0)
    )
    return engine


def test_charge_is_frame_driven_and_never_blocks() -> None:
    """蓄力期间每帧都必须照常产出意图（阻塞式等待会让 60Hz 闭环整段卡死）。"""
    engine = _charge_engine(71, 400)
    for index, now in enumerate((0.0, 0.1, 0.2, 0.3)):
        tick = engine.tick(snapshot(now=now, seq=index + 1, mobs=(mob(1, 100.0),)))
        intent = tick.intent
        assert intent is not None, f"t={now}s 那一帧没有意图，说明蓄力把循环阻塞了"
        assert intent.desired_holds == ("attack",)
        assert intent.charge_keys == ("attack",)
        assert tick.outcome is None, "蓄力未满就结束 = 变相阻塞等待"

    finished = engine.tick(snapshot(now=0.4, seq=5, mobs=(mob(1, 100.0),)))
    assert finished.outcome is not None
    assert finished.outcome.reason_code is SkillExitReason.COMPLETED
    assert finished.intent is not None and finished.intent.desired_holds == ()
    assert finished.intent.charge_keys == ()


def test_long_charge_can_be_preempted_without_waiting() -> None:
    """近 3 秒蓄力也必须能被抢占：抢占即时生效，不能等蓄力跑完。"""
    engine = _charge_engine(73, 2900)
    engine.tick(snapshot(now=0.0, mobs=(mob(1, 100.0),)))
    engine.tick(snapshot(now=0.1, seq=2, mobs=(mob(1, 100.0),)))

    outcome = engine.abort(snapshot(now=0.15, seq=3), SkillExitReason.ABORTED_BY_INTERRUPT)
    assert outcome is not None
    assert outcome.externally_interrupted is True
    assert engine.is_idle
