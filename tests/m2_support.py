"""M2 测试共用夹具：物理底座 / 合成路书 / 只读黑板快照 / 记录型发送端口。

放在 `tests/` 而不是生产包：这些是“构造输入”的便利函数，不是运行期需要的能力。
所有夹具都零 IO（除读 `config/physics_profile.json`）且确定性，避免测试之间互相污染。
"""

from __future__ import annotations

from config.physics_resolver import resolve_physics
from core.contracts import (
    EdgeBook,
    LocSource,
    MobEntity,
    ShellCommand,
    WorldSnapshot,
    WorldState,
)
from roadbook.baker import bake_edge_book
from roadbook.synthetic import SYNTHETIC_MAP_ID, synthetic_map

ALL_MOVE_KEYS = ("left", "right", "up", "down", "jump")


def resolved():
    """100% 移速/跳跃的物理底座（实测 7 项，不填任何猜测值）。"""
    return resolve_physics(100, 100)


def physics_values() -> dict[str, float]:
    return dict(resolved().values)


def physics_signature() -> str:
    return resolved().physics_signature


def baked_book(*, teleport_dist: float | None = None) -> EdgeBook:
    """合成地图的烘焙产物；`teleport_dist` 缺省表示“未标定”（不生成传送边）。"""
    values = physics_values()
    if teleport_dist is not None:
        values["teleport_dist"] = float(teleport_dist)
    return bake_edge_book(
        synthetic_map(),
        physics=values,
        physics_signature=physics_signature(),
    )


def world_state(
    *,
    x: float = 60.0,
    y: float = 400.0,
    platform_id: int = 0,
    vx: float = 0.0,
    vy: float = 0.0,
) -> WorldState:
    return WorldState(
        world_x=x,
        world_y=y,
        vx=vx,
        vy=vy,
        cam_x=0.0,
        cam_y=0.0,
        platform_id=platform_id,
        loc_source=LocSource.FUSED,
        vr_clamped_x=None,
        vr_clamped_y=None,
        bounds_valid=True,
        probe_y_disagreement=0.0,
        teleport_expected=False,
        confidence=0.9,
    )


def snapshot(
    *,
    now: float = 0.0,
    seq: int = 1,
    x: float = 60.0,
    y: float = 400.0,
    platform_id: int = 0,
    vx: float = 0.0,
    vy: float = 0.0,
    mobs: tuple[MobEntity, ...] = (),
    mobs_age_ms: float | None = 0.0,
    energy: float = 1.0,
    focused: bool = True,
    yielded: bool = False,
    hp: float | None = 1.0,
    mp: float | None = 1.0,
    map_id: str = SYNTHETIC_MAP_ID,
    physics_signature: str | None = None,
    density: dict[int, float] | None = None,
) -> WorldSnapshot:
    """构造一帧只读黑板；默认值即“站在出生点、满血满蓝、一切正常”。"""
    return WorldSnapshot(
        snapshot_seq=seq,
        captured_at=float(now),
        map_id=map_id,
        window_focused=focused,
        user_yielded=yielded,
        world=world_state(x=x, y=y, platform_id=platform_id, vx=vx, vy=vy),
        mobs=mobs,
        mobs_age_ms=mobs_age_ms,
        hp_ratio=hp,
        mp_ratio=mp,
        energy=energy,
        physics_signature=physics_signature,
        platform_mob_density={} if density is None else density,
    )


def mob(mob_id: int, x: float, *, y: float = 400.0, platform_id: int = 0) -> MobEntity:
    return MobEntity(
        mob_id=mob_id,
        x=x,
        y=y,
        platform_id=platform_id,
        cls="snail",
        conf=0.9,
        detected_at=0.0,
    )


class RecordingSender:
    """`CommandSender` 的测试实现：只记录，不接触硬件。"""

    __slots__ = ("commands",)

    def __init__(self) -> None:
        self.commands: list[ShellCommand] = []

    def send(self, command: ShellCommand) -> None:
        self.commands.append(command)

    @property
    def last(self) -> ShellCommand | None:
        return self.commands[-1] if self.commands else None

    @property
    def count(self) -> int:
        return len(self.commands)
