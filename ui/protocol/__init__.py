"""``ui.protocol``：UI ⇄ 引擎的薄协议层（纯数据结构 + 校验，零 IO / 零线程）。

对外只暴露四件事（对应 M1 骨架的三块交付）：

- ``messages``：控制面 JSON 行协议、命令/事件枚举、``cmd_id`` 发号器；
- ``lease``：唯一心跳租约客户端（250ms 续租、2500ms 宽限）；
- ``telemetry``：遥测共享内存只读消费（seqlock + 10Hz 合并 + 订阅计数）；
- ``snapshot_codec``：``WorldSnapshot`` 摘要形状与 JSON 编解码（唯一一份解析），
  含 M2 的只读字段 ``CurrentEdge`` / ``DecisionState`` / 精力剩余 / 参数账单一行文本。

本包**不允许** import ``ui.overlay`` / ``ui.views``，也不允许 import PySide6：
协议层必须能在无 Qt、无引擎进程的环境下跑自检。
"""

from __future__ import annotations

from ui.protocol.lease import (
    DASHBOARD_LEASE_GRACE_SEC,
    DASHBOARD_LEASE_RENEW_INTERVAL_SEC,
    LeaseClient,
    LeaseSnapshot,
    LeaseState,
)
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
from ui.protocol.snapshot_codec import (
    SUMMARY_SCHEMA_VERSION,
    CurrentEdge,
    DecisionState,
    MobMark,
    Rect,
    SummaryDecodeError,
    WorldSnapshotSummary,
    from_world_snapshot,
    summary_from_dict,
    summary_from_json,
    summary_to_dict,
    summary_to_json,
)
from ui.protocol.telemetry import (
    DEFAULT_LAYOUT,
    DEFAULT_TELEMETRY_NAME,
    TELEMETRY_MERGE_INTERVAL_SEC,
    SubscriberCounter,
    TelemetryError,
    TelemetryLayout,
    TelemetryMerger,
    TelemetryPublisher,
    TelemetryReader,
    TelemetrySession,
    TelemetryUnavailable,
)

__all__ = [
    # messages
    "PROTOCOL_VERSION",
    "CMD_ID_MAX",
    "ProtocolError",
    "CommandKind",
    "EventKind",
    "RunState",
    "CommandMessage",
    "EngineEvent",
    "CommandIdGenerator",
    "now_ns",
    # lease
    "DASHBOARD_LEASE_GRACE_SEC",
    "DASHBOARD_LEASE_RENEW_INTERVAL_SEC",
    "LeaseState",
    "LeaseSnapshot",
    "LeaseClient",
    # snapshot
    "SUMMARY_SCHEMA_VERSION",
    "SummaryDecodeError",
    "Rect",
    "MobMark",
    "CurrentEdge",
    "DecisionState",
    "WorldSnapshotSummary",
    "summary_to_dict",
    "summary_to_json",
    "summary_from_dict",
    "summary_from_json",
    "from_world_snapshot",
    # telemetry
    "DEFAULT_LAYOUT",
    "DEFAULT_TELEMETRY_NAME",
    "TELEMETRY_MERGE_INTERVAL_SEC",
    "TelemetryError",
    "TelemetryUnavailable",
    "TelemetryLayout",
    "TelemetryReader",
    "TelemetryMerger",
    "SubscriberCounter",
    "TelemetrySession",
    "TelemetryPublisher",
]
