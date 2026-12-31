"""M2 路书：静态地图迁移 / 烘焙解算 / 传送门门控 / 安全休息点 / 寻路。

覆盖原则：每条断言都对应一条“烘焙错了会静默传播到几百条边”的规则，而不是覆盖率凑数。
所有用例零 IO（除读物理真相源）、零时钟、零随机。
"""

from __future__ import annotations

import json

import pytest

from config.timing import DROP_TOTAL_SEC
from core.contracts import EdgeKind
from roadbook import kinematics as K
from roadbook.baker import (
    BakeError,
    REQUIRED_PHYSICS_KEYS,
    bake_edge_book,
    PRECOND_AIR_FULL_SPEED,
    PRECOND_TELEPORT_CALIBRATED,
)
from roadbook.router import find_path, next_edge
from roadbook.static_map import (
    Platform,
    StaticMap,
    StaticMapError,
    static_map_from_dict,
    static_map_to_dict,
)
from roadbook.synthetic import (
    PLATFORM_BRIDGE,
    PLATFORM_EAST,
    PLATFORM_EAST_FAR,
    PLATFORM_GROUND,
    PLATFORM_LADDER_TOP,
    PLATFORM_PIT,
    PLATFORM_UPPER,
    synthetic_map,
)
from tests.m2_support import baked_book, physics_signature, physics_values


# --------------------------------------------------------------------------------------
# 1. 静态地图：从 drafts 迁入 roadbook 后仍可读写（迁移不能破坏契约）
# --------------------------------------------------------------------------------------


def test_static_map_lives_in_roadbook_and_round_trips() -> None:
    original = synthetic_map()
    payload = json.loads(json.dumps(static_map_to_dict(original), ensure_ascii=False))
    restored = static_map_from_dict(payload)
    assert restored.map_id == original.map_id
    assert restored.bounds == original.bounds
    assert [p.platform_id for p in restored.platforms_sorted] == [
        p.platform_id for p in original.platforms_sorted
    ]
    assert len(restored.ladders) == 1


def test_static_map_rejects_geometry_outside_bounds() -> None:
    with pytest.raises(StaticMapError):
        StaticMap(
            map_id="bad",
            bounds=(0.0, 100.0, 0.0, 100.0),
            platforms=(Platform(platform_id=1, x1=0.0, x2=200.0, y=50.0),),
        )


# --------------------------------------------------------------------------------------
# 2. 运动学：物理底座的解析式必须能被单测锁住
# --------------------------------------------------------------------------------------


def test_max_jump_height_matches_measured_physics() -> None:
    """555^2 / (2*2000) ≈ 77px：这个数字决定“哪些平台能跳上去”，必须锁死。"""
    assert K.max_jump_height(555.0, 2000.0) == pytest.approx(77.00625)


def test_airtime_for_same_level_is_ballistic_return() -> None:
    assert K.airtime_for_dy(0.0, 555.0, 2000.0) == pytest.approx(0.555)


def test_airtime_returns_none_when_target_is_out_of_reach() -> None:
    assert K.airtime_for_dy(100.0, 555.0, 2000.0) is None
    assert K.airtime_for_dy(70.0, 555.0, 2000.0) is not None


def test_airtime_drops_faster_than_rise() -> None:
    """向下跳的滞空必须比向上跳长（同绝对值下），否则说明判别式用错了分支。"""
    up = K.airtime_for_dy(40.0, 555.0, 2000.0)
    down = K.airtime_for_dy(-40.0, 555.0, 2000.0)
    assert up is not None and down is not None and down > up


def test_kinematics_reject_non_positive_physics() -> None:
    with pytest.raises(ValueError):
        K.max_jump_height(0.0, 2000.0)
    with pytest.raises(ValueError):
        K.horizontal_reach(0.5, 0.0)


def test_span_helpers_reject_empty_or_inverted_spans() -> None:
    assert K.intersect_span((0.0, 10.0), (5.0, 20.0)) == (5.0, 10.0)
    assert K.intersect_span((0.0, 1.0), (5.0, 6.0)) is None
    assert K.shrink_span((0.0, 3.0), 2.0) is None
    with pytest.raises(ValueError):
        K.shift_span((10.0, 0.0), 1.0)


# --------------------------------------------------------------------------------------
# 3. 烘焙：种类齐全 / 确定 / 逐边几何自洽
# --------------------------------------------------------------------------------------


def _edges(book, kind: EdgeKind) -> dict[tuple[int, int], object]:
    return {
        (edge.src_platform, edge.dst_platform): edge
        for edge in book.summary
        if edge.kind == kind
    }


def test_bake_is_deterministic_for_same_input() -> None:
    first = baked_book()
    second = baked_book()
    assert first.summary == second.summary
    assert first.specs == second.specs
    assert first.safe_rest_spots == second.safe_rest_spots
    assert first.physics_signature == second.physics_signature


def test_bake_produces_every_supported_kind_except_teleport() -> None:
    book = baked_book()
    kinds = {edge.kind for edge in book.summary}
    assert kinds == {
        EdgeKind.WALK,
        EdgeKind.JUMP_UP,
        EdgeKind.JUMP_ACROSS,
        EdgeKind.DROP_DOWN,
        EdgeKind.CLIMB_UP,
    }
    assert book.teleport_edges() == (), "teleport_dist 未标定时不得生成任何传送边"


def test_bake_expected_topology() -> None:
    book = baked_book()
    walks = _edges(book, EdgeKind.WALK)
    assert (PLATFORM_GROUND, PLATFORM_BRIDGE) in walks
    assert (PLATFORM_BRIDGE, PLATFORM_EAST) in walks
    assert (PLATFORM_GROUND, PLATFORM_UPPER) in _edges(book, EdgeKind.JUMP_UP)
    assert (PLATFORM_EAST, PLATFORM_EAST_FAR) in _edges(book, EdgeKind.JUMP_ACROSS)
    assert (PLATFORM_GROUND, PLATFORM_PIT) in _edges(book, EdgeKind.DROP_DOWN)
    assert (PLATFORM_EAST, PLATFORM_LADDER_TOP) in _edges(book, EdgeKind.CLIMB_UP)


def test_bake_rejects_unreachable_and_too_far_edges() -> None:
    """150px 高台跳不上去（最大跳高 77px），必须有梯子才通——烘焙器不许“差不多就行”。"""
    book = baked_book()
    assert (PLATFORM_GROUND, PLATFORM_EAST_FAR) not in _edges(book, EdgeKind.JUMP_UP)
    assert (PLATFORM_EAST, PLATFORM_LADDER_TOP) not in _edges(book, EdgeKind.JUMP_UP)
    assert (PLATFORM_PIT, PLATFORM_GROUND) not in {
        key for key in _edges(book, EdgeKind.JUMP_UP) | _edges(book, EdgeKind.JUMP_ACROSS)
    }, "坑底到地面落差 80px 超过最大跳高，不得凭空生成回程边"


def test_every_jump_edge_window_lies_on_its_platforms() -> None:
    static = synthetic_map()
    book = baked_book()
    for edge in book.summary:
        spec = book.spec(edge.edge_id)
        assert spec is not None
        src = static.platform(spec.src_platform)
        dst = static.platform(spec.dst_platform)
        assert src is not None and dst is not None
        if spec.kind is EdgeKind.CLIMB_UP:
            continue
        lo, hi = spec.takeoff_window
        assert src.x1 - 1e-6 <= lo <= hi <= src.x2 + 1e-6
        lo, hi = spec.landing_range
        assert dst.x1 - 1e-6 <= lo <= hi <= dst.x2 + 1e-6


def test_jump_edges_carry_air_full_speed_precondition() -> None:
    """`air_control_accel` 未标定，必须靠前置条件把“全程满速”这个假设写在边上。"""
    book = baked_book()
    jump_specs = [
        spec for spec in book.specs.values() if spec.kind is EdgeKind.JUMP_ACROSS
    ]
    assert jump_specs
    for spec in jump_specs:
        assert spec.precondition.tag == PRECOND_AIR_FULL_SPEED
        details = dict(spec.precondition.details)
        assert details["air"] == "full_speed"
        assert spec.expected_airtime_sec > 0.0


def test_drop_down_timeout_is_not_shorter_than_its_own_sequence() -> None:
    book = baked_book()
    for spec in book.specs.values():
        if spec.kind is not EdgeKind.DROP_DOWN:
            continue
        assert spec.timeout_sec >= DROP_TOTAL_SEC, "下跳超时不得短于三段动作本身"
        assert spec.expected_airtime_sec >= DROP_TOTAL_SEC
        assert spec.can_drop_down is True
        assert spec.geom_key.startswith("drop_down|dy=")


def test_summary_and_spec_agree_on_shared_fields() -> None:
    book = baked_book()
    for edge in book.summary:
        spec = book.spec(edge.edge_id)
        assert spec is not None
        assert (spec.kind, spec.src_platform, spec.dst_platform) == (
            edge.kind,
            edge.src_platform,
            edge.dst_platform,
        )
        assert spec.timeout_sec == edge.timeout_sec
        assert spec.geom_key == edge.geom_key
        assert spec.dynamic_sensitivity == edge.dynamic_sensitivity


def test_edge_ids_are_unique() -> None:
    book = baked_book()
    ids = [edge.edge_id for edge in book.summary]
    assert len(ids) == len(set(ids))
    assert set(ids) == set(book.specs)


def test_physics_gate_rejects_missing_or_empty_inputs() -> None:
    static = synthetic_map()
    values = physics_values()
    for key in REQUIRED_PHYSICS_KEYS:
        broken = dict(values)
        broken.pop(key)
        with pytest.raises(BakeError, match="缺少必需物理字段"):
            bake_edge_book(static, physics=broken, physics_signature=physics_signature())
    with pytest.raises(BakeError, match="physics_signature 不得为空"):
        bake_edge_book(static, physics=values, physics_signature="   ")
    with pytest.raises(BakeError, match="不得包含"):
        bake_edge_book(static, physics=values, physics_signature="a|b")


def test_physics_change_changes_baked_windows() -> None:
    """同一张图换物理参数必须换出不同的窗口/滞空——否则指纹与路书就对不上了。"""
    static = synthetic_map()
    base = bake_edge_book(static, physics=physics_values(), physics_signature="sig-base")
    faster = physics_values()
    faster["max_speed"] = faster["max_speed"] * 1.5
    faster_book = bake_edge_book(static, physics=faster, physics_signature="sig-fast")
    base_edge = base.specs["jumpacross-2p-5p"]
    fast_edge = faster_book.specs["jumpacross-2p-5p"]
    assert fast_edge.takeoff_window != base_edge.takeoff_window
    assert fast_edge.timeout_sec <= base_edge.timeout_sec


def test_teleport_edges_appear_only_after_calibration() -> None:
    book = baked_book(teleport_dist=400.0)
    teleports = book.teleport_edges()
    assert teleports, "标定后必须真的生成传送边"
    for edge in teleports:
        assert edge.kind is EdgeKind.TELEPORT
        spec = book.spec(edge.edge_id)
        assert spec is not None
        assert spec.precondition.tag == PRECOND_TELEPORT_CALIBRATED


def test_safe_rest_spot_is_the_bridge() -> None:
    """只有窄桥满足“可达 + 有走/爬出边 + 没有任何离地出边”。"""
    book = baked_book()
    assert [spot.platform_id for spot in book.safe_rest_spots] == [PLATFORM_BRIDGE]
    spot = book.safe_rest_spots[0]
    bridge = synthetic_map().platform(PLATFORM_BRIDGE)
    assert bridge is not None
    assert spot.x == pytest.approx((bridge.x1 + bridge.x2) / 2.0)
    assert spot.y == pytest.approx(bridge.y)
    assert spot.kind == "rest"


# --------------------------------------------------------------------------------------
# 4. 寻路：确定性 / 不可达 / 拉黑
# --------------------------------------------------------------------------------------


def test_router_finds_path_across_the_map() -> None:
    book = baked_book()
    path = find_path(book, PLATFORM_GROUND, PLATFORM_EAST_FAR)
    assert path is not None and path
    assert path[-1].dst_platform == PLATFORM_EAST_FAR
    for edge in path:
        assert isinstance(edge.edge_id, str) and edge.edge_id


def test_router_returns_empty_tuple_when_already_there() -> None:
    book = baked_book()
    assert find_path(book, PLATFORM_GROUND, PLATFORM_GROUND) == ()
    assert next_edge(book, PLATFORM_GROUND, PLATFORM_GROUND) is None


def test_router_returns_none_for_unreachable_goal() -> None:
    book = baked_book()
    assert find_path(book, PLATFORM_PIT, PLATFORM_GROUND) is None, "坑底回不来，必须显式不可达"


def test_router_respects_blocked_edges_and_platforms() -> None:
    book = baked_book()
    blocked = frozenset({"jumpacross-2p-5p"})
    assert find_path(book, PLATFORM_EAST, PLATFORM_EAST_FAR, blocked_edges=blocked) is None
    assert (
        find_path(
            book, PLATFORM_GROUND, PLATFORM_EAST_FAR, blocked_platforms=frozenset({PLATFORM_EAST})
        )
        is None
    )


def test_router_is_deterministic() -> None:
    book = baked_book()
    first = find_path(book, PLATFORM_GROUND, PLATFORM_EAST_FAR)
    second = find_path(book, PLATFORM_GROUND, PLATFORM_EAST_FAR)
    assert first == second
    assert [edge.edge_id for edge in first or ()] == [edge.edge_id for edge in second or ()]


# --------------------------------------------------------------------------------------
# 5. 指纹绑定 / 退化分支（决策层与精力状态机依赖这两处，错了不会报错只会乱跑）
# --------------------------------------------------------------------------------------


def test_book_carries_physics_signature_and_build_time() -> None:
    """路书必须自带指纹与构建时间：指纹是“这本路书属于哪套物理”的唯一凭据。"""
    static = synthetic_map()
    book = bake_edge_book(
        static,
        physics=physics_values(),
        physics_signature="sig-abc",
        built_at=4321.5,
    )
    assert book.map_id == static.map_id
    assert book.physics_signature == "sig-abc"
    assert book.built_at == pytest.approx(4321.5)


def test_signature_is_trimmed_not_guessed() -> None:
    """首尾空白必须被裁掉：留空白会让同一次解析出的指纹与快照对不上，误判“物理已变”。"""
    book = bake_edge_book(
        synthetic_map(), physics=physics_values(), physics_signature="  sig-trim  "
    )
    assert book.physics_signature == "sig-trim"


def test_same_physics_different_signature_keeps_edges_but_changes_signature() -> None:
    """同物理不同签名：边可以完全一样，但指纹必须能区分（decision 靠它判“物理已变”）。"""
    static = synthetic_map()
    first = bake_edge_book(static, physics=physics_values(), physics_signature="sig-1")
    second = bake_edge_book(static, physics=physics_values(), physics_signature="sig-2")
    assert first.specs == second.specs
    assert first.summary == second.summary
    assert first.physics_signature != second.physics_signature


def test_safe_rest_spot_falls_back_when_no_platform_qualifies() -> None:
    """没有任何“想停就能停”的平台时必须退化到可达平台，否则精力耗竭后原地抽搐。

    构造：唯一的一条边是 drop_down（0→1），目标平台可达却没有走/爬出边，
    严格候选为空 —— 这正是退化分支必须存在的场景。
    """
    static = StaticMap(
        map_id="fallback-map",
        bounds=(0.0, 1000.0, 0.0, 1000.0),
        platforms=(
            Platform(platform_id=0, x1=0.0, x2=200.0, y=400.0),
            Platform(platform_id=1, x1=0.0, x2=200.0, y=480.0),
        ),
    )
    book = bake_edge_book(
        static, physics=physics_values(), physics_signature=physics_signature()
    )
    assert [edge.kind for edge in book.summary] == [EdgeKind.DROP_DOWN]
    assert [spot.platform_id for spot in book.safe_rest_spots] == [1], (
        "退化分支必须仍给出一个可达休息点"
    )


def test_teleport_below_min_distance_produces_no_edges() -> None:
    """标定值小于最小传送距离时不得生成贴脸传送边（只会把边表撑大）。"""
    assert baked_book(teleport_dist=1.0).teleport_edges() == ()
