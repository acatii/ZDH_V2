"""物理底座解析器：JSON 唯一真相源 → 只读物理快照 + 稳定短指纹。

职责边界：
- 本模块是**唯一**把 UI 移速/跳跃百分比合进物理参数的地方；
- 非法输入一律显式回退 100% 默认，并在 ``PercentResolution.source`` 里留下
  ``fallback_default`` 证据，绝不静默夹取（静默夹取会让“参数没生效”变成灵异事件）；
- 物理参数变化 ⇒ ``physics_signature`` 变化 ⇒ 路书必须重烘焙、记忆桶必须换桶；
- 本模块只在被调用时读盘，import 期零 IO，方便单测与离线回放。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import blake2s
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

# 物理 JSON 的 schema 版本，与 core.contracts.SCHEMA_VERSION 相互独立：物理表可以先演进。
PROFILE_SCHEMA_VERSION = 1

DEFAULT_PROFILE_PATH = Path(__file__).with_name("physics_profile.json")

SOURCE_CALIBRATED = "实测"
SOURCE_UNCALIBRATED = "uncalibrated"
SOURCE_UI = "ui"
SOURCE_FALLBACK = "fallback_default"

DEFAULT_PERCENT = 100.0
PERCENT_MIN = 10.0
PERCENT_MAX = 300.0

# 指纹取前 10 个十六进制字符（40bit），足够标识一代物理参数，又不至于刷屏。
SIGNATURE_HEX_LEN = 10
_SIGNATURE_DIGEST_SIZE = SIGNATURE_HEX_LEN // 2

# 受百分比缩放的字段（缩放规则必须写死人话，避免各处各算）：
#   speed_pct → 水平极速、爬梯速度
#   jump_pct  → 起跳初速度（重力、阻尼、推动加速度不随 UI 百分比变化）
SPEED_SCALED_KEYS: tuple[str, ...] = ("max_speed", "climb_speed")
JUMP_SCALED_KEYS: tuple[str, ...] = ("jump_speed",)


@dataclass(frozen=True, slots=True)
class PercentResolution:
    """一个百分比的判定结果：数值 + 来源 + 原始输入 + 回退原因。"""

    value: float
    source: str
    raw: object
    reason: str = ""

    @property
    def fell_back(self) -> bool:
        """是否发生了默认回退（Dashboard 应显式提示用户）。"""
        return self.source == SOURCE_FALLBACK


@dataclass(frozen=True, slots=True)
class PhysicsBase:
    """JSON 解析结果：只保留已标定字段，未标定字段单独列出。"""

    schema_version: int
    values: Mapping[str, float] = field(default_factory=dict)
    uncalibrated: tuple[str, ...] = ()
    units: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", MappingProxyType(dict(self.values)))
        object.__setattr__(self, "units", MappingProxyType(dict(self.units)))
        object.__setattr__(self, "uncalibrated", tuple(self.uncalibrated))


@dataclass(frozen=True, slots=True)
class ResolvedPhysics:
    """阶段 A 使用的最终物理底座（已合入 UI 百分比，带指纹）。"""

    schema_version: int
    values: Mapping[str, float]
    base_values: Mapping[str, float]
    speed_pct: float
    jump_pct: float
    applied_sources: tuple[str, ...]
    fallback_notes: tuple[str, ...]
    physics_signature: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", MappingProxyType(dict(self.values)))
        object.__setattr__(self, "base_values", MappingProxyType(dict(self.base_values)))
        object.__setattr__(self, "applied_sources", tuple(self.applied_sources))
        object.__setattr__(self, "fallback_notes", tuple(self.fallback_notes))


def _coerce_number(raw: object) -> float | None:
    """把 UI 可能传来的各种形态（int/float/字符串/带 % 的字符串）转成 float。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
    elif isinstance(raw, str):
        text = raw.strip().rstrip("%").strip()
        if not text:
            return None
        try:
            value = float(text)
        except ValueError:
            return None
    else:
        return None
    return value if math.isfinite(value) else None


def resolve_percent(
    raw: object,
    *,
    name: str = "percent",
    default: float = DEFAULT_PERCENT,
    lo: float = PERCENT_MIN,
    hi: float = PERCENT_MAX,
) -> PercentResolution:
    """校验单个百分比；任何非法输入都回退 ``default`` 并标注原因。"""
    value = _coerce_number(raw)
    if value is None:
        return PercentResolution(
            value=float(default),
            source=SOURCE_FALLBACK,
            raw=raw,
            reason=f"{name}:非法数值({raw!r})",
        )
    if not (lo <= value <= hi):
        return PercentResolution(
            value=float(default),
            source=SOURCE_FALLBACK,
            raw=raw,
            reason=f"{name}:超出[{lo:g},{hi:g}]({value:g})",
        )
    return PercentResolution(value=value, source=SOURCE_UI, raw=raw, reason="")


@lru_cache(maxsize=8)
def _load_profile_cached(path_str: str) -> PhysicsBase:
    path = Path(path_str)
    payload = json.loads(path.read_text(encoding="utf-8"))

    schema_version = payload.get("schema_version")
    if schema_version != PROFILE_SCHEMA_VERSION:
        raise ValueError(
            f"physics_profile schema_version 不匹配: 期望 {PROFILE_SCHEMA_VERSION}, 实际 {schema_version!r}"
        )

    fields = payload.get("fields")
    if not isinstance(fields, dict) or not fields:
        raise ValueError("physics_profile 缺少非空 fields 段")

    values: dict[str, float] = {}
    uncalibrated: list[str] = []
    for name, entry in fields.items():
        if not isinstance(entry, dict):
            raise ValueError(f"物理字段 {name} 必须是对象（含 value/source）")
        source = entry.get("source")
        raw_value = entry.get("value")
        if source == SOURCE_CALIBRATED:
            if raw_value is None:
                raise ValueError(f"物理字段 {name} 标为实测但 value 为空")
            value = _coerce_number(raw_value)
            if value is None or value <= 0:
                raise ValueError(f"物理字段 {name} 实测值必须是正数，实际 {raw_value!r}")
            values[name] = value
        elif source == SOURCE_UNCALIBRATED:
            if raw_value is not None:
                raise ValueError(f"物理字段 {name} 标为未标定却填了数值 {raw_value!r}，禁止猜测值")
            uncalibrated.append(name)
        else:
            raise ValueError(f"物理字段 {name} 的 source 非法: {source!r}")

    units = {k: str(v) for k, v in payload.get("units", {}).items() if isinstance(v, str)}
    return PhysicsBase(
        schema_version=PROFILE_SCHEMA_VERSION,
        values=values,
        uncalibrated=tuple(sorted(uncalibrated)),
        units=units,
    )


def load_profile(path: str | Path | None = None) -> PhysicsBase:
    """读取并校验物理真相源（结果按路径缓存，改文件后需调用方重启/清缓存）。"""
    target = Path(path) if path is not None else DEFAULT_PROFILE_PATH
    return _load_profile_cached(str(target))


def _scale(base: Mapping[str, float], keys: tuple[str, ...], pct: float) -> dict[str, float]:
    factor = pct / 100.0
    scaled = dict(base)
    for key in keys:
        if key in scaled:
            scaled[key] = round(scaled[key] * factor, 6)
    return scaled


def compute_physics_signature(
    values: Mapping[str, float],
    speed_pct: float,
    jump_pct: float,
) -> str:
    """稳定短指纹：键排序 + 定点格式 + blake2s，跨进程/跨机器恒定。"""
    parts = [f"{key}={values[key]:.6f}" for key in sorted(values)]
    parts.append(f"speed_pct={speed_pct:.3f}")
    parts.append(f"jump_pct={jump_pct:.3f}")
    canonical = ";".join(parts)
    digest = blake2s(canonical.encode("utf-8"), digest_size=_SIGNATURE_DIGEST_SIZE).hexdigest()
    return digest[:SIGNATURE_HEX_LEN]


def resolve_physics(
    speed_pct_raw: object = DEFAULT_PERCENT,
    jump_pct_raw: object = DEFAULT_PERCENT,
    *,
    path: str | Path | None = None,
) -> ResolvedPhysics:
    """合入 UI 百分比并产出带指纹的只读物理底座（阶段 A 入口）。"""
    base = load_profile(path)
    speed = resolve_percent(speed_pct_raw, name="speed_pct")
    jump = resolve_percent(jump_pct_raw, name="jump_pct")

    scaled = _scale(base.values, SPEED_SCALED_KEYS, speed.value)
    scaled = _scale(scaled, JUMP_SCALED_KEYS, jump.value)

    applied = [SOURCE_CALIBRATED]
    notes: list[str] = []
    for resolution, tag in ((speed, "speed_pct"), (jump, "jump_pct")):
        if resolution.fell_back:
            notes.append(f"{tag} 回退默认 {DEFAULT_PERCENT:g}%：{resolution.reason}")
        else:
            applied.append(f"{SOURCE_UI}:{tag}={resolution.value:g}")
    if notes:
        applied.append(SOURCE_FALLBACK)

    signature = compute_physics_signature(scaled, speed.value, jump.value)
    return ResolvedPhysics(
        schema_version=PROFILE_SCHEMA_VERSION,
        values=scaled,
        base_values=base.values,
        speed_pct=speed.value,
        jump_pct=jump.value,
        applied_sources=tuple(applied),
        fallback_notes=tuple(notes),
        physics_signature=signature,
    )
