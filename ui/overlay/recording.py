"""Overlay 调试录制：把一段 ``WorldSnapshot`` 序列落成 JSONL，再离线读回来重放。

用途（spec §8.2/§11.2 的 M1 前身）：没有引擎进程时，仍能拿“录制好的快照序列”
驱动 Overlay B 档绘制，验证坐标映射、VR 框、怪物框与降级文案。

文件格式（每行一条 JSON，行尾 ``\\n``）：

1. 首行 ``{"kind":"zdh_overlay_recording","recording_version":1}``；
2. 之后每行是一条 ``WorldSnapshotSummary``（见 ``ui.protocol.snapshot_codec``）。

本模块是**离线工具**：只在打开录制/回放时读盘，不在 60Hz 渲染路径上做 IO。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Iterator

from ui.protocol.snapshot_codec import (
    SummaryDecodeError,
    WorldSnapshotSummary,
    summary_from_dict,
    summary_to_json,
)

RECORDING_VERSION = 1
RECORDING_KIND = "zdh_overlay_recording"


class RecordingError(ValueError):
    """录制文件不合法（文案说明哪一行、错在哪、怎么办）。"""


def dump_recording(path: str | Path, frames: Iterable[WorldSnapshotSummary]) -> Path:
    """把快照序列写成 JSONL 录制文件（覆盖写），返回最终路径。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"kind": RECORDING_KIND, "recording_version": RECORDING_VERSION}, ensure_ascii=False)]
    lines.extend(summary_to_json(frame) for frame in frames)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def load_recording(path: str | Path) -> tuple[WorldSnapshotSummary, ...]:
    """读取录制文件；版本更高、首行头不对、过滤空行后无帧都会明确报错。"""
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise RecordingError(f"打不开录制文件 {target}：{exc}") from exc
    frames: list[WorldSnapshotSummary] = []
    header_seen = False
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError as exc:
            raise RecordingError(f"{target} 第 {lineno} 行不是合法 JSON：{exc.msg}") from exc
        if not isinstance(data, dict):
            raise RecordingError(f"{target} 第 {lineno} 行必须是 JSON 对象")
        if data.get("kind") == RECORDING_KIND:
            if header_seen:
                raise RecordingError(f"{target} 第 {lineno} 行重复出现录制头")
            version = data.get("recording_version", 0)
            if not isinstance(version, int) or version < 1:
                raise RecordingError(f"{target} 第 {lineno} 行的 recording_version 不合法：{version!r}")
            if version > RECORDING_VERSION:
                raise RecordingError(
                    f"{target} 由更新的版本录制（recording_version={version}，"
                    f"当前只支持 {RECORDING_VERSION}），请升级客户端"
                )
            header_seen = True
            continue
        try:
            frames.append(summary_from_dict(data))
        except SummaryDecodeError as exc:
            raise RecordingError(f"{target} 第 {lineno} 行快照不合法：{exc}") from exc
    if not header_seen:
        raise RecordingError(
            f"{target} 缺少录制头（首行应为 {{\"kind\":\"{RECORDING_KIND}\"}}）："
            "请用 dump_recording 重新录制"
        )
    if not frames:
        raise RecordingError(f"{target} 里没有任何帧：录制可能被中断了，请重新录制")
    return tuple(frames)


class RecordingPlayer:
    """录制序列的只读游标（按帧推进，不做插值；插值属于回放查看器的事）。"""

    __slots__ = ("_frames", "_index")

    def __init__(self, frames: Iterable[WorldSnapshotSummary]) -> None:
        self._frames = tuple(frames)
        if not self._frames:
            raise ValueError("录制序列不能为空（空序列没有可画内容）")
        self._index = 0

    def __len__(self) -> int:
        return len(self._frames)

    @property
    def index(self) -> int:
        return self._index

    @property
    def current(self) -> WorldSnapshotSummary:
        return self._frames[self._index]

    @property
    def frames(self) -> tuple[WorldSnapshotSummary, ...]:
        return self._frames

    def seek(self, index: int) -> WorldSnapshotSummary:
        """跳到指定帧（越界报错并给出合法范围）。"""
        if not 0 <= index < len(self._frames):
            raise IndexError(f"帧号越界：{index} 不在 0..{len(self._frames) - 1}")
        self._index = index
        return self._frames[index]

    def step(self, delta: int = 1) -> WorldSnapshotSummary:
        """相对移动并自动夹在两端（Mock 连播按键无限按也不会崩）。"""
        self._index = min(max(self._index + delta, 0), len(self._frames) - 1)
        return self._frames[self._index]

    def __iter__(self) -> Iterator[WorldSnapshotSummary]:
        return iter(self._frames)


__all__ = [
    "RECORDING_VERSION",
    "RECORDING_KIND",
    "RecordingError",
    "dump_recording",
    "load_recording",
    "RecordingPlayer",
]
