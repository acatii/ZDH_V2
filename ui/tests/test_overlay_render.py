"""Overlay B 档 Mock 自检：坐标/VR 框/怪物框、坐标缺失降级、录制读写。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ui.overlay.recording import (
    RECORDING_KIND,
    RecordingError,
    RecordingPlayer,
    dump_recording,
    load_recording,
)
from ui.overlay.renderer import (
    DRAW_BADGE,
    DRAW_DASHED_RECT,
    DRAW_HATCH,
    DRAW_LINE,
    DRAW_RECT,
    DRAW_TEXT,
    Canvas,
    DrawOp,
    OverlayRenderer,
    Tier,
    ViewTransform,
)
from ui.protocol.snapshot_codec import MobMark, Rect, WorldSnapshotSummary, summary_to_json
from ui.theme.tokens import MOB_UNKNOWN, VR_INTERACT, VR_VIEW

CANVAS = Canvas(1280.0, 720.0)


def _summary(
    *,
    mobs: tuple[MobMark, ...] = (),
    view_rect: Rect | None = None,
    interact_rect: Rect | None = None,
    vr_clamped: tuple[float | None, float | None] = (None, None),
    window_focused: bool = True,
    user_yielded: bool = False,
) -> WorldSnapshotSummary:
    return WorldSnapshotSummary(
        snapshot_seq=1,
        captured_at=1.0,
        map_id="map_0",
        window_focused=window_focused,
        user_yielded=user_yielded,
        world_x=100.0,
        world_y=540.0,
        vx=0.0,
        vy=0.0,
        cam_x=0.0,
        cam_y=0.0,
        platform_id=2,
        loc_source="fused",
        confidence=0.9,
        vr_clamped_x=vr_clamped[0],
        vr_clamped_y=vr_clamped[1],
        mobs=mobs,
        view_rect=view_rect,
        interact_rect=interact_rect,
    )


def _texts(ops: tuple[DrawOp, ...]) -> list[str]:
    return [op.text for op in ops if op.kind == DRAW_TEXT or op.kind == DRAW_BADGE]


def _kinds(ops: tuple[DrawOp, ...]) -> list[str]:
    return [op.kind for op in ops]


# --------------------------------------------------------------------------------------
# 坐标映射
# --------------------------------------------------------------------------------------


def test_view_transform_subtracts_camera_and_scales() -> None:
    transform = ViewTransform(cam_x=40.0, cam_y=10.0, scale=2.0)
    assert transform.to_client(140.0, 60.0) == (200.0, 100.0)


def test_vr_rects_are_client_pixels_and_not_camera_shifted() -> None:
    summary = _summary(
        view_rect=Rect(0.0, 0.0, 1280.0, 720.0),
        interact_rect=Rect(32.0, 96.0, 1180.0, 656.0),
    )
    ops = OverlayRenderer().render(summary, CANVAS)
    dashed = [op for op in ops if op.kind == DRAW_DASHED_RECT]
    solid = [op for op in ops if op.kind == DRAW_RECT]
    assert dashed and dashed[0].points == ((0.0, 0.0), (1280.0, 720.0))
    assert solid and solid[0].points == ((32.0, 96.0), (1180.0, 656.0))
    assert dashed[0].color == VR_VIEW and solid[0].color == VR_INTERACT


def test_vr_diff_region_is_hatched_once() -> None:
    summary = _summary(
        view_rect=Rect(0.0, 0.0, 100.0, 100.0),
        interact_rect=Rect(0.0, 0.0, 100.0, 100.0),
    )
    ops = OverlayRenderer().render(summary, CANVAS)
    assert DRAW_HATCH not in _kinds(ops), "两个框完全重合时不应画差异区"

    offset = _summary(
        view_rect=Rect(0.0, 0.0, 100.0, 100.0),
        interact_rect=Rect(10.0, 10.0, 90.0, 90.0),
    )
    ops = OverlayRenderer().render(offset, CANVAS)
    hatch = [op for op in ops if op.kind == DRAW_HATCH]
    assert len(hatch) == 1
    assert hatch[0].points == ((0.0, 0.0), (100.0, 100.0)), "差异区取外接矩形"


# --------------------------------------------------------------------------------------
# 缺数据时显式降级（不许报错、不许编造）
# --------------------------------------------------------------------------------------


def test_missing_vr_layer_is_explained_in_hud_not_crashed() -> None:
    ops = OverlayRenderer().render(_summary(), CANVAS)
    assert DRAW_DASHED_RECT not in _kinds(ops)
    assert any("VR 框：引擎未提供" in text for text in _texts(ops))


def test_vr_clamp_point_is_drawn_when_only_clamp_is_available() -> None:
    ops = OverlayRenderer().render(_summary(vr_clamped=(120.0, 540.0)), CANVAS)
    assert any("夹紧点" in text for text in _texts(ops))


def test_partial_vr_is_reported() -> None:
    ops = OverlayRenderer().render(_summary(view_rect=Rect(0.0, 0.0, 100.0, 100.0)), CANVAS)
    assert any("只提供了一侧" in text for text in _texts(ops))


def test_summary_none_yields_single_placeholder() -> None:
    ops = OverlayRenderer().render(None, CANVAS)
    assert len(ops) == 1
    assert "遥测未就绪" in ops[0].text


# --------------------------------------------------------------------------------------
# 怪物框：坐标缺失标灰打问号
# --------------------------------------------------------------------------------------


def test_mob_with_full_position_draws_box_and_label() -> None:
    ops = OverlayRenderer().render(
        _summary(mobs=(MobMark(1, 200.0, 500.0, 2, "snail", 0.9, 1.0),)), CANVAS
    )
    boxes = [op for op in ops if op.kind == DRAW_RECT]
    assert boxes, "坐标齐全的怪物必须画框"
    assert boxes[0].points == ((188.0, 488.0), (212.0, 512.0))
    assert "snail#1" in _texts(ops)


def test_mob_with_none_x_draws_dashed_line_and_question() -> None:
    ops = OverlayRenderer().render(
        _summary(mobs=(MobMark(2, None, 500.0, 2, "mushroom", 0.4, 1.0),)), CANVAS
    )
    assert DRAW_LINE in _kinds(ops)
    assert any("横向未知" in text for text in _texts(ops))


def test_mob_without_any_position_gets_gray_question_badge_and_never_raises() -> None:
    summary = _summary(mobs=(MobMark(3, None, None, -1, "slime", 0.2, 1.0),))
    ops = OverlayRenderer().render(summary, CANVAS)
    badges = [op for op in ops if op.kind == DRAW_BADGE]
    assert any(op.text == "?" for op in badges), "两维都不可信时必须打问号"
    gray = [op for op in badges if op.color == MOB_UNKNOWN]
    assert gray, "坐标不可信的标记必须是灰色"
    assert any("坐标不可信" in text for text in _texts(ops))
    assert DRAW_RECT not in _kinds(ops), "不得为未知坐标编造一个红框"


def test_mob_ordering_is_deterministic() -> None:
    mobs = (
        MobMark(9, 300.0, 500.0, 1, "a", 0.5, 1.0),
        MobMark(2, 100.0, 500.0, 1, "b", 0.5, 1.0),
    )
    first = OverlayRenderer().render(_summary(mobs=mobs), CANVAS)
    shuffled = OverlayRenderer().render(_summary(mobs=tuple(reversed(mobs))), CANVAS)
    assert first == shuffled, "绘制顺序必须只由数据决定，不随入参顺序抖"


# --------------------------------------------------------------------------------------
# 两档差异与状态提示
# --------------------------------------------------------------------------------------


def test_hud_tier_skips_debug_layers() -> None:
    summary = _summary(
        mobs=(MobMark(1, 200.0, 500.0, 2, "snail", 0.9, 1.0),),
        view_rect=Rect(0.0, 0.0, 100.0, 100.0),
        interact_rect=Rect(0.0, 0.0, 100.0, 100.0),
    )
    ops = OverlayRenderer().render(summary, CANVAS, tier=Tier.HUD)
    kinds = set(_kinds(ops))
    assert DRAW_RECT not in kinds and DRAW_DASHED_RECT not in kinds and DRAW_HATCH not in kinds
    assert DRAW_TEXT in kinds


def test_unfocused_and_yielded_are_visible_in_hud() -> None:
    ops = OverlayRenderer().render(
        _summary(window_focused=False, user_yielded=True), CANVAS
    )
    texts = " ".join(_texts(ops))
    assert "让权中" in texts and "用户让权中" in texts


def test_grid_is_opt_in_only() -> None:
    plain = OverlayRenderer().render(_summary(), CANVAS)
    grid = OverlayRenderer(show_grid=True).render(_summary(), CANVAS)
    assert len(grid) > len(plain)
    assert _kinds(grid).count(DRAW_LINE) > _kinds(plain).count(DRAW_LINE)


# --------------------------------------------------------------------------------------
# 录制序列读写
# --------------------------------------------------------------------------------------


def test_recording_roundtrip(tmp_path: Path) -> None:
    frames = (
        _summary(mobs=(MobMark(1, 10.0, 20.0, 1, "snail", 0.9, 1.0),)),
        _summary(mobs=(MobMark(2, None, None, -1, "slime", 0.3, 1.0),)),
    )
    path = dump_recording(tmp_path / "rec" / "a.jsonl", frames)
    loaded = load_recording(path)
    assert loaded == frames
    player = RecordingPlayer(loaded)
    assert len(player) == 2
    assert player.step().snapshot_seq == frames[1].snapshot_seq
    assert player.step(100).snapshot_seq == frames[1].snapshot_seq, "游标必须夹在两端"
    assert player.step(-100).snapshot_seq == frames[0].snapshot_seq


def test_recording_missing_header_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "noheader.jsonl"
    path.write_text(summary_to_json(_summary()) + "\n", encoding="utf-8")
    with pytest.raises(RecordingError, match="缺少录制头"):
        load_recording(path)


def test_recording_newer_version_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "future.jsonl"
    path.write_text(
        json.dumps({"kind": RECORDING_KIND, "recording_version": 99}) + "\n"
        + summary_to_json(_summary())
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(RecordingError, match="升级客户端"):
        load_recording(path)


def test_recording_without_frames_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "empty.jsonl"
    path.write_text(json.dumps({"kind": RECORDING_KIND, "recording_version": 1}) + "\n", encoding="utf-8")
    with pytest.raises(RecordingError, match="没有任何帧"):
        load_recording(path)


def test_recording_bad_line_reports_line_number(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    path.write_text(
        json.dumps({"kind": RECORDING_KIND, "recording_version": 1}) + "\n{broken\n",
        encoding="utf-8",
    )
    with pytest.raises(RecordingError, match="第 2 行"):
        load_recording(path)
