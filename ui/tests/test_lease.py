"""心跳租约自检：250ms 续租节奏、2500ms 宽限、busy 不抢占、释放与重连。"""

from __future__ import annotations

import dataclasses

import pytest

from config.timing import DASHBOARD_LEASE_GRACE_SEC
from ui.protocol.lease import (
    DASHBOARD_LEASE_RENEW_INTERVAL_SEC,
    LeaseClient,
    LeaseState,
)
from ui.protocol.messages import (
    CommandIdGenerator,
    CommandKind,
    EngineEvent,
    EventKind,
)


def _client() -> LeaseClient:
    return LeaseClient("lease-abc", ui_pid=4321, cmd_ids=CommandIdGenerator())


def _granted() -> EngineEvent:
    return EngineEvent(kind=EventKind.LEASE_GRANTED, payload={}, ts_mono_ns=0)


def _busy(reason: str = "另一个界面持有") -> EngineEvent:
    return EngineEvent(kind=EventKind.LEASE_BUSY, payload={"reason": reason}, ts_mono_ns=0)


def _held_client(now: float = 0.0) -> LeaseClient:
    client = _client()
    client.claim(now)
    assert client.handle_event(_granted(), now) is True
    assert client.state is LeaseState.HELD
    return client


# --------------------------------------------------------------------------------------
# 常量与构造
# --------------------------------------------------------------------------------------


def test_renew_interval_and_grace_match_spec() -> None:
    assert DASHBOARD_LEASE_RENEW_INTERVAL_SEC == 0.25
    assert DASHBOARD_LEASE_GRACE_SEC == 2.5


@pytest.mark.parametrize(
    "lease_id, pid",
    [("", 1), ("   ", 1), ("l", 0), ("l", -5), ("l", True)],
)
def test_client_rejects_bad_identity(lease_id: object, pid: object) -> None:
    with pytest.raises(ValueError):
        LeaseClient(lease_id, ui_pid=pid, cmd_ids=CommandIdGenerator())  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------
# claim / granted / busy
# --------------------------------------------------------------------------------------


def test_claim_builds_protocol_message_and_waits_for_grant() -> None:
    client = _client()
    message = client.claim(10.0)
    assert message.kind is CommandKind.LEASE_CLAIM
    assert dict(message.payload) == {"lease_id": "lease-abc", "ui_pid": 4321}
    assert client.state is LeaseState.CLAIMING
    assert message.ts_mono_ns == 10_000_000_000


def test_double_claim_is_rejected_while_held_or_pending() -> None:
    client = _client()
    client.claim(0.0)
    with pytest.raises(RuntimeError, match="等引擎回执"):
        client.claim(0.1)
    client.handle_event(_granted(), 0.2)
    with pytest.raises(RuntimeError, match="已被本界面持有"):
        client.claim(0.3)


def test_busy_means_no_preemption_and_reason_is_kept() -> None:
    client = _client()
    client.claim(0.0)
    assert client.handle_event(_busy("另一个界面持有租约"), 0.1) is True
    assert client.state is LeaseState.IDLE
    snapshot = client.snapshot(0.2)
    assert snapshot.busy_since == 0.1
    assert "另一个界面" in snapshot.busy_reason
    assert client.remaining_before_softstop(0.2) is None, "未持有时倒计时无意义"


# --------------------------------------------------------------------------------------
# 续租节奏
# --------------------------------------------------------------------------------------


def test_renew_is_not_sent_before_interval() -> None:
    client = _held_client(now=0.0)
    assert client.renew(0.0) is None
    assert client.renew(0.24) is None


def test_renew_is_sent_at_interval_and_sequence_increases() -> None:
    client = _held_client(now=0.0)
    first = client.renew(0.25)
    assert first is not None and first.kind is CommandKind.LEASE_RENEW
    assert dict(first.payload) == {"lease_id": "lease-abc", "seq": 1}
    assert client.renew(0.3) is None, "同一周期内不得重复续租"
    second = client.renew(0.5)
    assert second is not None and second.payload["seq"] == 2


def test_four_renews_fit_into_one_grace_window() -> None:
    client = _held_client(now=0.0)
    sent = [client.renew(step * DASHBOARD_LEASE_RENEW_INTERVAL_SEC) for step in range(1, 11)]
    assert all(message is not None for message in sent[:10])
    assert client.state is LeaseState.HELD, "持续续租期间不得被判失联"


# --------------------------------------------------------------------------------------
# 宽限与失联
# --------------------------------------------------------------------------------------


def test_grace_expiry_marks_lost_and_reports_zero_remaining() -> None:
    client = _held_client(now=0.0)
    client.renew(DASHBOARD_LEASE_RENEW_INTERVAL_SEC)
    still_ok = DASHBOARD_LEASE_RENEW_INTERVAL_SEC + DASHBOARD_LEASE_GRACE_SEC - 0.01
    assert client.poll(still_ok) is LeaseState.HELD
    assert client.remaining_before_softstop(still_ok) == pytest.approx(0.01)

    expired = DASHBOARD_LEASE_RENEW_INTERVAL_SEC + DASHBOARD_LEASE_GRACE_SEC + 0.01
    assert client.poll(expired) is LeaseState.LOST
    assert client.remaining_before_softstop(expired) is None


def test_lost_lease_stops_renewing_and_can_be_reclaimed() -> None:
    client = _held_client(now=0.0)
    assert client.poll(DASHBOARD_LEASE_GRACE_SEC + 1.0) is LeaseState.LOST
    assert client.renew(DASHBOARD_LEASE_GRACE_SEC + 1.0) is None, "失联后不得继续续租"

    message = client.claim(DASHBOARD_LEASE_GRACE_SEC + 2.0)
    assert message.kind is CommandKind.LEASE_CLAIM
    assert client.state is LeaseState.CLAIMING
    assert client.renew_seq == 0, "重新 claim 后续租序号必须从 0 开始"


def test_snapshot_is_immutable_view() -> None:
    client = _held_client(now=0.0)
    snapshot = client.snapshot(0.5)
    assert snapshot.is_held is True
    assert snapshot.lease_id == "lease-abc"
    with pytest.raises(dataclasses.FrozenInstanceError):
        snapshot.state = LeaseState.LOST  # type: ignore[misc]


# --------------------------------------------------------------------------------------
# 释放
# --------------------------------------------------------------------------------------


def test_release_is_sent_once_and_moves_to_idle() -> None:
    client = _held_client(now=0.0)
    message = client.release(1.0)
    assert message is not None and message.kind is CommandKind.LEASE_RELEASE
    assert client.state is LeaseState.IDLE
    assert client.release(1.1) is None, "重复释放不应再发包"


def test_engine_released_event_resets_state() -> None:
    client = _held_client(now=0.0)
    handled = client.handle_event(
        EngineEvent(kind=EventKind.LEASE_RELEASED, payload={}, ts_mono_ns=0), 0.1
    )
    assert handled is True
    assert client.state is LeaseState.IDLE


def test_unrelated_event_is_not_consumed() -> None:
    client = _held_client(now=0.0)
    handled = client.handle_event(
        EngineEvent(kind=EventKind.DIAG_PONG, payload={}, ts_mono_ns=0), 0.1
    )
    assert handled is False
    assert client.state is LeaseState.HELD


def test_lease_message_ids_are_unique_across_calls() -> None:
    client = _held_client(now=0.0)
    messages = [client.renew(0.25), client.renew(0.5), client.release(0.6)]
    ids = [m.cmd_id for m in messages if m is not None]
    assert len(ids) == len(set(ids)) == 3
