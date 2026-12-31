"""ASCII 行协议（固件 1.3.1）：host ↔ Leonardo 的**唯一**线上格式。

为什么保留 ASCII 而不切二进制 1.4：1.3.1 已烧在板子上、行为可实测，二进制方案
（`FLAGS`/`HOLD_MS`/`renew_hold`）属协议变更，需要重新烧录与整轮回归。因此本层
**只按 1.3.1 的现状实现**，把"文档想要的"与"固件真有的"严格分开：
用得到的就编码，用不到的一律不伪装。

线上命令（每条以 `\\n` 结尾；固件 `LINE_MAX=32`，即单行最多 31 个可见字符）：

===========  ========================================================  ==========
命令          语义                                                      回包
===========  ========================================================  ==========
`D:<key>`    按下某键                                                  无
`U:<key>`    松开某键                                                  无
`P:<key>:ms` 定长脉冲，到期固件自释放（钳到 10~1500ms，同键续期不占槽）  无
`R`          全释放（键盘 + 所有脉冲）                                  `OK:R`
`H`          心跳保活，仅刷新固件 400ms 看门狗                          无
`V`          版本查询                                                  `V:<major>.<minor>.<patch>`
`DIAG?`      只读诊断，绝不按键、绝不改状态                              `DIAG fw=.. hw_estop=.. d2_raw=.. fw_wd=.. up_ms=.. pulses=..`
===========  ========================================================  ==========

错误回包：`E:key`（键名无法解析）、`E:proto`（格式错）、`E:unknown`（未知命令）、
`E:overflow`（超长行，整行丢弃）、`E:pulse_full`（脉冲槽满，该键**立即释放**）。

**能力缺口（本层不伪装，全部在 `docs/CAPTURE_AND_HARDWARE.md` §11 登记）**：
无 `cmd_id`、无逐条 ACK、无单键 `hold_deadline`、无 `renew_hold`、无鼠标命令。
因此"单键硬上限"必须由 host 侧执行（见 `hardware_shell/shell.py`），绝不能指望固件兜底。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

# --------------------------------------------------------------------------------------
# 线上常量（全部来自固件源码，改动前先对照 docs/reference/firmware/leonardo_hid.ino）
# --------------------------------------------------------------------------------------

LINE_TERMINATOR = "\n"
"""固件按 `\n` 断行，`\r` 被忽略，因此 CRLF 也能用；本层只发 `\n`。"""

LINE_MAX = 32
"""固件 `LINE_MAX`：单行缓冲 32 字节，含结尾 `\0`。"""

LINE_PAYLOAD_MAX = LINE_MAX - 1
"""单行**可见字符**上限（不含 `\n`）；超长会被固件整行丢弃并回 `E:overflow`。"""

PULSE_MIN_MS = 10
"""固件 `PULSE_MIN_MS`：短脉冲会被钳到该值。"""

PULSE_MAX_MS = 1500
"""固件 `PULSE_MAX_MS`：长脉冲会被钳到该值（>1.5s 蓄力不能靠单条 `P:` 表达）。"""

MAX_PULSES = 8
"""固件 `MAX_PULSES`：并行脉冲槽上限；槽满时该键立即释放并回 `E:pulse_full`。"""

FW_VERSION = "1.3.1"
"""本层对齐的固件版本（写入文档与 `V` 回包校验的期望值）。"""

LINE_RELEASE_ALL = "R"
LINE_HEARTBEAT = "H"
LINE_VERSION = "V"
LINE_DIAG = "DIAG?"


class AsciiProtoError(ValueError):
    """协议层错误：键名非法、行超长、回包字段缺失。**编码期抛，绝不发脏行**。"""


# --------------------------------------------------------------------------------------
# 键名（与固件 resolveKey() 一一对应）
# --------------------------------------------------------------------------------------

# 方向键 / 基础键 / 修饰键 / 编辑键 / 功能键 / 小键盘 / 游戏别名。
# 固件用 strcmp 做**大小写敏感**的精确匹配，未命中的多字符名一律回 E:key；
# 因此 host 侧统一小写化后再比对，发出的永远是固件表里的规范名。
_NAMED_KEYS: frozenset[str] = frozenset(
    {
        # 方向键
        "left",
        "right",
        "up",
        "down",
        # 基础键
        "space",
        "enter",
        "esc",
        "tab",
        "backspace",
        "capslock",
        "menu",
        # 修饰键
        "shift",
        "ctrl",
        "alt",
        "win",
        "lshift",
        "rshift",
        "lctrl",
        "rctrl",
        "lalt",
        "ralt",
        "lwin",
        "rwin",
        # 编辑键
        "insert",
        "delete",
        "home",
        "end",
        "pageup",
        "pagedown",
        "printscreen",
        "scrolllock",
        "pause",
        # 功能键
        "f1",
        "f2",
        "f3",
        "f4",
        "f5",
        "f6",
        "f7",
        "f8",
        "f9",
        "f10",
        "f11",
        "f12",
        # 小键盘
        "numlock",
        "kp0",
        "kp1",
        "kp2",
        "kp3",
        "kp4",
        "kp5",
        "kp6",
        "kp7",
        "kp8",
        "kp9",
        "kpdot",
        "kpenter",
        "kpplus",
        "kpminus",
        "kpmultiply",
        "kpdivide",
        # 游戏逻辑别名（固件把 jump 映射到左 Alt）
        "jump",
    }
)

KEY_NAMES: frozenset[str] = _NAMED_KEYS
"""固件认得的全部具名键（小写规范名）。"""


def canonical_key(name: str) -> str:
    """把上层键名规范成固件能解析的线上写法；非法即抛 `AsciiProtoError`。

    三种合法写法（与固件 `resolveKey()` 一致）：
    1. 单个可见 ASCII 字符（`0x20~0x7E`）：**原样保留**——大小写在此有语义
       （`a` 与 `A` 在 Keyboard 库里不是同一个效果），所以这里绝不 lower；
    2. 具名键：大小写不敏感，返回小写规范名；
    3. `#HH`：两位十六进制标准 HID usage 码，范围 `0x04~0x77`（普通键）或
       `0xE0~0xE7`（修饰键）。

    为什么必须在**编码期**就拒绝非法键：固件对未知键名回 `E:key` 且**什么也不做**，
    若 host 已经把它记进影子态，就会出现"host 以为按住了、实际没按"的静默失步——
    比直接拒发难查得多。
    """
    if not isinstance(name, str) or not name:
        raise AsciiProtoError(f"键名必须是非空字符串，实际 {name!r}")
    text = name.strip()
    if len(text) == 1:
        code = ord(text)
        if 0x20 <= code <= 0x7E:
            return text
        raise AsciiProtoError(f"键名不可打印: {name!r}（单字符只允许 0x20~0x7E）")
    if text.startswith("#"):
        return _canonical_usage(text, name)
    lowered = text.lower()
    if lowered in _NAMED_KEYS:
        return lowered
    raise AsciiProtoError(
        f"固件 1.3.1 不认识键名 {name!r}；可用单字符、具名键或 #HH（HID usage 码）"
    )


def _canonical_usage(text: str, raw: str) -> str:
    """校验 `#HH` 形式（两位十六进制，落在固件支持的 usage 区间内）。"""
    digits = text[1:]
    if len(digits) != 2:
        raise AsciiProtoError(f"#HH 必须正好两位十六进制，实际 {raw!r}")
    try:
        usage = int(digits, 16)
    except ValueError as exc:
        raise AsciiProtoError(f"#HH 不是合法十六进制: {raw!r}") from exc
    if 0xE0 <= usage <= 0xE7 or 0x04 <= usage <= 0x77:
        return f"#{usage:02X}"
    raise AsciiProtoError(
        f"HID usage 0x{usage:02X} 超出固件支持范围（0x04~0x77 或 0xE0~0xE7）: {raw!r}"
    )


def clamp_pulse_ms(duration_ms: int | float) -> tuple[int, bool]:
    """把脉冲时长钳到固件区间，返回 `(钳后值, 是否被改动)`。

    固件自己也会钳（`PULSE_MIN_MS`/`PULSE_MAX_MS`），但 host 必须**先钳并记日志**：
    否则"请求 2000ms、实际按 1500ms"这种偏差在 host 侧完全不可见。
    取整造成的偏差（`9.6 → 10`）也算"被改动"，同样要留痕。
    """
    raw = float(duration_ms)
    rounded = int(round(raw))
    clamped = min(max(rounded, PULSE_MIN_MS), PULSE_MAX_MS)
    changed = (clamped != rounded) or abs(raw - clamped) > 1e-9
    return clamped, changed


# --------------------------------------------------------------------------------------
# 编码（host → 固件）
# --------------------------------------------------------------------------------------


def _check_line(line: str) -> str:
    """行宽守卫：超 `LINE_PAYLOAD_MAX` 直接抛，避免固件整行丢弃造成静默失步。"""
    if not line:
        raise AsciiProtoError("不得发送空行（固件会直接忽略）")
    if any(ch in line for ch in "\r\n"):
        raise AsciiProtoError(f"行内不得含换行: {line!r}")
    if len(line) > LINE_PAYLOAD_MAX:
        raise AsciiProtoError(
            f"行超长（{len(line)} > {LINE_PAYLOAD_MAX}）会被固件丢弃并回 E:overflow: {line!r}"
        )
    return line


def line_down(key: str) -> str:
    """`D:<key>`：按下。"""
    return _check_line(f"D:{canonical_key(key)}")


def line_up(key: str) -> str:
    """`U:<key>`：松开。"""
    return _check_line(f"U:{canonical_key(key)}")


def line_pulse(key: str, duration_ms: int | float) -> str:
    """`P:<key>:<ms>`：定长脉冲（已按固件区间钳过，调用方需自行记录钳位告警）。"""
    ms, _ = clamp_pulse_ms(duration_ms)
    return _check_line(f"P:{canonical_key(key)}:{ms}")


# --------------------------------------------------------------------------------------
# 解码（固件 → host）
# --------------------------------------------------------------------------------------


class ReplyKind(str, Enum):
    """一行回包的归类。"""

    OK_RELEASE = "ok_release"
    """`OK:R`：全释放已执行（固件**唯一**会 ack 的命令）。"""

    VERSION = "version"
    """`V:1.3.1`：版本回包。"""

    DIAG = "diag"
    """`DIAG ...`：诊断行。"""

    ERROR = "error"
    """`E:*`：错误（键名/协议/未知命令/溢出/脉冲槽满/物理急停）。"""

    UNKNOWN = "unknown"
    """既不匹配上述任何一种：保留原文供日志，不当作错误处理。"""


@dataclass(frozen=True, slots=True)
class DiagFlag:
    """`DIAG?` 回包解析结果（**只读状态镜像，绝不当作指令**）。

    字段名全部按固件**实际**写法映射，不按文档 §3.7 的设想名——两者的差异见
    `docs/CAPTURE_AND_HARDWARE.md` §11.3。

    特别提醒：`fw_watchdog_latched` 是**当前锁存位**（0/1），**不是**触发次数；
    触发次数只能由 host 侧自算（400ms 内没发出心跳的次数）。
    """

    fw_version: str
    hw_estop_enabled: bool
    d2_raw: int
    fw_watchdog_latched: bool
    uptime_ms: int
    pulses: int

    @property
    def d2_sampled(self) -> bool:
        """D2 是否真的被采样（未启用急停时固件恒定上报 `-1`）。"""
        return self.d2_raw >= 0


@dataclass(frozen=True, slots=True)
class Reply:
    """一行回包。"""

    kind: ReplyKind
    raw: str
    version: str = ""
    diag: DiagFlag | None = None
    error: str = ""


_DIAG_KEYS = ("fw", "hw_estop", "d2_raw", "fw_wd", "up_ms", "pulses")


def parse_reply(line: str) -> Reply:
    """解析一行回包（去掉行尾空白）。无法识别的行归 `UNKNOWN`，绝不抛给上层。"""
    text = line.strip()
    if not text:
        return Reply(kind=ReplyKind.UNKNOWN, raw=line)
    if text == "OK:R":
        return Reply(kind=ReplyKind.OK_RELEASE, raw=text)
    if text.startswith("V:"):
        return Reply(kind=ReplyKind.VERSION, raw=text, version=text[2:].strip())
    if text.startswith("DIAG"):
        try:
            return Reply(kind=ReplyKind.DIAG, raw=text, diag=parse_diag(text))
        except AsciiProtoError as exc:
            # 字段变了（固件升级）不能让 host 崩：退化成错误回包，交给健康面板报警。
            return Reply(kind=ReplyKind.ERROR, raw=text, error=f"diag_parse:{exc}")
    if text.startswith("E:"):
        return Reply(kind=ReplyKind.ERROR, raw=text, error=text[2:].strip())
    return Reply(kind=ReplyKind.UNKNOWN, raw=text)


def parse_diag(text: str) -> DiagFlag:
    """解析 `DIAG fw=.. hw_estop=.. d2_raw=.. fw_wd=.. up_ms=.. pulses=..`。

    按空白切分后逐项 `key=value`，不依赖字段顺序（固件 "只增字段不改既有位置" 的约定
    仍然成立，但 host 不该假设顺序）。缺任一必需字段即抛 `AsciiProtoError`。
    """
    parts = text.split()
    if not parts or not parts[0].upper().startswith("DIAG"):
        raise AsciiProtoError(f"不是诊断行: {text!r}")
    fields: dict[str, str] = {}
    for token in parts[1:]:
        if "=" not in token:
            continue
        key, _, value = token.partition("=")
        fields[key.strip()] = value.strip()
    missing = [key for key in _DIAG_KEYS if key not in fields]
    if missing:
        raise AsciiProtoError(f"诊断行缺字段 {missing}: {text!r}")
    try:
        return DiagFlag(
            fw_version=fields["fw"],
            hw_estop_enabled=_as_bool(fields["hw_estop"]),
            d2_raw=int(fields["d2_raw"]),
            fw_watchdog_latched=_as_bool(fields["fw_wd"]),
            uptime_ms=int(fields["up_ms"]),
            pulses=int(fields["pulses"]),
        )
    except ValueError as exc:
        raise AsciiProtoError(f"诊断行数值非法: {text!r}") from exc


def _as_bool(text: str) -> bool:
    """固件用 `0/1` 表示布尔；其它值一律当假但保留原文在日志里。"""
    return text.strip() not in {"0", "-1", "", "False", "false"}


__all__ = [
    "LINE_TERMINATOR",
    "LINE_MAX",
    "LINE_PAYLOAD_MAX",
    "PULSE_MIN_MS",
    "PULSE_MAX_MS",
    "MAX_PULSES",
    "FW_VERSION",
    "LINE_RELEASE_ALL",
    "LINE_HEARTBEAT",
    "LINE_VERSION",
    "LINE_DIAG",
    "KEY_NAMES",
    "AsciiProtoError",
    "canonical_key",
    "clamp_pulse_ms",
    "line_down",
    "line_up",
    "line_pulse",
    "ReplyKind",
    "Reply",
    "DiagFlag",
    "parse_reply",
    "parse_diag",
]
