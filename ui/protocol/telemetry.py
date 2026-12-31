"""遥测共享内存的只读消费接口（UI 侧唯一读口）。

对应 ``docs/UI_AND_OVERLAY_SPEC.md`` §2.2（遥测面）、§8.4（零开销约束）。

设计要点：

1. **单向只读**：读者用 ``mmap.ACCESS_READ`` 打开，物理上写不进去；
   UI 侧唯一的写操作是 ``SubscriberCounter``（订阅计数），且它只允许由 Overlay 会话
   生命周期持有——渲染层永远拿不到写句柄。
2. **seqlock 语义**：槽头 ``seq`` 为奇数表示“正在写”，偶数才是稳定帧；
   读者发现前后两次读取的 ``seq`` 不一致就丢弃该槽，**绝不读半截帧**。
3. **只取最新、不追帧**：``TelemetryMerger`` 以 10Hz 限流，落后的中间帧直接丢。
4. **零开销**：计数归零 ⇒ 引擎无需做任何 Overlay 专用打包；关闭会话时本类负责把
   计数减回去并解除映射，不保留定时器、不保留心跳。

写端（``TelemetryPublisher``）只作为 Mock/自检与后续引擎打包的参考实现；
引擎侧真正的发布者仍归 runtime，两者必须共用本模块的 ``TelemetryLayout`` 与
``encode_payload`` / ``decode_payload``，避免出现第二份格式解析。
"""

from __future__ import annotations

import json
import mmap
import struct
from dataclasses import dataclass

from ui.protocol.snapshot_codec import (
    SummaryDecodeError,
    WorldSnapshotSummary,
    summary_from_dict,
    summary_to_dict,
)

# --------------------------------------------------------------------------------------
# 共享内存布局（唯一真相源：改这里必须同步 spec §8.4 与引擎打包端）
# --------------------------------------------------------------------------------------

TELEMETRY_MAGIC = b"ZDHTELE1"
LAYOUT_VERSION = 1
# 负载版本与“内存布局版本”解耦：布局（槽几何/头部）没变就不动 LAYOUT_VERSION。
# v2：负载新增 current_edge / decision / energy_remaining_sec / ledger_line（全部可选）。
PAYLOAD_VERSION = 2

DEFAULT_TELEMETRY_NAME = "zdh_v2_telemetry"
DEFAULT_SLOT_COUNT = 8
DEFAULT_PAYLOAD_BYTES = 8192

# 头部 64 字节：magic / 布局版本 / 负载版本 / 槽数 / 槽大小 / 负载容量 / 订阅数 / 写序号
_HEADER = struct.Struct("<8sIIIIIIQ24x")
HEADER_SIZE = _HEADER.size  # 64

OFF_LAYOUT_VERSION = 8
OFF_PAYLOAD_VERSION = 12
OFF_SLOT_COUNT = 16
OFF_SLOT_SIZE = 20
OFF_PAYLOAD_CAPACITY = 24
OFF_SUBSCRIBERS = 28
OFF_WRITE_SEQ = 32

_SLOT_SEQ = struct.Struct("<Q")
SLOT_SEQ_SIZE = _SLOT_SEQ.size  # 8
_U32 = struct.Struct("<I")

# 状态栏/Overlay 的合并刷新频率：spec §5.2「Controller 侧 10Hz 采样 → 合并」。
TELEMETRY_MERGE_INTERVAL_SEC = 0.1

_MIN_SLOT_COUNT = 2
_MAX_SLOT_COUNT = 64
_MIN_PAYLOAD_BYTES = 256
_MAX_PAYLOAD_BYTES = 64 * 1024


class TelemetryError(RuntimeError):
    """遥测面错误基类。"""


class TelemetryUnavailable(TelemetryError):
    """引擎尚未发布 / 布局不匹配 / 已关闭：界面应显示“遥测不可用”，不是崩溃。"""


@dataclass(frozen=True, slots=True)
class TelemetryLayout:
    """环形缓冲的几何参数（读写双方必须一致，否则拒绝连接而不是猜）。"""

    slot_count: int = DEFAULT_SLOT_COUNT
    payload_capacity: int = DEFAULT_PAYLOAD_BYTES

    def __post_init__(self) -> None:
        if not _MIN_SLOT_COUNT <= self.slot_count <= _MAX_SLOT_COUNT:
            raise ValueError(
                f"slot_count 必须在 {_MIN_SLOT_COUNT}..{_MAX_SLOT_COUNT}，实际 {self.slot_count}"
            )
        if not _MIN_PAYLOAD_BYTES <= self.payload_capacity <= _MAX_PAYLOAD_BYTES:
            raise ValueError(
                f"payload_capacity 必须在 {_MIN_PAYLOAD_BYTES}..{_MAX_PAYLOAD_BYTES}，"
                f"实际 {self.payload_capacity}"
            )

    @property
    def slot_size(self) -> int:
        """单槽大小 = 8 字节 seq 头 + 负载容量。"""
        return SLOT_SEQ_SIZE + self.payload_capacity

    @property
    def total_size(self) -> int:
        return HEADER_SIZE + self.slot_count * self.slot_size

    def slot_offset(self, index: int) -> int:
        return HEADER_SIZE + index * self.slot_size


DEFAULT_LAYOUT = TelemetryLayout()


# --------------------------------------------------------------------------------------
# 负载编解码（写端与读端共用，禁止第二份）
# --------------------------------------------------------------------------------------


def encode_payload(
    summary: WorldSnapshotSummary, capacity: int = DEFAULT_LAYOUT.payload_capacity
) -> bytes:
    """摘要 → 槽负载（UTF-8 JSON，超容量直接报错而不是静默截断）。"""
    body = json.dumps(
        {"payload_version": PAYLOAD_VERSION, "summary": summary_to_dict(summary)},
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(body) > capacity:
        raise TelemetryError(
            f"遥测负载 {len(body)} 字节超过槽容量 {capacity}："
            "请减少怪物数量或调大 payload_capacity（读写两端必须同时改）"
        )
    return body


def decode_payload(raw: bytes) -> WorldSnapshotSummary:
    """槽负载 → 摘要；版本更高、JSON 损坏、字段越界一律抛 ``TelemetryError``。"""
    body = raw.rstrip(b"\x00")
    if not body:
        raise TelemetryError("遥测槽为空（未写入或被清零）")
    try:
        obj = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TelemetryError(f"遥测负载不是合法 UTF-8 JSON：{exc}") from exc
    if not isinstance(obj, dict):
        raise TelemetryError(f"遥测负载必须是对象，实际 {type(obj).__name__}")
    version = obj.get("payload_version", PAYLOAD_VERSION)
    if version != PAYLOAD_VERSION:
        raise TelemetryError(
            f"遥测负载版本 {version} 与界面支持的 {PAYLOAD_VERSION} 不一致："
            "引擎与界面版本不匹配，请使用同一版本客户端"
        )
    summary = obj.get("summary")
    if not isinstance(summary, dict):
        raise TelemetryError("遥测负载缺少 summary 对象")
    try:
        return summary_from_dict(summary)
    except SummaryDecodeError as exc:
        raise TelemetryError(f"遥测摘要字段不合法：{exc}") from exc


# --------------------------------------------------------------------------------------
# 只读消费者
# --------------------------------------------------------------------------------------


@dataclass(slots=True)
class TelemetryStats:
    """读者自检计数（进诊断抽屉；不含任何业务判断）。"""

    polls: int = 0
    stable_frames: int = 0
    torn_slots: int = 0
    decode_errors: int = 0


class TelemetryReader:
    """只读映射遥测环形缓冲，永远返回“最新的完整帧”。

    读不到（引擎没发布/布局不符/已关闭）时返回 ``None`` 并把原因放进 ``last_error``，
    **不抛异常**——Overlay 的 60Hz 定时器不能因为一顿没数据就崩。
    """

    __slots__ = ("_name", "_layout", "_buf", "_closed", "_last_error", "_stats")

    def __init__(self, name: str = DEFAULT_TELEMETRY_NAME, layout: TelemetryLayout = DEFAULT_LAYOUT):
        if not isinstance(name, str) or not name:
            raise ValueError("遥测共享内存名必须是非空字符串")
        self._name = name
        self._layout = layout
        self._closed = False
        self._last_error: str | None = None
        self._stats = TelemetryStats()
        try:
            self._buf = mmap.mmap(-1, layout.total_size, tagname=name, access=mmap.ACCESS_READ)
        except OSError as exc:  # pragma: no cover - Windows 极端情况（句柄耗尽）
            raise TelemetryUnavailable(f"无法映射遥测共享内存 {name!r}：{exc}") from exc
        try:
            self._validate_header()
        except Exception:
            self._buf.close()
            self._closed = True
            raise

    # ---------------------------------------------------------------- 生命周期

    @property
    def name(self) -> str:
        """共享内存名（诊断信息里带上，便于确认连的是哪块）。"""
        return self._name

    @property
    def layout(self) -> TelemetryLayout:
        """实际校验通过的布局。"""
        return self._layout

    @property
    def stats(self) -> TelemetryStats:
        """只读计数快照（可变对象仅供内部累加，外部别写）。"""
        return self._stats

    @property
    def last_error(self) -> str | None:
        """最近一次读取失败的人话原因；成功读到帧后清空。"""
        return self._last_error

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """解除映射（幂等）。关闭后引擎侧订阅计数归零即不做任何打包。"""
        if self._closed:
            return
        self._closed = True
        try:
            self._buf.close()
        except (BufferError, OSError):  # pragma: no cover - 已有切片引用时的兜底
            pass

    def __enter__(self) -> TelemetryReader:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ---------------------------------------------------------------- 读取

    def read_latest(self) -> WorldSnapshotSummary | None:
        """读最新稳定帧；没有稳定帧或解码失败返回 ``None``。"""
        if self._closed:
            self._last_error = "遥测已关闭（会话结束后不应再读）"
            return None
        self._stats.polls += 1
        newest_seq = 0
        newest_payload: bytes | None = None
        for index in range(self._layout.slot_count):
            base = self._layout.slot_offset(index)
            seq_before = _SLOT_SEQ.unpack_from(self._buf, base)[0]
            if seq_before == 0 or seq_before % 2 == 1:
                # 0 = 从未写过；奇数 = 写端正在写，直接跳过（绝不读半截帧）
                if seq_before % 2 == 1:
                    self._stats.torn_slots += 1
                continue
            payload = bytes(
                self._buf[base + SLOT_SEQ_SIZE : base + self._layout.slot_size]
            )
            seq_after = _SLOT_SEQ.unpack_from(self._buf, base)[0]
            if seq_before != seq_after:
                self._stats.torn_slots += 1
                continue
            if seq_before > newest_seq:
                newest_seq = seq_before
                newest_payload = payload
        if newest_payload is None:
            self._last_error = "引擎尚未发布遥测（或界面与引擎的遥测布局不一致）"
            return None
        try:
            summary = decode_payload(newest_payload)
        except TelemetryError as exc:
            self._stats.decode_errors += 1
            self._last_error = str(exc)
            return None
        self._stats.stable_frames += 1
        self._last_error = None
        return summary

    def subscriber_count(self) -> int:
        """当前订阅者数量（只读；用于自检“关闭后是否真的没人订阅了”）。"""
        if self._closed:
            return 0
        return _U32.unpack_from(self._buf, OFF_SUBSCRIBERS)[0]

    def _validate_header(self) -> None:
        """头部校验：magic / 布局版本 / 负载版本 / 槽几何，任何一项不符都拒绝。"""
        magic = self._buf[: len(TELEMETRY_MAGIC)]
        if magic != TELEMETRY_MAGIC:
            raise TelemetryUnavailable(
                f"遥测共享内存 {self._name!r} 未初始化（magic={magic!r}）：请确认引擎已启动"
            )
        layout_version = _U32.unpack_from(self._buf, OFF_LAYOUT_VERSION)[0]
        if layout_version != LAYOUT_VERSION:
            raise TelemetryUnavailable(
                f"遥测布局版本 {layout_version} 与界面支持的 {LAYOUT_VERSION} 不一致：请升级客户端"
            )
        payload_version = _U32.unpack_from(self._buf, OFF_PAYLOAD_VERSION)[0]
        if payload_version != PAYLOAD_VERSION:
            raise TelemetryUnavailable(
                f"遥测负载版本 {payload_version} 与界面支持的 {PAYLOAD_VERSION} 不一致：请升级客户端"
            )
        slot_count = _U32.unpack_from(self._buf, OFF_SLOT_COUNT)[0]
        slot_size = _U32.unpack_from(self._buf, OFF_SLOT_SIZE)[0]
        if slot_count != self._layout.slot_count or slot_size != self._layout.slot_size:
            raise TelemetryUnavailable(
                "遥测槽几何不一致："
                f"引擎 slot_count={slot_count}/slot_size={slot_size}，"
                f"界面期望 {self._layout.slot_count}/{self._layout.slot_size}"
            )


# --------------------------------------------------------------------------------------
# 10Hz 合并（Controller 侧唯一降频点）
# --------------------------------------------------------------------------------------


class TelemetryMerger:
    """把 60Hz 遥测压到 10Hz：只在“有新帧 + 到点”时产出一帧，中间帧直接丢。

    返回值是**不可变摘要**，可以直接跨线程丢给 Qt Signal。
    """

    __slots__ = ("_interval", "_last_seq", "_last_emit_at", "_dropped")

    def __init__(self, interval_sec: float = TELEMETRY_MERGE_INTERVAL_SEC) -> None:
        if interval_sec <= 0:
            raise ValueError(f"合并间隔必须为正，实际 {interval_sec}")
        self._interval = interval_sec
        self._last_seq: int | None = None
        self._last_emit_at: float | None = None
        self._dropped = 0

    @property
    def dropped(self) -> int:
        """因限流被丢弃的“新帧”次数（诊断用；丢帧是设计行为，不是故障）。"""
        return self._dropped

    def reset(self) -> None:
        """重新开始计数（重连/切页签时调用，避免用旧 seq 误判成“没新帧”）。"""
        self._last_seq = None
        self._last_emit_at = None
        self._dropped = 0

    def poll(self, reader: TelemetryReader, now: float) -> WorldSnapshotSummary | None:
        """按需产出一帧；没有新数据或未到 10Hz 节拍返回 ``None``。"""
        summary = reader.read_latest()
        if summary is None:
            return None
        if self._last_seq is not None and summary.snapshot_seq == self._last_seq:
            return None
        if self._last_emit_at is not None and now - self._last_emit_at < self._interval:
            self._dropped += 1
            return None
        self._last_seq = summary.snapshot_seq
        self._last_emit_at = now
        return summary


# --------------------------------------------------------------------------------------
# 订阅计数（零开销的唯一开关）
# --------------------------------------------------------------------------------------


class SubscriberCounter:
    """Overlay/调试画布的订阅计数（写端）。

    职责边界（spec §8.4、§16.1 第 4 条）：
    - 只有 **Overlay 会话的生命周期** 可以拿到本对象，渲染/绘制代码永远拿不到；
    - ``acquire`` 后引擎才允许做 Overlay 专用打包；``release`` 归零即恢复零开销；
    - 计数不得为负，重复 ``release`` 直接报错（宁可炸在开发期，也不要默默漂移）。
    """

    __slots__ = ("_name", "_buf", "_held", "_closed")

    def __init__(self, name: str = DEFAULT_TELEMETRY_NAME, layout: TelemetryLayout = DEFAULT_LAYOUT):
        self._name = name
        self._held = False
        self._closed = False
        try:
            self._buf = mmap.mmap(-1, layout.total_size, tagname=name)
        except OSError as exc:  # pragma: no cover
            raise TelemetryUnavailable(f"无法映射遥测共享内存 {name!r}：{exc}") from exc
        if self._buf[: len(TELEMETRY_MAGIC)] != TELEMETRY_MAGIC:
            self._buf.close()
            self._closed = True
            raise TelemetryUnavailable(
                f"遥测共享内存 {name!r} 未初始化：订阅计数无处可写，请确认引擎已启动"
            )

    def acquire(self) -> int:
        """订阅 +1，返回计数后的值（幂等：同一实例只加一次）。"""
        self._ensure_open()
        if self._held:
            return self.count
        self._held = True
        return self._adjust(+1)

    def release(self) -> int:
        """订阅 -1，返回计数后的值；未订阅时为空操作（幂等关闭路径需要）。"""
        self._ensure_open()
        if not self._held:
            return self.count
        self._held = False
        return self._adjust(-1)

    @property
    def count(self) -> int:
        """当前订阅者总数（进程内多个读者共享同一计数）。"""
        self._ensure_open()
        return _U32.unpack_from(self._buf, OFF_SUBSCRIBERS)[0]

    def close(self) -> None:
        """先释放订阅读数再解除映射（幂等）。"""
        if self._closed:
            return
        try:
            self.release()
        finally:
            self._closed = True
            self._buf.close()

    def _adjust(self, delta: int) -> int:
        current = _U32.unpack_from(self._buf, OFF_SUBSCRIBERS)[0]
        updated = current + delta
        if updated < 0:
            raise TelemetryError(
                f"遥测订阅计数不能为负（当前 {current}，本次 {delta}）：说明有人重复释放订阅"
            )
        _U32.pack_into(self._buf, OFF_SUBSCRIBERS, updated)
        return updated

    def _ensure_open(self) -> None:
        if self._closed:
            raise TelemetryUnavailable("订阅计数映射已关闭，不能再读写")


# --------------------------------------------------------------------------------------
# 会话：打开 = 订阅 + 映射；关闭 = 解除订阅 + 解除映射（零开销的 UI 侧落点）
# --------------------------------------------------------------------------------------


class TelemetrySession:
    """Overlay / 状态栏共用的一条只读会话。

    ``open()`` 顺序刻意是「先订阅再映射」：先让引擎知道有人要看，再读；
    ``close()`` 顺序相反「先断读再退订」，避免退订瞬间还有人在读半截数据。
    """

    __slots__ = ("_name", "_layout", "_counter", "_reader", "_merger", "_opened")

    def __init__(
        self,
        name: str = DEFAULT_TELEMETRY_NAME,
        layout: TelemetryLayout = DEFAULT_LAYOUT,
        merge_interval_sec: float = TELEMETRY_MERGE_INTERVAL_SEC,
    ) -> None:
        self._name = name
        self._layout = layout
        self._counter: SubscriberCounter | None = None
        self._reader: TelemetryReader | None = None
        self._merger = TelemetryMerger(merge_interval_sec)
        self._opened = False

    @property
    def opened(self) -> bool:
        return self._opened

    @property
    def reader(self) -> TelemetryReader | None:
        """只读视图（Overlay 渲染层只允许拿到它）。"""
        return self._reader

    def open(self) -> None:
        """订阅并映射；重复调用是空操作。映射失败会回滚订阅计数。"""
        if self._opened:
            return
        counter = SubscriberCounter(self._name, self._layout)
        counter.acquire()
        try:
            reader = TelemetryReader(self._name, self._layout)
        except Exception:
            counter.release()
            counter.close()
            raise
        self._counter = counter
        self._reader = reader
        self._merger.reset()
        self._opened = True

    def close(self) -> None:
        """解除映射并退订（幂等）：调用完成后引擎侧订阅计数回到 0。"""
        if not self._opened:
            return
        self._opened = False
        try:
            if self._reader is not None:
                self._reader.close()
        finally:
            self._reader = None
            if self._counter is not None:
                try:
                    self._counter.release()
                finally:
                    self._counter.close()
                    self._counter = None

    def poll(self, now: float) -> WorldSnapshotSummary | None:
        """按 10Hz 合并取一帧；未打开时返回 ``None``（渲染层据此显示“未订阅”）。"""
        if not self._opened or self._reader is None:
            return None
        return self._merger.poll(self._reader, now)

    def __enter__(self) -> TelemetrySession:
        self.open()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


# --------------------------------------------------------------------------------------
# 参考写端（Mock/自检；引擎侧发布者必须复用同一布局与 encode_payload）
# --------------------------------------------------------------------------------------


class TelemetryPublisher:
    """遥测发布端参考实现（轮转写 + seqlock 翻转）。

    仅供 Mock 录制回放与联调自检；引擎侧正式发布者由 runtime 实现，
    但**必须**与 ``TelemetryLayout`` / ``encode_payload`` 保持一致。
    本类不得被 Overlay 渲染层 import（渲染层拿不到任何写句柄）。
    """

    __slots__ = ("_name", "_layout", "_buf", "_write_seq", "_closed")

    def __init__(self, name: str = DEFAULT_TELEMETRY_NAME, layout: TelemetryLayout = DEFAULT_LAYOUT):
        self._name = name
        self._layout = layout
        self._write_seq = 0
        self._closed = False
        try:
            self._buf = mmap.mmap(-1, layout.total_size, tagname=name)
        except OSError as exc:  # pragma: no cover
            raise TelemetryUnavailable(f"无法创建遥测共享内存 {name!r}：{exc}") from exc
        if self._buf[: len(TELEMETRY_MAGIC)] != TELEMETRY_MAGIC:
            self._init_header()

    @property
    def name(self) -> str:
        return self._name

    def publish(self, summary: WorldSnapshotSummary) -> int:
        """发布一帧，返回该帧的 ``seq``（偶数，读者据此排序）。"""
        if self._closed:
            raise TelemetryUnavailable("发布端已关闭")
        payload = encode_payload(summary, self._layout.payload_capacity)
        capacity = self._layout.payload_capacity
        if len(payload) > capacity:  # pragma: no cover - encode_payload 已拦截
            raise TelemetryError(f"遥测负载 {len(payload)} 字节超过槽容量 {capacity}")
        self._write_seq += 1
        token = self._write_seq * 2  # 偶数 = 稳定帧
        base = self._layout.slot_offset(self._write_seq % self._layout.slot_count)
        # ① 先写奇数（正在写）② 再写负载 ③ 最后写偶数（可读）
        _SLOT_SEQ.pack_into(self._buf, base, token - 1)
        start = base + SLOT_SEQ_SIZE
        self._buf[start : start + capacity] = payload.ljust(capacity, b"\x00")
        _SLOT_SEQ.pack_into(self._buf, base, token)
        struct.pack_into("<Q", self._buf, OFF_WRITE_SEQ, self._write_seq)
        return token

    def close(self) -> None:
        """解除映射（幂等）。"""
        if self._closed:
            return
        self._closed = True
        self._buf.close()

    def __enter__(self) -> TelemetryPublisher:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _init_header(self) -> None:
        """首次创建共享内存时写头部（订阅计数归零）。"""
        self._buf[:] = b"\x00" * self._layout.total_size
        _HEADER.pack_into(
            self._buf,
            0,
            TELEMETRY_MAGIC,
            LAYOUT_VERSION,
            PAYLOAD_VERSION,
            self._layout.slot_count,
            self._layout.slot_size,
            self._layout.payload_capacity,
            0,
            0,
        )


__all__ = [
    "TELEMETRY_MAGIC",
    "LAYOUT_VERSION",
    "PAYLOAD_VERSION",
    "DEFAULT_TELEMETRY_NAME",
    "DEFAULT_SLOT_COUNT",
    "DEFAULT_PAYLOAD_BYTES",
    "DEFAULT_LAYOUT",
    "HEADER_SIZE",
    "TELEMETRY_MERGE_INTERVAL_SEC",
    "TelemetryError",
    "TelemetryUnavailable",
    "TelemetryLayout",
    "TelemetryStats",
    "TelemetryReader",
    "TelemetryMerger",
    "SubscriberCounter",
    "TelemetrySession",
    "TelemetryPublisher",
    "encode_payload",
    "decode_payload",
]
