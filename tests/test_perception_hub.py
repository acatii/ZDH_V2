"""Hub 编排测试：判空语义、复用帧、代数失效、相机候选、慢线新鲜度、回放确定性。

全部由 ``perception.synth`` 的内存帧驱动（CI 无真机可跑）。
关键断言围绕一条铁律：**读不到就 ``None``，绝不猜值**。
"""

from __future__ import annotations

import dataclasses

import numpy as np
import pytest

from perception.calib.loader import Calib, load_calib
from perception.hub import FIELD_KEYS, PerceptionHub
from perception.slow.detector import build_mob_detection
from perception.slow.worker import SlowStats
from perception.snapshot import MobView, PerceptionCalibError, Reason
from perception.synth import blank_scene, build_scene, make_frame


@pytest.fixture(scope="module")
def calib() -> Calib:
    return load_calib()


class _Frames:
    """可变帧源：测试随时替换 ``frame`` 字段来模拟下一帧。"""

    def __init__(self, frame=None) -> None:
        self.frame = frame

    def __call__(self):
        return self.frame


class _FakeSlow:
    """假的慢线：直接给定 ``MobView``，用于验证新鲜度与透传（不涉及模型）。"""

    backend_name = "stub"
    reason = None

    def __init__(self, view: MobView | None = None) -> None:
        self._view = view
        self.invalidated = 0

    def latest(self):
        return self._view

    def latest_buffs(self):
        return None, Reason.DISABLED

    def invalidate(self) -> None:
        self.invalidated += 1

    def stats(self):
        return SlowStats(runs=3, published=2, rate_hz=15.0, elapsed_ms_p95=6.0, last_reason=None)


def _tick_fields(snapshot) -> tuple:
    """用于确定性对比的字段子集（去掉与耗时相关的 health）。"""
    return (
        snapshot.captured_at,
        snapshot.hp,
        snapshot.mp,
        snapshot.cam,
        snapshot.minimap,
        snapshot.self_tag,
        snapshot.mobs,
        snapshot.anomalies.bits,
        snapshot.degraded.level,
        tuple(sorted((key, value.value) for key, value in snapshot.reasons.items())),
    )


def test_no_frame_returns_all_none(calib: Calib) -> None:
    source = _Frames(None)
    hub = PerceptionHub(calib, frame_source=source)
    snapshot = hub.tick(5.0)
    assert snapshot.hp is None and snapshot.mp is None and snapshot.cam is None
    assert snapshot.mobs is None and snapshot.mobs_age_ms(5.0) is None
    assert set(snapshot.reasons) == set(FIELD_KEYS)
    assert all(reason is Reason.NO_FRAME for reason in snapshot.reasons.values())
    assert snapshot.health.calib_hash == calib.hash
    assert snapshot.health.backend == "none"


def test_first_scene_reads_bars_minimap_and_tag(calib: Calib) -> None:
    source = _Frames(build_scene(calib, captured_at=1.0, frame_seq=0, hp=0.62, mp=0.9))
    hub = PerceptionHub(calib, frame_source=source)
    snapshot = hub.tick(1.001)

    assert snapshot.hp is not None and snapshot.hp.value == pytest.approx(0.62, abs=0.01)
    assert snapshot.mp is not None and snapshot.mp.value == pytest.approx(0.9, abs=0.02)
    assert snapshot.minimap is not None and snapshot.minimap.dots
    assert snapshot.self_tag is not None
    # 首帧没有参考图，相机必须判空而不是给 0
    assert snapshot.cam is None
    assert snapshot.reasons["cam"] in (Reason.LOW_CONF, Reason.MISSING_TERRAIN)
    # 慢线未接入：mobs 必须是 None（不是空元组）
    assert snapshot.mobs is None and snapshot.reasons["mobs"] is Reason.DISABLED
    # 场景正常，不应有异常位
    assert snapshot.anomalies.bits == 0


def test_camera_tracks_minimap_scroll(calib: Calib) -> None:
    source = _Frames(build_scene(calib, captured_at=1.0, frame_seq=0, minimap_offset=(0, 0)))
    hub = PerceptionHub(calib, frame_source=source)
    hub.tick(1.001)

    source.frame = build_scene(calib, captured_at=1.016, frame_seq=1, content_seq=1, minimap_offset=(6, 0))
    snapshot = hub.tick(1.017)
    assert snapshot.cam is not None
    assert snapshot.cam.source == "minimap"
    assert snapshot.cam.x == pytest.approx(-6.0, abs=2.0)
    assert "cam" not in snapshot.reasons


def test_stale_frame_reuses_conclusion_but_ages(calib: Calib) -> None:
    source = _Frames(build_scene(calib, captured_at=1.0, frame_seq=0, content_seq=7))
    hub = PerceptionHub(calib, frame_source=source)
    first = hub.tick(1.001)

    source.frame = build_scene(calib, captured_at=1.0, frame_seq=1, content_seq=7, stale=True)
    second = hub.tick(1.100)
    assert second.hp == first.hp  # 结论沿用
    assert second.captured_at == first.captured_at  # 采集时刻不刷新
    assert second.now == pytest.approx(1.100)  # 但年龄如实增长
    assert second.fast_age_ms(1.100) == pytest.approx(100.0, abs=1.0)


def test_generation_change_invalidates_camera(calib: Calib) -> None:
    source = _Frames(build_scene(calib, captured_at=1.0, frame_seq=0, content_seq=0))
    hub = PerceptionHub(calib, frame_source=source)
    hub.tick(1.001)
    source.frame = build_scene(calib, captured_at=1.016, frame_seq=1, content_seq=1, minimap_offset=(6, 0))
    assert hub.tick(1.017).cam is not None

    # 后端重建：坐标系可能已变 → 缓存全清，本轮相机必须判空
    source.frame = build_scene(
        calib, captured_at=1.032, frame_seq=2, content_seq=2, generation=2, minimap_offset=(12, 0)
    )
    snapshot = hub.tick(1.033)
    assert snapshot.cam is None


def test_resolution_mismatch_rejects_and_alerts(calib: Calib) -> None:
    """尺寸不符：全字段判空 + ``CALIB_MISMATCH`` + 明确告警（不静默降级成旧结论）。"""
    frame = make_frame(blank_scene(640, 360), captured_at=1.0)
    hub = PerceptionHub(calib, frame_source=_Frames(frame))
    snapshot = hub.tick(1.001)
    assert snapshot.hp is None and snapshot.cam is None and snapshot.mobs is None
    assert all(reason is Reason.CALIB_MISMATCH for reason in snapshot.reasons.values())
    alert = snapshot.calib_alert
    assert alert is not None
    # 告警码必须与 capture.safety.Trigger 同词，否则 UI 无法归并同一次事件
    assert alert.code == "resolution_changed"
    assert alert.expected_size == (1280, 720) and alert.actual_size == (640, 360)


def test_ensure_calibrated_refuses_wrong_dpi(calib: Calib) -> None:
    """启动期守卫：DPI 与标定不符必须直接抛，不允许带着错的 ROI 硬跑。"""
    hub = PerceptionHub(calib, frame_source=_Frames(None))
    hub.ensure_calibrated(build_scene(calib, captured_at=0.0))  # 正常帧不抛
    bad = make_frame(blank_scene(1280, 720), captured_at=0.0, dpi_scale=1.25)
    with pytest.raises(PerceptionCalibError) as info:
        hub.ensure_calibrated(bad)
    assert info.value.alert.code == "dpi_mismatch"
    assert info.value.alert.expected_dpi == pytest.approx(1.0)
    assert info.value.alert.actual_dpi == pytest.approx(1.25)


def test_dpi_mismatch_mid_run_reports_alert(calib: Calib) -> None:
    """运行中 DPI 变了：不硬跑，全字段判空 + ``dpi_mismatch`` 告警。"""
    frame = make_frame(blank_scene(1280, 720), captured_at=1.0, dpi_scale=1.5)
    hub = PerceptionHub(calib, frame_source=_Frames(frame))
    snapshot = hub.tick(1.001)
    assert snapshot.hp is None
    assert all(reason is Reason.CALIB_MISMATCH for reason in snapshot.reasons.values())
    assert snapshot.calib_alert is not None and snapshot.calib_alert.code == "dpi_mismatch"


def test_recovers_automatically_when_resolution_is_back(calib: Calib) -> None:
    source = _Frames(make_frame(blank_scene(640, 360), captured_at=1.0))
    hub = PerceptionHub(calib, frame_source=source)
    assert hub.tick(1.001).calib_alert is not None

    source.frame = build_scene(calib, captured_at=1.02, frame_seq=1, content_seq=1)
    snapshot = hub.tick(1.021)
    assert snapshot.calib_alert is None
    assert snapshot.hp is not None and snapshot.reasons.get("hp") is None


def test_torn_frame_reports_frame_torn(calib: Calib) -> None:
    good = build_scene(calib, captured_at=1.0)
    broken = dataclasses.replace(good, buf=memoryview(bytes(16)))
    hub = PerceptionHub(calib, frame_source=_Frames(broken))
    snapshot = hub.tick(1.001)
    assert all(reason is Reason.FRAME_TORN for reason in snapshot.reasons.values())


def test_snapshot_is_frozen_and_reasons_readonly(calib: Calib) -> None:
    hub = PerceptionHub(calib, frame_source=_Frames(build_scene(calib, captured_at=1.0)))
    snapshot = hub.tick(1.001)
    with pytest.raises(dataclasses.FrozenInstanceError):
        snapshot.hp = None  # type: ignore[misc]
    with pytest.raises(TypeError):
        snapshot.reasons["hp"] = Reason.LOW_CONF  # type: ignore[index]


def test_mobs_pass_through_with_age(calib: Calib) -> None:
    detection = build_mob_detection(mob_id=1, cls="snail", conf=0.8, bbox=(612.0, 421.0, 658.0, 470.0))
    view = MobView(
        mobs=(),
        detections=(detection,),
        source_seq=3,
        source_captured_at=1.0,
        produced_at=1.01,
        backend="stub",
    )
    slow = _FakeSlow(view)
    hub = PerceptionHub(calib, frame_source=_Frames(build_scene(calib, captured_at=1.0)), slow=slow)
    snapshot = hub.tick(1.05)
    assert snapshot.mobs is not None and snapshot.mobs.mobs == ()
    # 屏幕事实（bbox/anchor）必须原样透传给 world_model，不做二次加工
    assert snapshot.mobs.detections[0].bbox == (612.0, 421.0, 658.0, 470.0)
    assert snapshot.mobs.detections[0].anchor_px == (pytest.approx(635.0), pytest.approx(470.0))
    assert snapshot.mobs_age_ms(1.05) == pytest.approx(50.0, abs=1.0)
    assert snapshot.health.backend == "stub"
    assert snapshot.health.slow_ms_p95 == pytest.approx(6.0)


def test_mobs_expire_past_hard_limit(calib: Calib) -> None:
    view = MobView(mobs=(), source_seq=3, source_captured_at=0.0, produced_at=0.01, backend="stub")
    hub = PerceptionHub(
        calib, frame_source=_Frames(build_scene(calib, captured_at=1.0)), slow=_FakeSlow(view)
    )
    snapshot = hub.tick(2.0)  # 2 秒前的检测结果远超 stale_mobs_hard_ms
    assert snapshot.mobs is None and snapshot.reasons["mobs"] is Reason.STALE


def test_death_evidence_unlocks_zero_hp(calib: Calib) -> None:
    """灰屏 + 无名字标签 → 连续确认后允许 HP 读成 0.0（之前只能 AMBIGUOUS_EMPTY）。"""
    fast_sentinel = dataclasses.replace(
        calib, thresholds=dataclasses.replace(calib.thresholds, sentinel_period_frames=1)
    )
    gray = np.empty((720, 1280, 3), dtype=np.uint8)
    gray[:, :] = (128, 128, 128)  # 低饱和灰屏，且没有任何血条像素
    source = _Frames(make_frame(gray, captured_at=1.0, frame_seq=0, content_seq=0))
    hub = PerceptionHub(fast_sentinel, frame_source=source)

    first = hub.tick(1.001)
    assert first.hp is None and first.reasons["hp"] is Reason.AMBIGUOUS_EMPTY

    for index in range(1, 6):
        source.frame = make_frame(gray, captured_at=1.0 + index * 0.02, frame_seq=index, content_seq=index)
        snapshot = hub.tick(1.0 + index * 0.02 + 0.001)
    assert snapshot.hp is not None and snapshot.hp.value == 0.0
    assert snapshot.anomalies.bits != 0  # 死亡证据同时被上报


def test_replay_is_deterministic(calib: Calib) -> None:
    """同一串帧喂两个 hub，逐帧结论必须一致（回放对得齐）。"""
    source_a: list = []
    source_b: list = []

    def _run(sink: list):
        frames = _Frames(None)
        hub = PerceptionHub(calib, frame_source=frames)
        current = 0.0
        out = []
        for index in range(6):
            current += 0.016
            frames.frame = build_scene(
                calib,
                captured_at=current,
                frame_seq=index,
                content_seq=index,
                minimap_offset=(3 * index, 0),
                hp=0.7 - 0.05 * index,
            )
            out.append(_tick_fields(hub.tick(current + 0.001)))
        sink.append(out)

    _run(source_a)
    _run(source_b)
    assert source_a == source_b
