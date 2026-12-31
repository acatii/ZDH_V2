"""runtime.recording：可离线双跑的快照序列录制与校验（M1-9 的落地件）。

要证明的东西只有一句：**同一段输入，重跑一遍，逐帧 `WorldSnapshot` 必须完全相等**。
所以这里只做两件事：
1. 录制输入（`LocalizationInputs`）+ 每帧快照摘要（`snapshot_digest`）；
2. 用全新 `WorldModel` 重跑同一段输入，逐帧比对摘要，第一个不一致处直接抛错并给帧号。

为什么存摘要而不是存整份快照到磁盘：摘要是“可判等”的最小表示，
既能防止有人偷偷改了模型还声称回放一致，又不会把 JSONL 撑成几十 MB。
内存里的 `ReplayTrace` 仍然保留完整快照，方便测试直接断言字段。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from hashlib import blake2s
from pathlib import Path
from typing import Any, Mapping

from core.contracts import MobEntity, WorldSnapshot
from world_model.inputs import FastView, LocalizationInputs, SlowView, WorldModelConfig
from world_model.model import WorldModel

TRACE_SCHEMA_VERSION = 1
_DIGEST_SIZE = 8  # 16 个十六进制字符


class ReplayMismatch(AssertionError):
    """离线双跑出现分叉：同输入不同输出，说明核心不再可复现。"""

    def __init__(self, index: int, expected: str, actual: str) -> None:
        super().__init__(
            f"回放在第 {index} 帧分叉：录制摘要 {expected} != 重跑摘要 {actual}"
            "（同快照 + 同种子必须 100% 复现，请检查核心是否引入了时间/随机/IO）"
        )
        self.index = index
        self.expected = expected
        self.actual = actual


def snapshot_digest(snapshot: WorldSnapshot) -> str:
    """快照的稳定摘要：定点浮点格式 + 键排序，跨进程/跨机器恒定。"""
    world = snapshot.world
    density = ";".join(f"{pid}:{value:.3f}" for pid, value in sorted(snapshot.platform_mob_density.items()))
    prediction = snapshot.prediction
    parts = [
        f"seq={snapshot.snapshot_seq}",
        f"at={snapshot.captured_at:.6f}",
        f"map={snapshot.map_id}",
        f"x={world.world_x:.6f}",
        f"y={world.world_y:.6f}",
        f"vx={world.vx:.6f}",
        f"vy={world.vy:.6f}",
        f"pid={world.platform_id}",
        f"src={world.loc_source}",
        f"conf={world.confidence:.6f}",
        f"bounds_ok={int(world.bounds_valid)}",
        f"clamp_x={'-' if world.vr_clamped_x is None else f'{world.vr_clamped_x:.6f}'}",
        f"clamp_y={'-' if world.vr_clamped_y is None else f'{world.vr_clamped_y:.6f}'}",
        f"pyd={world.probe_y_disagreement:.6f}",
        f"tp={int(world.teleport_expected)}",
        f"mobs={len(snapshot.mobs)}",
        f"age={'None' if snapshot.mobs_age_ms is None else f'{snapshot.mobs_age_ms:.3f}'}",
        f"density={density}",
        f"hp={'-' if snapshot.hp_ratio is None else f'{snapshot.hp_ratio:.6f}'}",
        f"mp={'-' if snapshot.mp_ratio is None else f'{snapshot.mp_ratio:.6f}'}",
        f"energy={snapshot.energy:.6f}",
        f"rest={snapshot.rest_state}",
        f"focused={int(snapshot.window_focused)}",
        f"yielded={int(snapshot.user_yielded)}",
        f"pred={'-' if prediction is None else f'{prediction.predicted_x:.6f},{prediction.predicted_y:.6f}'}",
    ]
    return blake2s("|".join(parts).encode("utf-8"), digest_size=_DIGEST_SIZE).hexdigest()


@dataclass(frozen=True, slots=True)
class ReplayTrace:
    """一段录制：输入序列 + 每帧摘要（+ 可选完整快照）。"""

    map_id: str
    inputs: tuple[LocalizationInputs, ...]
    digests: tuple[str, ...]
    snapshots: tuple[WorldSnapshot, ...] = ()
    schema_version: int = TRACE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "inputs", tuple(self.inputs))
        object.__setattr__(self, "digests", tuple(self.digests))
        object.__setattr__(self, "snapshots", tuple(self.snapshots))
        if len(self.inputs) != len(self.digests):
            raise ValueError(
                f"录制条数不一致：inputs={len(self.inputs)} digests={len(self.digests)}"
            )

    def __len__(self) -> int:
        return len(self.inputs)


def replay_trace(trace: ReplayTrace, config: WorldModelConfig) -> tuple[WorldSnapshot, ...]:
    """用全新模型重跑整段输入（不触碰任何 IO / 时钟）。"""
    model = WorldModel(config, map_id=trace.map_id)
    return tuple(model.update(item) for item in trace.inputs)


def verify_trace(trace: ReplayTrace, config: WorldModelConfig) -> None:
    """逐帧校验回放一致性；有任何分叉即抛 `ReplayMismatch`。"""
    replayed = replay_trace(trace, config)
    if len(replayed) != len(trace.digests):
        raise ReplayMismatch(len(replayed), f"{len(trace.digests)} 帧", f"{len(replayed)} 帧")
    for index, (snapshot, expected) in enumerate(zip(replayed, trace.digests)):
        actual = snapshot_digest(snapshot)
        if actual != expected:
            raise ReplayMismatch(index, expected, actual)


# --------------------------------------------------------------------------------------
# 序列化（JSONL）：每行 = 一帧输入 + 该帧摘要
# --------------------------------------------------------------------------------------


def _fast_to_dict(view: FastView | None) -> dict[str, Any] | None:
    if view is None:
        return None
    return {
        "captured_at": view.captured_at,
        "screen_x": view.screen_x,
        "screen_y": view.screen_y,
        "cam_x": view.cam_x,
        "cam_y": view.cam_y,
        "screen_vx": view.screen_vx,
        "screen_vy": view.screen_vy,
        "confidence": view.confidence,
    }


def _slow_to_dict(view: SlowView | None) -> dict[str, Any] | None:
    if view is None:
        return None
    return {
        "captured_at": view.captured_at,
        "world_x": view.world_x,
        "world_y": view.world_y,
        "platform_id": view.platform_id,
        "confidence": view.confidence,
        "mobs": [
            {
                "mob_id": mob.mob_id,
                "x": mob.x,
                "y": mob.y,
                "platform_id": mob.platform_id,
                "cls": mob.cls,
                "conf": mob.conf,
                "detected_at": mob.detected_at,
            }
            for mob in view.mobs
        ],
        "mobs_observed": view.mobs_observed,
        "hp_ratio": view.hp_ratio,
        "mp_ratio": view.mp_ratio,
    }


def _inputs_to_dict(inputs: LocalizationInputs) -> dict[str, Any]:
    rest_state = inputs.rest_state
    return {
        "map_id": inputs.map_id,
        "now": inputs.now,
        "frame_captured_at": inputs.frame_captured_at,
        "frame_black": inputs.frame_black,
        "window_focused": inputs.window_focused,
        "user_yielded": inputs.user_yielded,
        "energy": inputs.energy,
        "rest_state": (rest_state.value if hasattr(rest_state, "value") else rest_state),
        "fast": _fast_to_dict(inputs.fast),
        "slow": _slow_to_dict(inputs.slow),
        "notes": list(inputs.notes),
    }


def _inputs_from_dict(payload: Mapping[str, Any]) -> LocalizationInputs:
    fast_raw = payload.get("fast")
    slow_raw = payload.get("slow")
    fast = None
    if fast_raw is not None:
        fast = FastView(
            captured_at=float(fast_raw["captured_at"]),
            screen_x=fast_raw.get("screen_x"),
            screen_y=fast_raw.get("screen_y"),
            cam_x=fast_raw.get("cam_x"),
            cam_y=fast_raw.get("cam_y"),
            screen_vx=fast_raw.get("screen_vx"),
            screen_vy=fast_raw.get("screen_vy"),
            confidence=float(fast_raw.get("confidence", 0.0)),
        )
    slow = None
    if slow_raw is not None:
        mobs = tuple(
            MobEntity(
                mob_id=int(item["mob_id"]),
                x=item.get("x"),
                y=item.get("y"),
                platform_id=int(item["platform_id"]),
                cls=str(item["cls"]),
                conf=float(item["conf"]),
                detected_at=float(item["detected_at"]),
            )
            for item in slow_raw.get("mobs", [])
        )
        slow = SlowView(
            captured_at=float(slow_raw["captured_at"]),
            world_x=slow_raw.get("world_x"),
            world_y=slow_raw.get("world_y"),
            platform_id=slow_raw.get("platform_id"),
            confidence=float(slow_raw.get("confidence", 0.0)),
            mobs=mobs,
            mobs_observed=bool(slow_raw.get("mobs_observed", False)),
            hp_ratio=slow_raw.get("hp_ratio"),
            mp_ratio=slow_raw.get("mp_ratio"),
        )
    return LocalizationInputs(
        map_id=str(payload["map_id"]),
        now=float(payload["now"]),
        frame_captured_at=payload.get("frame_captured_at"),
        frame_black=bool(payload.get("frame_black", False)),
        window_focused=bool(payload.get("window_focused", True)),
        fast=fast,
        slow=slow,
        user_yielded=bool(payload.get("user_yielded", False)),
        energy=payload.get("energy"),
        rest_state=payload.get("rest_state"),
        notes=tuple(payload.get("notes", ())),
    )


def save_trace(trace: ReplayTrace, path: str | Path) -> None:
    """写 JSONL：首行头部（schema/map_id/条数），其后每行一帧。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {
                "kind": "header",
                "schema_version": TRACE_SCHEMA_VERSION,
                "map_id": trace.map_id,
                "frames": len(trace),
            },
            ensure_ascii=False,
        )
    ]
    for inputs, digest in zip(trace.inputs, trace.digests):
        lines.append(
            json.dumps(
                {"kind": "frame", "digest": digest, "inputs": _inputs_to_dict(inputs)},
                ensure_ascii=False,
            )
        )
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_trace(path: str | Path) -> ReplayTrace:
    """读回 JSONL（不重建快照，仅恢复输入与摘要，供回放校验）。"""
    target = Path(path)
    header: dict[str, Any] | None = None
    inputs: list[LocalizationInputs] = []
    digests: list[str] = []
    for line_no, raw in enumerate(target.read_text(encoding="utf-8").splitlines(), start=1):
        text = raw.strip()
        if not text:
            continue
        payload = json.loads(text)
        kind = payload.get("kind")
        if kind == "header":
            header = payload
        elif kind == "frame":
            inputs.append(_inputs_from_dict(payload["inputs"]))
            digests.append(str(payload["digest"]))
        else:
            raise ValueError(f"回放文件第 {line_no} 行 kind 非法: {kind!r}")
    if header is None:
        raise ValueError(f"回放文件缺少头部: {target}")
    if header.get("schema_version") != TRACE_SCHEMA_VERSION:
        raise ValueError(
            f"回放文件 schema_version 不匹配: {header.get('schema_version')!r} != {TRACE_SCHEMA_VERSION}"
        )
    return ReplayTrace(map_id=str(header.get("map_id", "")), inputs=tuple(inputs), digests=tuple(digests))


__all__ = [
    "TRACE_SCHEMA_VERSION",
    "ReplayMismatch",
    "ReplayTrace",
    "snapshot_digest",
    "replay_trace",
    "verify_trace",
    "save_trace",
    "load_trace",
]
