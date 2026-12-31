"""M1 验收测试（第二批）：单槽零积压、探测分歧、失焦/黑屏检出、双跑一致性、换图、坐标不可信。

覆盖指标（见 `docs/TEST_AND_EVAL_PLAN.md` §3）：
- M1-3  单槽容量恒为 1：写 100 帧零积压，读到的一定是最新帧；
- M1-6  `probe_y_disagreement` 逐帧量化，超阈 100% 报 `PROBE_DISAGREE`；
- M1-7  失焦 / 黑屏帧 100% 检出（亮度判据 + 采集链 + 世界模型三处对齐）；
- M1-9  同输入序列 + 同参数双跑 `WorldSnapshot` 逐帧 diff = 0；
- M1-10 换图 `MAP_CHANGED` ≤ 3 帧、只报一次、坐标系重锚；
- M1-11 `MobEntity.x/y is None` 原样透传，零 `None → 0` 静默转换；
- M0-2  `coerce_failcode` 未知码兜底（不抛异常、统一落 `UNKNOWN`）；
- M0-5  `ReplayRecord` 脏标记与原因一致性校验。

全部离线可跑：不建窗口、不开 GPU、不读真实时钟、不写盘。
M1-1 / M1-2 / M1-4 / M1-5 / M1-8（抓屏耗时、帧率、定位精度、VR 夹边、快慢线时延）
必须实机采集标定，不在本文件内伪造。
"""

from __future__ import annotations

import dataclasses

import pytest

from capture.backends.fake import FakeFrameSource, FakeOp, step
from capture.config import CaptureConfig
from capture.frame import BYTES_PER_PIXEL, BufferPool, FrameSurface
from capture.supervisor import CaptureCore, is_black_surface
from core.contracts import (
    SCHEMA_VERSION,
    FramePacket,
    LocSource,
    MobEntity,
    ReplayRecord,
    RestState,
)
from core.failcodes import FailCode, FailCodeAggregator, coerce_failcode
from core.slots import LatestSlot
from world_model.inputs import FastView, LocalizationInputs, PlatformSpan, SlowView, WorldModelConfig
from world_model.model import UNKNOWN_PLATFORM_ID, WorldModel

FRAME_DT = 1.0 / 60.0
BOUNDS = (-2000.0, 2000.0, -2000.0, 2000.0)


# --------------------------------------------------------------------------------------
# 构造工具
# --------------------------------------------------------------------------------------


def _config(**overrides: object) -> WorldModelConfig:
    base: dict[str, object] = {
        "bounds": BOUNDS,
        "platforms": (PlatformSpan(1, -600.0, 600.0, 0.0),),
        "spawn_x": 0.0,
        "spawn_y": 0.0,
    }
    base.update(overrides)
    return WorldModelConfig(**base)  # type: ignore[arg-type]


def _packet(seq: int, captured_at: float) -> FramePacket:
    return FramePacket(
        frame_seq=seq,
        captured_at=captured_at,
        width=1280,
        height=720,
        is_black=False,
        window_focused=True,
        source_name="fake",
    )


def _fast(
    now: float,
    *,
    screen_x: float | None = 100.0,
    screen_y: float | None = 200.0,
    cam_x: float | None = 0.0,
    cam_y: float | None = 0.0,
    confidence: float = 0.6,
) -> FastView:
    return FastView(
        captured_at=now,
        screen_x=screen_x,
        screen_y=screen_y,
        cam_x=cam_x,
        cam_y=cam_y,
        confidence=confidence,
    )


def _slow(
    now: float,
    *,
    world_x: float | None = None,
    world_y: float | None = None,
    platform_id: int | None = None,
    confidence: float = 0.9,
    mobs: tuple[MobEntity, ...] = (),
    mobs_observed: bool = False,
) -> SlowView:
    return SlowView(
        captured_at=now,
        world_x=world_x,
        world_y=world_y,
        platform_id=platform_id,
        confidence=confidence,
        mobs=mobs,
        mobs_observed=mobs_observed,
    )


def _inputs(
    now: float,
    *,
    map_id: str = "map_a",
    fast: FastView | None = None,
    slow: SlowView | None = None,
    focused: bool = True,
    yielded: bool = False,
) -> LocalizationInputs:
    return LocalizationInputs(
        map_id=map_id,
        now=now,
        frame_captured_at=now,
        window_focused=focused,
        fast=fast,
        slow=slow,
        user_yielded=yielded,
    )


def _surface(width: int = 16, height: int = 16, filler: int = 40) -> FrameSurface:
    """造一张确定性 BGRA8 像素图（与真实后端同结构，亮度判据走真实代码路径）。"""
    stride = width * BYTES_PER_PIXEL
    pool = BufferPool(1)
    buffer_id, buf = pool.acquire(stride * height)
    buf[: stride * height] = bytes((filler, filler, filler, 255)) * (width * height)
    return pool.surface(buffer_id, width, height, stride)


def _mob(mob_id: int, x: float | None, y: float | None, platform_id: int = 3) -> MobEntity:
    return MobEntity(
        mob_id=mob_id,
        x=x,
        y=y,
        platform_id=platform_id,
        cls="snail",
        conf=0.9,
        detected_at=0.0,
    )


# --------------------------------------------------------------------------------------
# M1-3 单槽写 100 帧零积压
# --------------------------------------------------------------------------------------


def test_m1_3_single_slot_never_backlogs_after_100_writes() -> None:
    """单槽容量恒为 1：写 100 帧后只留最后一帧，读到的一定是最新帧（不存在排队）。"""
    slot: LatestSlot[FramePacket] = LatestSlot("m1-3")
    assert slot.get() is None

    previous = None
    for seq in range(1, 101):
        written = _packet(seq, captured_at=seq * FRAME_DT)
        previous = slot.put(written)
        # 每次覆盖都拿回上一帧（可审计丢帧），版本单调 +1，且当前读到的就是刚写的那帧
        if seq == 1:
            assert previous is None
        else:
            assert previous is not None and previous.frame_seq == seq - 1
        assert slot.version == seq
        assert slot.get().frame_seq == seq  # type: ignore[union-attr]

    assert slot.get() is not None
    assert slot.get().frame_seq == 100  # type: ignore[union-attr]
    # 慢消费者只能在“读的那一刻”取到最新帧，永远拿不到 seq=99（已被覆盖，不会积压）
    overwritten = slot.put(_packet(101, captured_at=1.7))
    assert overwritten is not None and overwritten.frame_seq == 100


def test_m1_3_capture_chain_writes_exactly_one_frame_per_grab() -> None:
    """采集链每 grab 一次只产生一帧、只投一次单槽：版本号 == 抓取次数，无隐性队列。"""
    cfg = CaptureConfig()
    source = FakeFrameSource(cfg)
    core = CaptureCore([("fake", source)], cfg)
    source.open(cfg)
    slot: LatestSlot = LatestSlot("chain")

    now = 0.0
    for _ in range(100):
        now += FRAME_DT
        frame = core.feed(source.grab(16), now)
        assert frame is not None
        slot.put(frame)

    assert slot.version == 100
    latest = slot.get()
    assert latest is not None
    assert latest.packet.frame_seq == 100
    assert latest.stale is False


# --------------------------------------------------------------------------------------
# M1-6 probe_y_disagreement 超阈告警
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "dy, fused, flagged",
    [
        (0.0, True, False),  # 完全一致 → 融合
        (6.0, True, False),  # 恰好等于 agree 容差 → 仍算一致（边界）
        (6.1, False, False),  # 超过容差但未到报警阈值 → 记录分歧、按可信度选边
        (15.9, False, False),
        (16.0, False, False),  # 恰好等于报警阈值 → 仍不报（判据是 >）
        (16.1, False, True),  # 超过 → 必须报 PROBE_DISAGREE
        (40.0, False, True),
    ],
)
def test_m1_6_probe_disagreement_is_quantified_and_flagged(
    dy: float, fused: bool, flagged: bool
) -> None:
    cfg = _config()
    model = WorldModel(cfg, map_id="map_a")
    now = 0.1
    fast = _fast(now, screen_y=200.0, confidence=0.3)
    slow = _slow(now, world_x=100.0, world_y=200.0 + dy, platform_id=1, confidence=0.9)

    snap = model.update(_inputs(now, fast=fast, slow=slow))
    codes = model.drain_failcodes()

    assert snap.world.probe_y_disagreement == pytest.approx(dy)
    assert (FailCode.PROBE_DISAGREE in codes) is flagged
    if flagged:
        assert codes.count(FailCode.PROBE_DISAGREE) == 1
    else:
        assert codes == ()

    if fused:
        assert snap.world.loc_source == LocSource.FUSED
        # 融合按权重取中间值（fast_weight=0.5），不是简单丢一边
        assert snap.world.world_y == pytest.approx(200.0 + dy / 2.0)
    else:
        # 超容差时按可信度选边（slow 0.9 > fast 0.3），禁止“平均一下糊过去”
        assert snap.world.loc_source == LocSource.SLOW
        assert snap.world.world_y == pytest.approx(200.0 + dy)


def test_m1_6_over_threshold_alert_recall_is_100_percent() -> None:
    """100 帧持续超阈 ⇒ 100 次 PROBE_DISAGREE，零漏报。"""
    model = WorldModel(_config(), map_id="map_a")
    total = 0
    for i in range(100):
        now = 1.0 + i * FRAME_DT
        snap = model.update(
            _inputs(
                now,
                fast=_fast(now, screen_y=200.0, confidence=0.2),
                slow=_slow(now, world_x=100.0, world_y=240.0, platform_id=1, confidence=0.9),
            )
        )
        codes = model.drain_failcodes()
        assert snap.world.probe_y_disagreement == pytest.approx(40.0)
        assert codes.count(FailCode.PROBE_DISAGREE) == 1
        total += codes.count(FailCode.PROBE_DISAGREE)
    assert total == 100


# --------------------------------------------------------------------------------------
# M1-7 失焦 / 黑屏 100% 检出
# --------------------------------------------------------------------------------------


def test_m1_7_black_surface_luma_judge_recall_100_percent() -> None:
    """亮度判据：100 张全黑必判黑屏（召回 100%），100 张正常画面零误报。"""
    cfg = CaptureConfig()
    black_hits = sum(1 for _ in range(100) if is_black_surface(_surface(filler=0), cfg))
    bright_hits = sum(1 for _ in range(100) if is_black_surface(_surface(filler=180), cfg))
    assert black_hits == 100, "黑屏必须 100% 检出"
    assert bright_hits == 0, "正常画面不得误判为黑屏（误报要求 0）"


def test_m1_7_capture_chain_flags_black_and_bright_frames_correctly() -> None:
    """走真实采集链（假源喂真像素）：黑帧 100/100 标 True，亮帧 100/100 标 False。"""
    cfg = CaptureConfig()

    def _run(script: tuple, times: int) -> list[bool]:
        source = FakeFrameSource(cfg, script=script)
        core = CaptureCore([("fake", source)], cfg)
        source.open(cfg)
        flags: list[bool] = []
        now = 0.0
        for _ in range(times):
            now += FRAME_DT
            frame = core.feed(source.grab(16), now)
            assert frame is not None
            flags.append(frame.packet.is_black)
        return flags

    black_flags = _run((step(FakeOp.BLACK, times=100),), 100)
    assert black_flags == [True] * 100

    bright_flags = _run((step(FakeOp.NEW_FRAME, times=100),), 100)
    assert bright_flags == [False] * 100


def test_m1_7_focus_loss_detected_on_every_transition() -> None:
    """50 次失焦全部检出；持续失焦不重复刷码（避免聚合器被灌爆）。

    每帧都带有效快线定位：失焦不等于定位输入丢失，避免 SENSOR_LOST 混进来干扰断言。
    """
    model = WorldModel(_config(), map_id="map_a")
    now = 0.0
    losses = 0
    for _ in range(50):
        now += FRAME_DT
        snap = model.update(_inputs(now, fast=_fast(now), focused=False))
        assert snap.window_focused is False
        codes = model.drain_failcodes()
        assert codes == (FailCode.INPUT_UNFOCUSED,)
        losses += codes.count(FailCode.INPUT_UNFOCUSED)

        now += FRAME_DT
        model.update(_inputs(now, fast=_fast(now), focused=False))
        assert model.drain_failcodes() == (), "失焦状态持续期间不得反复报码"

        now += FRAME_DT
        snap = model.update(_inputs(now, fast=_fast(now), focused=True))
        assert snap.window_focused is True
        assert model.drain_failcodes() == ()
    assert losses == 50


def test_m1_7_user_yield_is_reported_once_per_transition() -> None:
    model = WorldModel(_config(), map_id="map_a")
    model.update(_inputs(0.0, fast=_fast(0.0), yielded=True))
    assert model.drain_failcodes() == (FailCode.USER_YIELDED,)
    model.update(_inputs(FRAME_DT, fast=_fast(FRAME_DT), yielded=True))
    assert model.drain_failcodes() == ()
    model.update(_inputs(2 * FRAME_DT, fast=_fast(2 * FRAME_DT), yielded=False))
    model.update(_inputs(3 * FRAME_DT, fast=_fast(3 * FRAME_DT), yielded=True))
    assert model.drain_failcodes() == (FailCode.USER_YIELDED,)


# --------------------------------------------------------------------------------------
# M1-9 同快照序列 + 同参数双跑：逐帧 diff = 0
# --------------------------------------------------------------------------------------


def _scenario_inputs(frames: int = 90) -> list[LocalizationInputs]:
    """构造一段覆盖各种分支的确定性输入序列（快线/慢线/分歧/丢失/夹边/传送/换焦点）。"""
    seq: list[LocalizationInputs] = []
    now = 0.0
    for i in range(frames):
        now = i * FRAME_DT
        phase = i // 10  # 每 10 帧一种场景
        if phase == 0:  # 只有快线
            seq.append(_inputs(now, fast=_fast(now, screen_x=100.0 + i, confidence=0.6)))
        elif phase == 1:  # 双线一致 → 融合
            seq.append(
                _inputs(
                    now,
                    fast=_fast(now, screen_x=100.0 + i, confidence=0.6),
                    slow=_slow(now, world_x=100.0 + i, world_y=200.0, platform_id=1),
                )
            )
        elif phase == 2:  # 小分歧 → 记录不报警
            seq.append(
                _inputs(
                    now,
                    fast=_fast(now, screen_y=200.0),
                    slow=_slow(now, world_y=210.0, confidence=0.9),
                )
            )
        elif phase == 3:  # 大分歧 → PROBE_DISAGREE
            seq.append(
                _inputs(
                    now,
                    fast=_fast(now, screen_y=200.0),
                    slow=_slow(now, world_y=250.0, confidence=0.9),
                )
            )
        elif phase == 4:  # 双线全无 → 死推算 / SENSOR_LOST
            seq.append(_inputs(now))
        elif phase == 5:  # 只有慢线
            seq.append(_inputs(now, slow=_slow(now, world_x=300.0, world_y=0.0, platform_id=1)))
        elif phase == 6:  # 越界 → VR 夹边 + BOUNDS_REJECTED
            seq.append(_inputs(now, slow=_slow(now, world_x=300.0, world_y=9999.0, platform_id=1)))
        elif phase == 7:  # 传送（单帧跳 900px）
            seq.append(_inputs(now, slow=_slow(now, world_x=1200.0, world_y=0.0, confidence=0.8)))
        elif phase == 8:  # 怪物坐标不可信（None）
            seq.append(
                _inputs(
                    now,
                    slow=_slow(
                        now,
                        world_x=1200.0,
                        world_y=0.0,
                        mobs=(_mob(1, None, 10.0), _mob(2, 10.0, None)),
                        mobs_observed=True,
                    ),
                )
            )
        else:  # 失焦 / 让权 / 回焦
            seq.append(_inputs(now, focused=(i % 4 != 0), yielded=(i % 8 == 0)))
    return seq


def test_m1_9_double_run_produces_identical_snapshots() -> None:
    """同一输入序列 + 同一配置 ⇒ 两遍 `WorldSnapshot` 逐帧完全相等、失效码序列相同。"""
    inputs = _scenario_inputs()
    assert len(inputs) == 90

    def _run() -> tuple[list, list[tuple[FailCode, ...]]]:
        model = WorldModel(_config(), map_id="map_a")
        snapshots = []
        codes_per_frame = []
        for item in inputs:
            snapshots.append(model.update(item))
            codes_per_frame.append(model.drain_failcodes())
        return snapshots, codes_per_frame

    run_a, codes_a = _run()
    run_b, codes_b = _run()

    assert len(run_a) == len(run_b) == 90
    diff = [i for i, (a, b) in enumerate(zip(run_a, run_b)) if a != b]
    assert diff == [], f"第 {diff[:5]} 帧不一致（回放已分叉）"
    assert codes_a == codes_b
    # 每帧序号严格递增，逐帧可比
    assert [s.snapshot_seq for s in run_a] == list(range(1, 91))


def test_m1_9_snapshot_sequence_covers_key_branches() -> None:
    """确认这段场景真的走到了各分支（否则 diff=0 只是“两边都没跑”）。"""
    model = WorldModel(_config(), map_id="map_a")
    snapshots = [model.update(item) for item in _scenario_inputs()]
    sources = {s.world.loc_source for s in snapshots}
    assert LocSource.FUSED in sources
    assert LocSource.FAST in sources
    assert LocSource.SLOW in sources
    assert LocSource.DEAD_RECKON in sources
    assert any(not s.world.bounds_valid for s in snapshots), "必须触发过 VR 夹边"
    assert any(s.world.teleport_expected for s in snapshots), "必须触发过传送判定"
    assert any(s.mobs_age_ms is not None for s in snapshots)


# --------------------------------------------------------------------------------------
# M1-10 换图：MAP_CHANGED ≤ 3 帧
# --------------------------------------------------------------------------------------


def test_m1_10_map_change_detected_within_three_frames_and_reanchored() -> None:
    model = WorldModel(_config(spawn_x=321.0), map_id="map_a")
    for i in range(3):
        model.update(_inputs(i * FRAME_DT, fast=_fast(i * FRAME_DT)))
    model.drain_failcodes()

    frames_used = 0
    codes: tuple[FailCode, ...] = ()
    snap = None
    for i in range(3):
        now = 1.0 + i * FRAME_DT
        snap = model.update(
            _inputs(
                now,
                map_id="map_b",
                slow=_slow(now, world_x=300.0, world_y=50.0, platform_id=7, confidence=0.9),
            )
        )
        frames_used += 1
        codes = model.drain_failcodes()
        if FailCode.MAP_CHANGED in codes:
            break

    assert frames_used <= 3, f"MAP_CHANGED 用了 {frames_used} 帧，超过 M1-10 的 3 帧门限"
    assert codes.count(FailCode.MAP_CHANGED) == 1
    assert snap is not None
    assert snap.map_id == "map_b"
    # 坐标系重锚到本帧慢线探针，且速度清零（否则第一帧就“瞬移”）
    assert (snap.world.world_x, snap.world.world_y) == (300.0, 50.0)
    assert snap.world.vx == 0.0 and snap.world.vy == 0.0
    assert snap.world.platform_id == 7

    for i in range(5):
        now = 2.0 + i * FRAME_DT
        model.update(
            _inputs(now, map_id="map_b", slow=_slow(now, world_x=300.0, world_y=50.0, platform_id=7))
        )
        assert FailCode.MAP_CHANGED not in model.drain_failcodes(), "同一张图不得反复报换图"


def test_m1_10_map_change_without_probe_falls_back_to_spawn() -> None:
    model = WorldModel(_config(spawn_x=700.0, spawn_y=120.0), map_id="map_a")
    model.update(_inputs(0.0, fast=_fast(0.0)))
    model.drain_failcodes()

    snap = model.update(_inputs(FRAME_DT, map_id="map_b"))
    codes = model.drain_failcodes()
    assert FailCode.MAP_CHANGED in codes
    assert (snap.world.world_x, snap.world.world_y) == (700.0, 120.0)
    assert snap.world.loc_source == LocSource.NONE
    assert snap.world.confidence == 0.0
    assert snap.world.platform_id == UNKNOWN_PLATFORM_ID


# --------------------------------------------------------------------------------------
# M1-11 MobEntity.x/y is None：原样透传，零 None→0 静默转换
# --------------------------------------------------------------------------------------


def test_m1_11_none_coordinates_never_silently_become_zero() -> None:
    """注入 100 次不可信坐标：`None` 必须原样透传，绝不被补成 0。"""
    model = WorldModel(_config(), map_id="map_a")
    cases: list[tuple[float | None, float | None]] = [
        (None, 100.0),
        (100.0, None),
        (None, None),
    ]
    injected = 0
    for i in range(100):
        x, y = cases[i % len(cases)]
        now = i * FRAME_DT
        snap = model.update(
            _inputs(
                now,
                slow=_slow(
                    now,
                    world_x=0.0,
                    world_y=0.0,
                    platform_id=1,
                    mobs=(_mob(i, x, y),),
                    mobs_observed=True,
                ),
            )
        )
        got = snap.mobs[0]
        assert got.x == x and got.y == y, f"第 {i} 次注入的 None 被改写: {(got.x, got.y)}"
        # 平台密度只依赖 platform_id，不读 x/y：坐标不可信也不影响“这层有怪”的事实
        assert snap.platform_mob_density == {3: 1.0}
        injected += 1
    assert injected == 100


def test_m1_11_none_coordinates_fail_loudly_downstream() -> None:
    """下游若忘了判空，算术必须直接 TypeError，不能算出个错落点。"""
    model = WorldModel(_config(), map_id="map_a")
    snap = model.update(
        _inputs(
            0.0,
            slow=_slow(
                0.0,
                world_x=0.0,
                world_y=0.0,
                mobs=(_mob(1, None, None),),
                mobs_observed=True,
            ),
        )
    )
    mob = snap.mobs[0]
    assert mob.x is None and mob.y is None
    with pytest.raises(TypeError):
        _ = mob.x + 1.0  # type: ignore[operator]
    with pytest.raises(TypeError):
        _ = abs(mob.y - 10.0)  # type: ignore[operator]


def test_m1_11_mobs_unknown_versus_empty_is_distinguishable() -> None:
    """`mobs=()` 配 `mobs_age_ms=None` 才是“未知”，不许冒充“清图完成”。"""
    model = WorldModel(_config(), map_id="map_a")
    unseen = model.update(_inputs(0.0, slow=_slow(0.0, world_x=0.0, world_y=0.0)))
    assert unseen.mobs == () and unseen.mobs_age_ms is None

    seen_empty = model.update(
        _inputs(
            FRAME_DT,
            slow=_slow(FRAME_DT, world_x=0.0, world_y=0.0, mobs_observed=True, mobs=()),
        )
    )
    assert seen_empty.mobs == ()
    assert seen_empty.mobs_age_ms == pytest.approx(0.0)


# --------------------------------------------------------------------------------------
# M0-2 coerce_failcode 未知码兜底
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        (FailCode.STUCK, FailCode.STUCK),
        ("STUCK", FailCode.STUCK),
        ("  STUCK  ", FailCode.STUCK),
        ("stuck", FailCode.STUCK),
        ("Map_Changed", FailCode.MAP_CHANGED),
        ("", FailCode.UNKNOWN),
        ("   ", FailCode.UNKNOWN),
        ("NOT_A_REAL_CODE", FailCode.UNKNOWN),
        (None, FailCode.UNKNOWN),
        (123, FailCode.UNKNOWN),
        (3.5, FailCode.UNKNOWN),
        (object(), FailCode.UNKNOWN),
        (b"STUCK", FailCode.UNKNOWN),
    ],
)
def test_m0_2_coerce_failcode_never_raises(raw: object, expected: FailCode) -> None:
    """边界转换必须收敛到枚举：未知一律 UNKNOWN，绝不抛异常打断 60Hz 闭环。"""
    assert coerce_failcode(raw) is expected


def test_m0_2_coerced_unknown_flows_into_aggregator() -> None:
    agg = FailCodeAggregator(window_minutes=1)
    agg.record(coerce_failcode("SOMETHING_NEW"), ts_sec=0.0)
    agg.record(coerce_failcode(None), ts_sec=0.0)
    agg.record(coerce_failcode("stuck"), ts_sec=0.0)
    assert agg.snapshot(0.0) == {FailCode.UNKNOWN: 2, FailCode.STUCK: 1}


# --------------------------------------------------------------------------------------
# M0-2 接线复核：runtime/adapters.failcodes_from_snapshot 是边界转换的唯一调用点
# --------------------------------------------------------------------------------------


class _BrokenNames:
    """模拟对端实现变化：names() 直接抛异常，适配层必须吞掉而不是打断主循环。"""

    def names(self):
        raise RuntimeError("peer changed its shape")


def _fake_perception(degraded_reasons, anomaly_names, reason_values) -> object:
    class _Snap:
        pass

    snap = _Snap()
    snap.degraded = type("D", (), {"reasons": degraded_reasons})()
    snap.anomalies = type("A", (), {"names": lambda self=None: list(anomaly_names)})()
    snap.reasons = {"r": type("V", (), {"value": value})() for value in reason_values}
    return snap


def test_m0_2_wiring_converts_diagnostic_names_in_first_seen_order() -> None:
    """边界接线：诊断名 → FailCode，去重保序（回放可复现）。"""
    from runtime.adapters import failcodes_from_snapshot

    snap = _fake_perception(
        degraded_reasons=["SENSOR_LOST", "low_contrast"],
        anomaly_names=["MAP_CHANGED", "low_contrast"],
        reason_values=["stuck"],
    )
    assert failcodes_from_snapshot(snap) == (
        FailCode.SENSOR_LOST,
        FailCode.MAP_CHANGED,
        FailCode.STUCK,
    )


def test_m0_2_wiring_drops_unknown_noise_instead_of_alarming() -> None:
    """无法归类的诊断名不得冒充 `UNKNOWN` 报警（否则聚合器被噪声淹掉）。"""
    from runtime.adapters import failcodes_from_snapshot

    snap = _fake_perception(
        degraded_reasons=["low_contrast", "roi_clipped"],
        anomaly_names=["nametag_missing"],
        reason_values=["blur"],
    )
    assert failcodes_from_snapshot(snap) == ()


def test_m0_2_wiring_survives_broken_or_missing_snapshot() -> None:
    """对端结构变化/无快照都不得抛错：返回空元组，主循环继续跑。"""
    from runtime.adapters import failcodes_from_snapshot

    assert failcodes_from_snapshot(None) == ()

    class _Snap:
        degraded = None
        anomalies = _BrokenNames()
        reasons = None

    assert failcodes_from_snapshot(_Snap()) == ()


# --------------------------------------------------------------------------------------
# M0-5 ReplayRecord 脏标记一致性
# --------------------------------------------------------------------------------------


def _record(*, dirty: bool, reasons: tuple[str, ...]) -> ReplayRecord:
    return ReplayRecord(
        schema_version=SCHEMA_VERSION,
        session_id="s1",
        snapshot_seq=1,
        captured_at=1.0,
        map_id="map_0",
        physics_signature="abcdef0123",
        geom_key="jump_up|dx=128|dy=0",
        dirty=dirty,
        dirty_reasons=reasons,
        energy=0.8,
        rest_state=RestState.ACTIVE,
        external_interference=False,
        rng_seed=1234,
    )


def test_m0_5_dirty_flag_and_reasons_must_agree() -> None:
    """脏标记与原因是同一件事的两面：两种不一致组合都必须构造期拒绝。"""
    clean = _record(dirty=False, reasons=())
    assert clean.dirty is False and clean.dirty_reasons == ()

    dirty = _record(dirty=True, reasons=(FailCode.SERIAL_DISCONNECT.value,))
    assert dirty.dirty is True and dirty.dirty_reasons == ("SERIAL_DISCONNECT",)

    with pytest.raises(ValueError, match="dirty_reasons 不得为空"):
        _record(dirty=True, reasons=())
    with pytest.raises(ValueError, match="必须为空"):
        _record(dirty=False, reasons=("SERIAL_DISCONNECT",))


def test_m0_5_dirty_reasons_are_frozen() -> None:
    record = _record(dirty=True, reasons=("A", "B"))
    assert isinstance(record.dirty_reasons, tuple)
    with pytest.raises(dataclasses.FrozenInstanceError):
        record.dirty = False  # type: ignore[misc]
