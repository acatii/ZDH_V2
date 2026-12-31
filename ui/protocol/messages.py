"""控制面消息（JSON 行协议）的纯数据层：编解码 + 校验 + ``cmd_id`` 生成。

对应 ``docs/UI_AND_OVERLAY_SPEC.md`` §3.2。本模块的三条硬规矩：

1. **零副作用**：不建连接、不开线程、不读时钟（时间由调用方注入 ``clock``）。
2. **构造即校验**：非法类型/越界 ``cmd_id``/未知命令名一律在构造期抛错，
   不允许“先收下再说”，否则错误会漂到引擎侧才炸。
3. **兼容方向单向**：本层只容忍“更新的引擎在负载里多塞了字段”（忽略未知键），
   但不接受比自己更新的协议版本——那说明客户端该升级了，猜解析只会更糟。

``cmd_id`` 与硬件层 ``cmd_id``（uint16）是**两套独立计数器空间**（spec §2.4），禁止复用。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Callable, Mapping

# 控制面协议版本：加字段可不变；语义变化必须 +1。
PROTOCOL_VERSION = 1

# uint32 上限：spec §3.2 明确 cmd_id 为 uint32 且单调自增。
CMD_ID_MAX = 0xFFFF_FFFF
# lease.renew 的 seq 同为 uint32 空间（只用于引擎侧识别“新的一次续租”）。
RENEW_SEQ_MAX = 0xFFFF_FFFF

# JSON 行协议的单行长度上限：超过即视为坏包，避免半截包把内存吃满。
MAX_LINE_BYTES = 64 * 1024


class ProtocolError(ValueError):
    """控制面消息不合法。所有文案按 spec §14 的「哪里错 + 为什么 + 怎么改」写。"""


class CommandKind(str, Enum):
    """UI → 引擎的命令名（spec §3.2 全表）。"""

    LEASE_CLAIM = "lease.claim"
    LEASE_RENEW = "lease.renew"
    LEASE_RELEASE = "lease.release"
    RUN_START = "run.start"
    RUN_PAUSE = "run.pause"
    ESTOP_TRIGGER = "estop.trigger"
    ESTOP_RESET = "estop.reset"
    CONFIG_PROPOSE = "config.propose"
    BLACKBOX_EXPORT = "blackbox.export"
    BOARD_SELFTEST = "board.selftest"
    DIAG_PING = "diag.ping"


class EventKind(str, Enum):
    """引擎 → UI 的反向消息名。"""

    LEASE_GRANTED = "lease.granted"
    LEASE_BUSY = "lease.busy"
    LEASE_RELEASED = "lease.released"
    RUN_STATE = "run.state"
    CONFIG_APPLIED = "config.applied"
    CONFIG_REJECTED = "config.rejected"
    CONFIG_PENDING = "config.pending"
    BLACKBOX_EXPORTED = "blackbox.exported"
    BLACKBOX_FAILED = "blackbox.failed"
    BOARD_SELFTEST_RESULT = "board.selftest.result"
    DIAG_PONG = "diag.pong"
    TASK_PROGRESS = "task.progress"


class RunState(str, Enum):
    """UI 侧运行态机（spec §3.4）；具体取值由引擎回传，UI 只显示不判定。"""

    IDLE = "IDLE"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    ESTOP_LATCHED = "ESTOP_LATCHED"


# --------------------------------------------------------------------------------------
# 负载校验规则：每个命令的必填键 + 允许类型（bool 不算 int，避免 True 被当 1 用）
# --------------------------------------------------------------------------------------

_ALLOWED_TYPES: Mapping[CommandKind, Mapping[str, tuple[type, ...]]] = {
    CommandKind.LEASE_CLAIM: {"lease_id": (str,), "ui_pid": (int,)},
    CommandKind.LEASE_RENEW: {"lease_id": (str,), "seq": (int,)},
    CommandKind.LEASE_RELEASE: {"lease_id": (str,)},
    CommandKind.RUN_START: {},
    CommandKind.RUN_PAUSE: {},  # reason 可选
    CommandKind.ESTOP_TRIGGER: {},
    CommandKind.ESTOP_RESET: {},
    CommandKind.CONFIG_PROPOSE: {"snapshot": (dict, Mapping), "version": (int,)},
    CommandKind.BLACKBOX_EXPORT: {"range": (dict, Mapping), "dest": (str,)},
    CommandKind.BOARD_SELFTEST: {},
    CommandKind.DIAG_PING: {},
}

# 各命令的可选键：给了就必须是声明的类型，不给不补默认值（避免 UI 替引擎猜语义）。
_OPTIONAL_TYPES: Mapping[CommandKind, Mapping[str, tuple[type, ...]]] = {
    CommandKind.RUN_PAUSE: {"reason": (str,)},
}


# --------------------------------------------------------------------------------------
# 冻结 / 解冻：契约层约定“收进来的负载是只读的”
# --------------------------------------------------------------------------------------


def _freeze_value(value: Any) -> Any:
    """把任意 JSON 值递归转成只读结构（dict → MappingProxyType，list → tuple）。"""
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(v) for v in value)
    return value


def _thaw_value(value: Any) -> Any:
    """冻结结构的反向操作，供 ``json.dumps`` 使用。"""
    if isinstance(value, Mapping):
        return {str(k): _thaw_value(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [_thaw_value(v) for v in value]
    if isinstance(value, Enum):
        return value.value
    return value


def _type_ok(value: Any, allowed: tuple[type, ...]) -> bool:
    """类型判定：``bool`` 不得冒充 ``int``（``True`` 当 pid/seq 是典型的静默错误）。"""
    if isinstance(value, bool) and bool not in allowed:
        return False
    return isinstance(value, allowed)


def _check_payload(
    kind: CommandKind,
    payload: Mapping[str, Any],
) -> None:
    """按命令名校验必填/可选键；错误文案直接说清“缺哪个、要什么类型”。"""
    required = _ALLOWED_TYPES[kind]
    optional = _OPTIONAL_TYPES.get(kind, {})
    for key, allowed in required.items():
        if key not in payload:
            raise ProtocolError(f"命令 {kind.value} 缺少必填字段 {key!r}（{_type_names(allowed)}）")
        if not _type_ok(payload[key], allowed):
            raise ProtocolError(
                f"命令 {kind.value} 的字段 {key!r} 类型不对："
                f"应为 {_type_names(allowed)}，实际 {type(payload[key]).__name__}"
            )
    for key, allowed in optional.items():
        if key in payload and not _type_ok(payload[key], allowed):
            raise ProtocolError(
                f"命令 {kind.value} 的字段 {key!r} 类型不对："
                f"应为 {_type_names(allowed)}，实际 {type(payload[key]).__name__}"
            )


def _type_names(allowed: tuple[type, ...]) -> str:
    return " / ".join(t.__name__ for t in allowed)


def _as_kind(raw: CommandKind | str) -> CommandKind:
    """把字符串归一化到枚举；未知命令名直接拒绝（禁止自造命令）。"""
    if isinstance(raw, CommandKind):
        return raw
    try:
        return CommandKind(raw)
    except ValueError as exc:
        known = ", ".join(k.value for k in CommandKind)
        raise ProtocolError(f"未知命令 {raw!r}；可用命令：{known}") from exc


def _as_event_kind(raw: EventKind | str) -> EventKind:
    if isinstance(raw, EventKind):
        return raw
    try:
        return EventKind(raw)
    except ValueError as exc:
        known = ", ".join(k.value for k in EventKind)
        raise ProtocolError(f"未知引擎事件 {raw!r}；可用事件：{known}") from exc


def now_ns(clock: Callable[[], float]) -> int:
    """单调秒 → 纳秒。

    时间戳统一从这里出：契约层的 ``*_at`` 是单调秒，控制面线格式是 ``ts_mono_ns``，
    两者必须同源，否则“命令发出时刻”和快照对不上，回放无法归因。
    """
    return int(round(float(clock()) * 1_000_000_000))


# --------------------------------------------------------------------------------------
# 命令（UI → 引擎）
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CommandMessage:
    """一条控制面命令。

    ``idem_key`` 是可选业务幂等键（如 ``config.propose:v7``）：引擎对**重复 cmd_id**
    必须幂等，``idem_key`` 只是让“换了 cmd_id 的同一意图”也能被识别。
    """

    cmd_id: int
    kind: CommandKind | str
    payload: Mapping[str, Any]
    ts_mono_ns: int
    idem_key: str | None = None
    protocol_version: int = PROTOCOL_VERSION

    def __post_init__(self) -> None:
        kind = _as_kind(self.kind)
        object.__setattr__(self, "kind", kind)
        if isinstance(self.cmd_id, bool) or not isinstance(self.cmd_id, int):
            raise ProtocolError(f"cmd_id 必须是整数，实际 {type(self.cmd_id).__name__}")
        if not 1 <= self.cmd_id <= CMD_ID_MAX:
            raise ProtocolError(
                f"cmd_id 必须在 1..{CMD_ID_MAX} 之间（0 保留为“未使用”），实际 {self.cmd_id}"
            )
        if isinstance(self.ts_mono_ns, bool) or not isinstance(self.ts_mono_ns, int):
            raise ProtocolError("ts_mono_ns 必须是整数纳秒")
        if self.ts_mono_ns < 0:
            raise ProtocolError(f"ts_mono_ns 不得为负: {self.ts_mono_ns}")
        if not isinstance(self.payload, Mapping):
            raise ProtocolError(f"payload 必须是对象，实际 {type(self.payload).__name__}")
        if self.idem_key is not None and (not isinstance(self.idem_key, str) or not self.idem_key):
            raise ProtocolError("idem_key 给了就必须是非空字符串")
        if not isinstance(self.protocol_version, int) or self.protocol_version < 1:
            raise ProtocolError("protocol_version 必须是 >=1 的整数")
        _check_payload(kind, self.payload)
        object.__setattr__(self, "payload", _freeze_value(self.payload))

    def to_line(self) -> str:
        """序列化成一行 JSON（含行尾 ``\\n``），供行协议直接写入管道/socket。"""
        body = {
            "v": self.protocol_version,
            "cmd_id": self.cmd_id,
            "kind": self.kind.value,
            "ts_mono_ns": self.ts_mono_ns,
            "payload": _thaw_value(self.payload),
        }
        if self.idem_key is not None:
            body["idem_key"] = self.idem_key
        try:
            text = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except ValueError as exc:
            raise ProtocolError(f"命令负载含无法序列化的值（NaN/Inf 等）：{exc}") from exc
        return text + "\n"

    @classmethod
    def parse_line(cls, line: str) -> CommandMessage:
        """解析一行命令；未知的顶层键忽略（向前兼容），版本更高则拒绝。"""
        obj = _loads_object(line, what="命令")
        version = obj.get("v", PROTOCOL_VERSION)
        if not isinstance(version, int) or version < 1:
            raise ProtocolError(f"命令头 v 必须是 >=1 的整数，实际 {version!r}")
        if version > PROTOCOL_VERSION:
            raise ProtocolError(
                f"引擎协议版本 v{version} 比界面支持的 v{PROTOCOL_VERSION} 更新，请升级客户端后再连接"
            )
        return cls(
            cmd_id=obj.get("cmd_id"),
            kind=obj.get("kind"),
            payload=obj.get("payload", {}),
            ts_mono_ns=obj.get("ts_mono_ns"),
            idem_key=obj.get("idem_key"),
            protocol_version=version,
        )


# --------------------------------------------------------------------------------------
# 事件（引擎 → UI）
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EngineEvent:
    """引擎回推的一条事件（心跳授予、运行态变化、配置回执……）。"""

    kind: EventKind | str
    payload: Mapping[str, Any]
    ts_mono_ns: int
    protocol_version: int = PROTOCOL_VERSION

    def __post_init__(self) -> None:
        kind = _as_event_kind(self.kind)
        object.__setattr__(self, "kind", kind)
        if isinstance(self.ts_mono_ns, bool) or not isinstance(self.ts_mono_ns, int):
            raise ProtocolError("事件 ts_mono_ns 必须是整数纳秒")
        if self.ts_mono_ns < 0:
            raise ProtocolError(f"事件 ts_mono_ns 不得为负: {self.ts_mono_ns}")
        if not isinstance(self.payload, Mapping):
            raise ProtocolError("事件 payload 必须是对象")
        object.__setattr__(self, "payload", _freeze_value(self.payload))
        if kind is EventKind.RUN_STATE:
            state = self.payload.get("state")
            try:
                RunState(state)
            except ValueError as exc:
                raise ProtocolError(
                    f"run.state 的 state 只能是 {[s.value for s in RunState]}，实际 {state!r}"
                ) from exc

    def to_line(self) -> str:
        body = {
            "v": self.protocol_version,
            "kind": self.kind.value,
            "ts_mono_ns": self.ts_mono_ns,
            "payload": _thaw_value(self.payload),
        }
        return (
            json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
        )

    @classmethod
    def parse_line(cls, line: str) -> EngineEvent:
        obj = _loads_object(line, what="事件")
        version = obj.get("v", PROTOCOL_VERSION)
        if not isinstance(version, int) or version < 1:
            raise ProtocolError(f"事件头 v 必须是 >=1 的整数，实际 {version!r}")
        if version > PROTOCOL_VERSION:
            raise ProtocolError(
                f"引擎事件版本 v{version} 比界面支持的 v{PROTOCOL_VERSION} 更新，请升级客户端"
            )
        return cls(
            kind=obj.get("kind"),
            payload=obj.get("payload", {}),
            ts_mono_ns=obj.get("ts_mono_ns"),
            protocol_version=version,
        )


# --------------------------------------------------------------------------------------
# 行解析公共部分
# --------------------------------------------------------------------------------------


def _loads_object(line: str, *, what: str) -> dict[str, Any]:
    """把一行文本解析成对象；不允许多行、不允许非对象、不允许超长。"""
    if not isinstance(line, str):
        raise ProtocolError(f"{what}行必须是字符串，实际 {type(line).__name__}")
    raw = line.rstrip("\r\n")
    if not raw:
        raise ProtocolError(f"{what}行为空：行协议要求每行一条完整 JSON")
    if "\n" in raw or "\r" in raw:
        raise ProtocolError(f"{what}行里含换行：一次只能解析一条，不能把多条拼在一起")
    if len(raw.encode("utf-8")) > MAX_LINE_BYTES:
        raise ProtocolError(f"{what}行超过 {MAX_LINE_BYTES} 字节上限，疑似坏包")
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"{what}行不是合法 JSON（第 {exc.pos} 个字符）：{exc.msg}") from exc
    if not isinstance(obj, dict):
        raise ProtocolError(f"{what}行必须是 JSON 对象，实际 {type(obj).__name__}")
    return obj


# --------------------------------------------------------------------------------------
# cmd_id 生成器
# --------------------------------------------------------------------------------------


class CommandIdGenerator:
    """单调自增的 uint32 ``cmd_id`` 发号器（UI 侧唯一发号处）。

    0 保留为“未使用”，因此从 1 开始；耗尽时直接抛错而不是回绕——
    回绕会让引擎的幂等表把新命令误判成旧命令。
    """

    __slots__ = ("_next", "_issued")

    def __init__(self, start: int = 1) -> None:
        if isinstance(start, bool) or not isinstance(start, int):
            raise ProtocolError("cmd_id 起始值必须是整数")
        if not 1 <= start <= CMD_ID_MAX:
            raise ProtocolError(f"cmd_id 起始值必须在 1..{CMD_ID_MAX}，实际 {start}")
        self._next = start
        self._issued = 0

    def next(self) -> int:
        """取下一个 ``cmd_id``；耗尽时抛 ``RuntimeError``（不可回绕）。"""
        if self._next > CMD_ID_MAX:
            raise RuntimeError(
                f"cmd_id 已耗尽（uint32 上限 {CMD_ID_MAX}）：请重启界面进程重新发号"
            )
        value = self._next
        self._next += 1
        self._issued += 1
        return value

    @property
    def issued(self) -> int:
        """已发出的条数，仅用于诊断与自检。"""
        return self._issued


__all__ = [
    "PROTOCOL_VERSION",
    "CMD_ID_MAX",
    "RENEW_SEQ_MAX",
    "MAX_LINE_BYTES",
    "ProtocolError",
    "CommandKind",
    "EventKind",
    "RunState",
    "CommandMessage",
    "EngineEvent",
    "CommandIdGenerator",
    "now_ns",
]
