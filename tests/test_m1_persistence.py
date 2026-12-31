"""M1.5：`ReplayRecord` 空指纹拒绝 + `runtime.persistence` 落盘分流。"""

from __future__ import annotations

import pytest

from core.contracts import ReplayRecord, RestState, SCHEMA_VERSION, WorldSnapshot
from runtime.persistence import (
    SKIP_UNWIRED_PHYSICS,
    PersistRouter,
    decide_persistence,
)
from world_model.inputs import SlowView, WorldModelConfig
from world_model.model import WorldModel

SIGNATURE = "13aa193348"


def _record(signature: object) -> ReplayRecord:
    return ReplayRecord(
        schema_version=SCHEMA_VERSION,
        session_id="s",
        snapshot_seq=1,
        captured_at=1.0,
        map_id="m",
        physics_signature=signature,  # type: ignore[arg-type]
        geom_key="jump_up|dx=0|dy=-64",
        dirty=False,
        dirty_reasons=(),
        energy=1.0,
        rest_state=RestState.ACTIVE,
        external_interference=False,
        rng_seed=7,
    )


def _snapshot(signature: str | None) -> WorldSnapshot:
    config = WorldModelConfig(bounds=(0.0, 1000.0, 0.0, 500.0), physics_signature=signature)
    model = WorldModel(config, map_id="m")
    return model.update_from_parts(
        map_id="m",
        now=1.0,
        slow=SlowView(captured_at=1.0, world_x=10.0, world_y=100.0, confidence=0.9),
    )


@pytest.mark.parametrize(
    "bad",
    ["", "   ", "\t\n", " \t \n ", None, 123],
    ids=["empty", "spaces", "tab-nl", "mixed-ws", "none", "int"],
)
def test_blank_or_non_str_signature_is_rejected(bad: object) -> None:
    """空指纹 = 不知道样本属于哪套物理参数，落盘后无法归桶也无法复现，必须入口拒绝。"""
    with pytest.raises(ValueError, match="physics_signature 必须是非空字符串"):
        _record(bad)


def test_signature_is_stripped() -> None:
    assert _record(f"  {SIGNATURE} ") .physics_signature == SIGNATURE


def test_stripped_signature_is_usable_as_bucket_prefix() -> None:
    """归一化后的指纹必须能直接做 M5 的分桶前缀（否则带空格的样本会自成孤桶）。"""
    from memory.geom_bucket import make_bucket_key

    record = _record(f"\t{SIGNATURE}  ")
    key = make_bucket_key(record.physics_signature, record.geom_key)
    assert key.startswith(f"{SIGNATURE}|")
    assert key.count("|") == 1 + record.geom_key.count("|")


def test_unwired_physics_writes_blackbox_only() -> None:
    snapshot = _snapshot(None)
    decision = decide_persistence(snapshot)
    assert decision.write_blackbox is True
    assert decision.write_replay is False
    assert decision.skip_reason == SKIP_UNWIRED_PHYSICS


def test_wired_physics_writes_both() -> None:
    decision = decide_persistence(_snapshot(SIGNATURE))
    assert decision.write_blackbox is True
    assert decision.write_replay is True
    assert decision.skip_reason is None


def test_router_skips_replay_and_counts_reason() -> None:
    blackbox: list[WorldSnapshot] = []
    replay: list[WorldSnapshot] = []

    class _Sink:
        def __init__(self, bucket: list[WorldSnapshot]) -> None:
            self.bucket = bucket

        def write(self, snapshot: WorldSnapshot) -> None:
            self.bucket.append(snapshot)

    router = PersistRouter(blackbox=_Sink(blackbox), replay=_Sink(replay))
    router.route(_snapshot(None))
    router.route(_snapshot(SIGNATURE))

    assert len(blackbox) == 2
    assert len(replay) == 1
    assert router.stats.frames == 2
    assert router.stats.replay_written == 1
    assert router.stats.replay_skipped == 1
    assert router.stats.skip_reasons[SKIP_UNWIRED_PHYSICS] == 1


def test_missing_replay_sink_is_recorded_not_silent() -> None:
    blackbox: list[WorldSnapshot] = []

    class _Sink:
        def write(self, snapshot: WorldSnapshot) -> None:
            blackbox.append(snapshot)

    router = PersistRouter(blackbox=_Sink(), replay=None)
    decision = router.route(_snapshot(SIGNATURE))
    assert decision.write_replay is False
    assert decision.skip_reason == "replay_sink_absent"
    assert router.stats.skip_reasons["replay_sink_absent"] == 1
    assert len(blackbox) == 1
