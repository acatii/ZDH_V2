"""控制面消息自检：编解码闭环、cmd_id 发号、非法负载拒绝、版本方向。"""

from __future__ import annotations

import json

import pytest

from ui.protocol.messages import (
    CMD_ID_MAX,
    PROTOCOL_VERSION,
    CommandIdGenerator,
    CommandKind,
    CommandMessage,
    EngineEvent,
    EventKind,
    ProtocolError,
    RunState,
    now_ns,
)


def _command(**overrides: object) -> CommandMessage:
    base: dict[str, object] = {
        "cmd_id": 1,
        "kind": CommandKind.LEASE_CLAIM,
        "payload": {"lease_id": "L1", "ui_pid": 4321},
        "ts_mono_ns": 1_000,
    }
    base.update(overrides)
    return CommandMessage(**base)  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------
# 编解码闭环
# --------------------------------------------------------------------------------------


def test_command_roundtrip_through_json_line() -> None:
    original = _command()
    line = original.to_line()
    assert line.endswith("\n") and line.count("\n") == 1, "一条命令必须恰好占一行"

    parsed = CommandMessage.parse_line(line)
    assert parsed == original
    assert parsed.kind is CommandKind.LEASE_CLAIM
    assert dict(parsed.payload) == {"lease_id": "L1", "ui_pid": 4321}


def test_command_payload_is_read_only_after_construction() -> None:
    command = _command()
    with pytest.raises(TypeError):
        command.payload["ui_pid"] = 1  # type: ignore[index]


def test_event_roundtrip_and_run_state_validation() -> None:
    event = EngineEvent(
        kind=EventKind.RUN_STATE,
        payload={"state": RunState.PAUSED.value, "reason": "lease_lost"},
        ts_mono_ns=123,
    )
    parsed = EngineEvent.parse_line(event.to_line())
    assert parsed.kind is EventKind.RUN_STATE
    assert parsed.payload["state"] == "PAUSED"


def test_run_state_rejects_unknown_state() -> None:
    with pytest.raises(ProtocolError, match="run.state"):
        EngineEvent(kind=EventKind.RUN_STATE, payload={"state": "SLEEPING"}, ts_mono_ns=1)


# --------------------------------------------------------------------------------------
# cmd_id：单调、不可回绕
# --------------------------------------------------------------------------------------


def test_cmd_id_is_monotonic_and_counts() -> None:
    ids = CommandIdGenerator()
    values = [ids.next() for _ in range(5)]
    assert values == [1, 2, 3, 4, 5]
    assert ids.issued == 5


def test_cmd_id_exhaustion_raises_instead_of_wrapping() -> None:
    ids = CommandIdGenerator(start=CMD_ID_MAX)
    assert ids.next() == CMD_ID_MAX
    with pytest.raises(RuntimeError, match="耗尽"):
        ids.next()


@pytest.mark.parametrize("start", [0, -1, CMD_ID_MAX + 1, True])
def test_cmd_id_generator_rejects_bad_start(start: object) -> None:
    with pytest.raises(ProtocolError):
        CommandIdGenerator(start=start)  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------
# 非法输入一律构造期拒绝
# --------------------------------------------------------------------------------------


def test_unknown_command_name_is_rejected() -> None:
    with pytest.raises(ProtocolError, match="未知命令"):
        _command(kind="run.explode")


def test_missing_required_payload_field_is_rejected() -> None:
    with pytest.raises(ProtocolError, match="lease_id"):
        _command(payload={"ui_pid": 1})


def test_bool_is_not_accepted_as_int_pid() -> None:
    with pytest.raises(ProtocolError, match="ui_pid"):
        _command(payload={"lease_id": "L1", "ui_pid": True})


@pytest.mark.parametrize("cmd_id", [0, -3, CMD_ID_MAX + 1, 1.5, "7"])
def test_cmd_id_out_of_range_is_rejected(cmd_id: object) -> None:
    with pytest.raises(ProtocolError, match="cmd_id"):
        _command(cmd_id=cmd_id)


def test_multiple_json_objects_in_one_line_are_rejected() -> None:
    with pytest.raises(ProtocolError, match="换行"):
        CommandMessage.parse_line('{"cmd_id":1}\n{"cmd_id":2}\n')


def test_malformed_json_line_is_rejected_with_position() -> None:
    with pytest.raises(ProtocolError, match="不是合法 JSON"):
        CommandMessage.parse_line("{oops}")


def test_newer_protocol_version_asks_client_to_upgrade() -> None:
    body = {
        "v": PROTOCOL_VERSION + 1,
        "cmd_id": 1,
        "kind": CommandKind.RUN_START.value,
        "ts_mono_ns": 1,
        "payload": {},
    }
    with pytest.raises(ProtocolError, match="升级"):
        CommandMessage.parse_line(json.dumps(body))


def test_unknown_top_level_keys_are_ignored_for_forward_compat() -> None:
    body = {
        "v": PROTOCOL_VERSION,
        "cmd_id": 9,
        "kind": CommandKind.RUN_START.value,
        "ts_mono_ns": 5,
        "payload": {},
        "future_field": {"x": 1},
    }
    parsed = CommandMessage.parse_line(json.dumps(body))
    assert parsed.cmd_id == 9


def test_now_ns_uses_injected_clock_only() -> None:
    assert now_ns(lambda: 1.5) == 1_500_000_000
    assert now_ns(lambda: 0.0) == 0
