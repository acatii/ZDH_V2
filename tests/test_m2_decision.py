"""M2 决策：抢占优先级 / 唯一出口 / 精力大周期 / 拉黑 TTL / 行为树 / 可复现。

重点覆盖“错了会很危险”的路径：生存抢占必须真的发全抬键、守卫越界必须被安全壳降级、
决策层不许绕过 `emit_command()` 直接碰 `sender.send()`。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest

from core.contracts import (
    HoldMode,
    SkillExitReason,
    SkillKeySpec,
    SkillKind,
    SkillOutcome,
    TriggerSource,
)
from core.random_source import RandomSource
from decision.blacklist import BlacklistBook, platform_key
from decision.energy import EnergyManager
from decision.manager import (
    BLACKLIST_PRECONDITION_TTL_SEC,
    BLACKLIST_TIMEOUT_TTL_SEC,
    PRIO_SAFETY,
    DecisionManager,
)
from decision.tree import Action, Condition, Sequence, Selector, Status, always
from humanize.modifier import HumanizeModifier
from skills.engine import SkillEngine
from tests.m2_support import RecordingSender, baked_book, mob, snapshot

REPO_ROOT = Path(__file__).resolve().parents[1]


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


def _manager(
    *,
    target_platform: int | None = None,
    attack_skills: tuple[tuple[str, SkillKeySpec], ...] = (),
    with_humanize: bool = False,
    seed: int = 2024,
    engine=None,
    blacklist: BlacklistBook | None = None,
):
    book = baked_book()
    sender = RecordingSender()
    engine = engine if engine is not None else SkillEngine(rng=RandomSource(seed))
    humanize = HumanizeModifier(RandomSource(seed).derive(9)) if with_humanize else None
    manager = DecisionManager(
        book=book,
        engine=engine,
        sender=sender,
        target_platform=target_platform,
        attack_skills=attack_skills,
        humanize=humanize,
        blacklist=blacklist,
    )
    return manager, sender, engine, book


# --------------------------------------------------------------------------------------
# 1. 生存/异常抢占：一律全抬键
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs, tag",
    [
        ({"focused": False}, "safety:unfocused"),
        ({"yielded": True}, "safety:yielded"),
        ({"hp": 0.0}, "safety:hp_empty"),
        ({"map_id": "another_map"}, "safety:map_changed"),
        ({"physics_signature": "deadbeef00"}, "safety:physics_changed"),
    ],
)
def test_safety_preemption_releases_everything(kwargs: dict, tag: str) -> None:
    manager, sender, _, _ = _manager(target_platform=5)
    out = manager.step(snapshot(now=0.0, **kwargs))
    assert out.state_tag == tag
    assert out.ideal_cmd is not None and out.ideal_cmd.release_all is True
    assert out.ideal_cmd.priority == PRIO_SAFETY
    assert out.ideal_cmd.desired_holds == ()
    assert out.ideal_cmd.trigger_source is TriggerSource.SW_CMD
    assert sender.last is not None and sender.last.release_all is True


def test_safety_frame_aborts_running_skill() -> None:
    manager, _, engine, _ = _manager(target_platform=5)
    manager.step(snapshot(now=0.0, x=60.0, platform_id=0))
    assert engine.active_skill_id is not None
    manager.step(snapshot(now=0.05, seq=2, x=60.0, platform_id=0, focused=False))
    assert engine.is_idle, "失焦必须立刻中止技能，不能让它继续按键"


# --------------------------------------------------------------------------------------
# 2. 唯一出口：不绕过 emit_command / 守卫越界自动降级
# --------------------------------------------------------------------------------------


def test_decision_only_emits_through_dispatch() -> None:
    """静态守卫：决策层不得出现任何 `.send(...)` 调用，只能通过 `emit_command` 下发。"""
    import ast

    source = (REPO_ROOT / "decision" / "manager.py").read_text(encoding="utf-8")
    assert "emit_command" in source
    tree = ast.parse(source)
    sends = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "send"
    ]
    assert sends == [], "decision 出现直接调用 send() 的路径，唯一出口被绕过"


@dataclass(frozen=True, slots=True)
class _FakeIntent:
    desired_holds: tuple[str, ...] = ("attack",)
    pulses: tuple = ()
    charge_keys: tuple[str, ...] = ("attack",)
    hold_exempt_keys: tuple[str, ...] = ("attack",)
    max_hold_guard_ms: int = 9_999


@dataclass(frozen=True, slots=True)
class _FakeTick:
    intent: _FakeIntent | None
    outcome: object | None = None
    active_skill_id: str | None = "fake"


class _FakeEngine:
    """假引擎：专供“守卫越界必须降级”这条路径，真实技能永远不会产生这种意图。"""

    active_skill_id = None

    def cooldown_remaining_ms(self, skill_id: str, now: float) -> float:
        return 0.0

    def submit_edge(self, edge, **kwargs):
        return ()

    def submit_skill(self, request):
        return ()

    def tick(self, snapshot):
        return _FakeTick(intent=_FakeIntent())

    def abort(self, snapshot, reason):
        return None


def test_guard_overflow_is_degraded_not_retried() -> None:
    manager, sender, _, _ = _manager(engine=_FakeEngine())
    out = manager.step(snapshot(now=0.0))
    assert out.state_tag.endswith("|degraded")
    assert sender.last is not None and sender.last.release_all is True
    assert sender.count == 1, "越界指令必须被丢弃，只发一条降级全抬键"


# --------------------------------------------------------------------------------------
# 3. 规划：移动 / 战斗 / 待命
# --------------------------------------------------------------------------------------


def test_move_plan_presses_direction_toward_next_edge() -> None:
    manager, sender, _, book = _manager(target_platform=5)
    out = manager.step(snapshot(now=0.0, x=60.0, platform_id=0))
    assert out.state_tag.startswith("move:")
    assert out.active_edge_id is not None
    assert book.spec(out.active_edge_id) is not None
    assert sender.last is not None and sender.last.desired_holds == ("right",)
    assert sender.last.priority == 200


def test_idle_plan_releases_keys_on_target_platform() -> None:
    manager, sender, _, _ = _manager(target_platform=0)
    out = manager.step(snapshot(now=0.0, x=100.0, platform_id=0))
    assert out.state_tag == "idle"
    assert sender.last is not None
    assert sender.last.desired_holds == () and sender.last.pulses == ()


def test_combat_plan_submits_skill_when_mob_in_range() -> None:
    manager, sender, _, _ = _manager(
        attack_skills=(("primary", _spec()),),
    )
    out = manager.step(snapshot(now=0.0, x=60.0, platform_id=0, mobs=(mob(1, 120.0),)))
    assert out.state_tag == "combat:primary"
    assert sender.last is not None
    assert [pulse.key for pulse in sender.last.pulses] == ["attack"]


def test_combat_skipped_when_mob_out_of_range() -> None:
    manager, _, _, _ = _manager(attack_skills=(("primary", _spec(range_min_max=(0.0, 50.0))),))
    out = manager.step(snapshot(now=0.0, x=60.0, platform_id=0, mobs=(mob(1, 300.0),)))
    assert out.state_tag == "idle"


def test_rest_plan_moves_toward_safe_spot() -> None:
    manager, _, _, book = _manager()
    out = manager.step(snapshot(now=0.0, x=60.0, platform_id=0, energy=0.1))
    assert out.state_tag.startswith("rest:")
    assert book.safe_rest_spots, "合成地图必须有安全休息点，否则休息逻辑无从验证"


def test_no_route_plan_does_not_press_anything() -> None:
    manager, sender, _, _ = _manager(target_platform=0)
    # 坑底（platform 6）没有任何出边，回不到地面：必须显式“无路可走”，不许乱按方向
    out = manager.step(snapshot(now=0.0, x=170.0, platform_id=6))
    assert out.state_tag == "move:no_route"
    assert sender.last is not None and sender.last.desired_holds == ()


# --------------------------------------------------------------------------------------
# 4. 失败吸收：拉黑 TTL 生效
# --------------------------------------------------------------------------------------


def test_timeout_outcome_blacklists_edge(tmp_path: Path | None = None) -> None:
    manager, _, engine, book = _manager(target_platform=5)
    manager.step(snapshot(now=0.0, x=60.0, platform_id=0))
    edge = manager.blacklist.blocked_keys(now=0.0)
    assert isinstance(edge, frozenset)

    walk = book.spec("walk-0p-1p")
    assert walk is not None
    # 让走位技能超时（角色始终不动）
    now = 0.0
    for step in range(1, 40):
        now = step * walk.timeout_sec / 10.0
        manager.step(snapshot(now=now, seq=step, x=60.0, platform_id=0))
    blocked = manager.blacklist.blocked_keys(now=now)
    assert "walk-0p-1p" in blocked
    assert manager.blacklist.is_blocked("walk-0p-1p", now=now)
    later = now + BLACKLIST_TIMEOUT_TTL_SEC + 1.0
    assert manager.blacklist.is_blocked("walk-0p-1p", now=later) is False


def test_blacklist_expires_and_parses_platform_keys() -> None:
    book = BlacklistBook(default_ttl_sec=2.0)
    book.mark("walk-0p-1p", now=0.0, reason="超时")
    book.mark(platform_key(3), now=0.0)
    assert [entry.key for entry in book.active(now=1.0)] == ["platform:3", "walk-0p-1p"]
    assert book.blocked_platforms(now=1.0) == frozenset({3})
    assert book.is_blocked("walk-0p-1p", now=1.0) is True
    assert book.is_blocked("walk-0p-1p", now=2.0) is False
    with pytest.raises(ValueError):
        book.mark("", now=0.0)


# --------------------------------------------------------------------------------------
# 5. 精力大周期
# --------------------------------------------------------------------------------------


def test_energy_cycle_transitions() -> None:
    manager = EnergyManager()
    active = manager.update(snapshot(now=0.0, energy=1.0), at_rest_spot=False)
    assert active.wants_rest is False

    pending = manager.update(snapshot(now=0.1, energy=0.2), at_rest_spot=False)
    assert pending.state.value == "rest_pending" and pending.wants_rest is True

    resting = manager.update(snapshot(now=0.2, energy=0.4), at_rest_spot=True)
    assert resting.state.value == "resting"

    recovering = manager.update(snapshot(now=1.0, energy=0.9), at_rest_spot=True)
    assert recovering.state.value == "recovering" and recovering.wants_rest is False

    back = manager.update(snapshot(now=1.6, energy=0.95), at_rest_spot=True)
    assert back.state.value == "active"


def test_energy_requires_standing_still_to_start_resting() -> None:
    manager = EnergyManager()
    manager.update(snapshot(now=0.0, energy=0.1), at_rest_spot=False)
    sliding = manager.update(snapshot(now=0.1, energy=0.1, vx=200.0), at_rest_spot=True)
    assert sliding.state.value == "rest_pending", "还在滑行时不许判定为已休息"
    still = manager.update(snapshot(now=0.2, energy=0.1, vx=0.0), at_rest_spot=True)
    assert still.state.value == "resting"


# --------------------------------------------------------------------------------------
# 6. 行为树原语
# --------------------------------------------------------------------------------------


def test_sequence_and_selector_semantics() -> None:
    ctx = {"ok": True}
    seq = Sequence(
        name="seq",
        children=(Condition(name="is_ok", predicate=lambda c: c["ok"]), always(Status.SUCCESS)),
    )
    assert seq.tick(ctx) is Status.SUCCESS
    assert seq.tick({"ok": False}) is Status.FAILURE

    sel = Selector(name="sel", children=(always(Status.FAILURE), always(Status.SUCCESS)))
    assert sel.tick(ctx) is Status.SUCCESS
    assert Selector(name="all_fail", children=(always(Status.FAILURE),)).tick(ctx) is Status.FAILURE


def test_tree_propagates_running_and_rejects_empty_children() -> None:
    running = Action(name="busy", fn=lambda _c: Status.RUNNING)
    wrapper = Sequence(name="wrap", children=(running, always(Status.SUCCESS)))
    assert wrapper.tick({}) is Status.RUNNING
    with pytest.raises(ValueError):
        Sequence(name="empty", children=())
    with pytest.raises(ValueError):
        Selector(name="empty", children=())


# --------------------------------------------------------------------------------------
# 7. 可复现：同快照 + 同种子 ⇒ 同指令流
# --------------------------------------------------------------------------------------


def _run_stream(*, with_humanize: bool) -> list[tuple]:
    manager, sender, _, _ = _manager(
        target_platform=5,
        attack_skills=(("primary", _spec(jump_attack_prob=0.5)),),
        with_humanize=with_humanize,
    )
    frames = [
        snapshot(now=0.0, seq=1, x=60.0, platform_id=0),
        snapshot(now=0.02, seq=2, x=70.0, platform_id=0, mobs=(mob(1, 90.0),)),
        snapshot(now=0.04, seq=3, x=90.0, platform_id=0),
        snapshot(now=0.06, seq=4, x=120.0, platform_id=0, energy=0.1),
    ]
    for frame in frames:
        manager.step(frame)
    return [
        (cmd.cmd_id, cmd.priority, cmd.desired_holds, cmd.pulses, cmd.max_hold_guard_ms)
        for cmd in sender.commands
    ]


def test_same_seed_reproduces_identical_command_stream() -> None:
    assert _run_stream(with_humanize=False) == _run_stream(with_humanize=False)
    assert _run_stream(with_humanize=True) == _run_stream(with_humanize=True)


def test_humanize_does_not_change_safety_or_priority() -> None:
    manager, sender, _, _ = _manager(with_humanize=True)
    out = manager.step(snapshot(now=0.0, focused=False))
    assert out.ideal_cmd is not None
    assert out.ideal_cmd.release_all is True
    assert sender.last is not None and sender.last.priority == PRIO_SAFETY


# --------------------------------------------------------------------------------------
# 8. 逐帧可复现：同快照 + 同种子 ⇒ `StepOutput` 逐帧相等（不只是“指令看着一样”）
# --------------------------------------------------------------------------------------


def _step_outputs(*, with_humanize: bool) -> list:
    manager, _, _, _ = _manager(
        target_platform=5,
        attack_skills=(("primary", _spec(jump_attack_prob=0.5)),),
        with_humanize=with_humanize,
    )
    frames = [
        snapshot(now=0.0, seq=1, x=60.0, platform_id=0),
        snapshot(now=0.02, seq=2, x=70.0, platform_id=0, mobs=(mob(1, 90.0),)),
        snapshot(now=0.04, seq=3, x=90.0, platform_id=0),
        snapshot(now=0.06, seq=4, x=120.0, platform_id=0, energy=0.1),
    ]
    return [manager.step(frame) for frame in frames]


def test_same_seed_reproduces_identical_step_outputs_frame_by_frame() -> None:
    """整份 `StepOutput`（指令 + 边号 + 状态标签）必须逐帧相等，回放 diff 才有意义。"""
    for with_humanize in (False, True):
        first = _step_outputs(with_humanize=with_humanize)
        second = _step_outputs(with_humanize=with_humanize)
        assert len(first) == len(second) == 4
        assert any(
            out.ideal_cmd is not None and out.ideal_cmd.desired_holds for out in first
        ), "样本必须真的产生按键，否则逐帧一致是空断言"
        for index, (left, right) in enumerate(zip(first, second)):
            assert left == right, f"第 {index} 帧 StepOutput 分叉：{left!r} != {right!r}"


# --------------------------------------------------------------------------------------
# 9. 失败吸收：不同原因码用不同 TTL（超时久、前置短），不是一刀切
# --------------------------------------------------------------------------------------


class _OutcomeOnceEngine:
    """第一帧吐一条指定原因码的失败回报，之后保持空闲（专供 TTL 归因）。"""

    active_skill_id = None

    def __init__(self, reason: SkillExitReason) -> None:
        self._reason = reason
        self._emitted = False

    def cooldown_remaining_ms(self, skill_id: str, now: float) -> float:
        return 0.0

    def submit_edge(self, edge, **kwargs):
        return ()

    def submit_skill(self, request):
        return ()

    def tick(self, snapshot):
        if self._emitted:
            return _FakeTick(intent=None)
        self._emitted = True
        return _FakeTick(
            intent=None,
            outcome=SkillOutcome(
                request_id=1,
                skill_id="walk-0p-1p",
                reason_code=self._reason,
                finished_at=float(snapshot.captured_at),
            ),
        )

    def abort(self, snapshot, reason):
        return None


def test_precondition_failure_uses_shorter_ttl_than_timeout() -> None:
    """前置失败多半是站位问题（短拉黑），超时说明路真的走不通（长拉黑）。"""
    assert BLACKLIST_PRECONDITION_TTL_SEC < BLACKLIST_TIMEOUT_TTL_SEC
    manager, _, _, _ = _manager(
        target_platform=5,
        engine=_OutcomeOnceEngine(SkillExitReason.PRECONDITION_FAILED),
    )
    manager.step(snapshot(now=0.0, x=60.0, platform_id=0))

    assert manager.blacklist.is_blocked("walk-0p-1p", now=0.0) is True
    assert (
        manager.blacklist.is_blocked(
            "walk-0p-1p", now=BLACKLIST_PRECONDITION_TTL_SEC - 0.1
        )
        is True
    )
    assert (
        manager.blacklist.is_blocked(
            "walk-0p-1p", now=BLACKLIST_PRECONDITION_TTL_SEC + 0.1
        )
        is False
    )


def test_safety_preemption_beats_combat_and_move_on_the_same_frame() -> None:
    """同一帧同时满足战斗与转场条件时，安全抢占必须赢，且只发一条全抬键。"""
    manager, sender, _, _ = _manager(
        target_platform=5, attack_skills=(("primary", _spec()),)
    )
    out = manager.step(
        snapshot(now=0.0, x=60.0, platform_id=0, mobs=(mob(1, 120.0),), focused=False)
    )
    assert out.state_tag == "safety:unfocused"
    assert sender.count == 1
    assert sender.last is not None and sender.last.release_all is True
