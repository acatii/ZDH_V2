"""world_model：世界模型的**唯一写入口**。

一次 `update()` 做四件事，顺序固定（改顺序就会改变回放结果，属破坏性变更）：

1. **换图检测**：`map_id` 变化 ⇒ 发 `MAP_CHANGED`，位姿归位到出生点（或用本帧慢线探针重锚），速度清零；
2. **双阶段定位**：快线（屏幕系 + 相机偏移）给候选位姿，慢线（世界坐标探针）做校正；
   一致则加权融合（`loc_source=fused`），分歧超阈发 `PROBE_DISAGREE` 并选可信度更高的一方；
3. **VR 夹边**：把位姿夹进地图合法区域；发生夹边则 `bounds_valid=False`、`vr_clamped_*` 记录夹后值、发 `BOUNDS_REJECTED`；
4. **决策前预测**：按滤波后速度外推一帧，产出 `MotionPrediction`（决策层禁止自己外推）。

硬约束：
- 本模块不 import `perception` / `capture` / `roadbook`，不读文件、不取时间、不取随机；
- 拿不到的量一律保持 `None` 或原值，**严禁补 0**（`MobEntity.x/y` 为 `None` 时原样透传）；
- 同一输入序列 ⇒ 逐帧 `WorldSnapshot` 完全相等（M1-9 可离线双跑）。
"""

from __future__ import annotations

from dataclasses import dataclass

from core.contracts import (
    FramePacket,
    LocSource,
    MobEntity,
    MotionPrediction,
    RestState,
    WorldSnapshot,
    WorldState,
)
from core.failcodes import FailCode, coerce_failcode
from world_model.inputs import FastView, LocalizationInputs, SlowView, WorldModelConfig

# 位置夹边判定阈值（px）：小于这个量视为浮点噪声，不算“越界”。
CLAMP_EPSILON_PX = 1e-6

# 位姿来源的置信度；死推算每帧按 DEAD_RECKON_DECAY 衰减。
CONFIDENCE_AGREE_MIN = 0.5
CONFIDENCE_TELEPORT_PENALTY = 0.5
DEAD_RECKON_DECAY = 0.8
CONFIDENCE_FLOOR = 0.0

# 平台未知
UNKNOWN_PLATFORM_ID = -1


@dataclass(frozen=True, slots=True)
class _Fix:
    """一次定位结果（内部结构，不对外）。"""

    x: float
    y: float
    loc_source: LocSource
    confidence: float
    probe_y_disagreement: float
    teleported: bool
    failcodes: tuple[FailCode, ...]

    @property
    def is_valid(self) -> bool:
        return self.loc_source != LocSource.NONE


class WorldModel:
    """把可选的多源观测收敛成唯一只读黑板 `WorldSnapshot`。"""

    def __init__(self, config: WorldModelConfig, *, map_id: str = "") -> None:
        self._config = config
        self._map_id = map_id
        self._seq = 0
        self._x = config.spawn_x
        self._y = config.spawn_y
        self._vx = 0.0
        self._vy = 0.0
        self._conf = 0.0
        self._loc_source = LocSource.NONE
        self._platform_id = UNKNOWN_PLATFORM_ID
        self._last_now: float | None = None
        self._has_fix = False
        self._lost_streak = 0
        self._pending: list[FailCode] = []
        self._was_focused = True
        self._was_yielded = False
        self._teleport_expected = False

    # ---- 只读状态（排障/断言用，不参与决策） ----

    @property
    def config(self) -> WorldModelConfig:
        """当前模型参数（只读）。"""
        return self._config

    @property
    def map_id(self) -> str:
        """当前地图 id。"""
        return self._map_id

    def drain_failcodes(self) -> tuple[FailCode, ...]:
        """取走自上次调用以来产生的失效码（按产生顺序，交给 session 级聚合器）。"""
        codes = tuple(self._pending)
        self._pending.clear()
        return codes

    def report_failcodes(self, codes: "tuple[FailCode, ...] | list[FailCode]") -> None:
        """并入外部（感知/采集/硬件边界）探测到的失效码，随下一次 `drain_failcodes()` 一并交出。

        边界传进来的可能不是枚举（例如旧日志、外部脚本），统一经 `coerce_failcode` 收敛，
        避免调用方各自写 try/except。
        """
        for code in codes:
            self._pending.append(coerce_failcode(code))

    def reset(self, *, map_id: str | None = None) -> None:
        """完全复位（换会话/重新进图时用），不产生失效码。"""
        if map_id is not None:
            self._map_id = map_id
        self._seq = 0
        self._x = self._config.spawn_x
        self._y = self._config.spawn_y
        self._vx = 0.0
        self._vy = 0.0
        self._conf = 0.0
        self._loc_source = LocSource.NONE
        self._platform_id = UNKNOWN_PLATFORM_ID
        self._last_now = None
        self._has_fix = False
        self._lost_streak = 0
        self._pending.clear()
        self._teleport_expected = False

    # ---- 唯一写入口 ----

    def update(self, inputs: LocalizationInputs) -> WorldSnapshot:
        """消费一帧输入，产出只读快照。纯函数式推进：没有任何外部副作用。"""
        self._seq += 1
        self._teleport_expected = False
        self._maybe_handle_map_change(inputs)
        self._maybe_handle_operator(inputs)

        dt = self._compute_dt(inputs.now)
        fix = self._localize(inputs, dt)
        clamped_x, clamped_y, clamped = self._apply_vr_clamp(fix.x, fix.y)

        self._update_velocity(fix, clamped_x, clamped_y, dt, clamped=clamped)
        self._x = clamped_x
        self._y = clamped_y
        self._conf = fix.confidence
        self._loc_source = fix.loc_source
        if fix.is_valid:
            self._has_fix = True
            self._lost_streak = 0
        else:
            self._lost_streak += 1
            if self._lost_streak >= self._config.sensor_lost_frames:
                self._emit(FailCode.SENSOR_LOST)
        for code in fix.failcodes:
            self._emit(code)
        if clamped:
            self._emit(FailCode.BOUNDS_REJECTED)

        self._platform_id = self._resolve_platform(inputs, clamped_x, clamped_y)
        mobs, mobs_age_ms = self._resolve_mobs(inputs)

        return self._build_snapshot(
            inputs,
            mobs=mobs,
            mobs_age_ms=mobs_age_ms,
            bounds_valid=not clamped,
            vr_clamped_x=clamped_x if clamped else None,
            vr_clamped_y=clamped_y if clamped else None,
            probe_y_disagreement=fix.probe_y_disagreement,
        )

    def update_from_parts(
        self,
        *,
        map_id: str,
        now: float | None = None,
        frame: FramePacket | None = None,
        fast: FastView | None = None,
        slow: SlowView | None = None,
        user_yielded: bool = False,
        energy: float | None = None,
        rest_state: RestState | str | None = None,
    ) -> WorldSnapshot:
        """便捷入口：`runtime` 直接把手上的 `FramePacket` + 快慢线结果丢进来。"""
        return self.update(
            inputs_from_frame(
                frame,
                map_id=map_id,
                now=now,
                fast=fast,
                slow=slow,
                user_yielded=user_yielded,
                energy=energy,
                rest_state=rest_state,
            )
        )

    # ---- 内部步骤 ----

    def _emit(self, code: FailCode) -> None:
        self._pending.append(code)

    def _maybe_handle_map_change(self, inputs: LocalizationInputs) -> None:
        """换图：旧坐标系整体作废，必须重新锚定，否则第一帧就会“瞬移”。"""
        if not self._map_id:
            self._map_id = inputs.map_id
            return
        if inputs.map_id == self._map_id:
            return
        self._map_id = inputs.map_id
        self._emit(FailCode.MAP_CHANGED)
        slow = inputs.slow
        if slow is not None and slow.world_x is not None and slow.world_y is not None:
            self._x, self._y = slow.world_x, slow.world_y
            self._conf = slow.confidence
            self._loc_source = LocSource.SLOW
            self._has_fix = True
        else:
            self._x, self._y = self._config.spawn_x, self._config.spawn_y
            self._conf = 0.0
            self._loc_source = LocSource.NONE
            self._has_fix = False
        self._vx = 0.0
        self._vy = 0.0
        self._platform_id = UNKNOWN_PLATFORM_ID
        self._last_now = inputs.now
        self._lost_streak = 0

    def _maybe_handle_operator(self, inputs: LocalizationInputs) -> None:
        """焦点与让权只在状态翻转时各发一次，避免每帧刷爆聚合器。"""
        if not inputs.window_focused and self._was_focused:
            self._emit(FailCode.INPUT_UNFOCUSED)
        if inputs.user_yielded and not self._was_yielded:
            self._emit(FailCode.USER_YIELDED)
        self._was_focused = inputs.window_focused
        self._was_yielded = inputs.user_yielded

    def _compute_dt(self, now: float) -> float | None:
        previous = self._last_now
        self._last_now = now
        if previous is None:
            return None
        dt = now - previous
        if dt <= 0.0 or dt > self._config.max_dt_sec:
            return None
        return dt

    def _fast_candidate(self, fast: FastView | None) -> tuple[float | None, float | None]:
        """快线候选位姿：世界 = 相机世界偏移 + 屏幕坐标（任一缺失则为 None）。"""
        if fast is None:
            return None, None
        world_x = None
        world_y = None
        if fast.screen_x is not None and fast.cam_x is not None:
            world_x = fast.cam_x + fast.screen_x
        if fast.screen_y is not None and fast.cam_y is not None:
            world_y = fast.cam_y + fast.screen_y
        return world_x, world_y

    def _localize(self, inputs: LocalizationInputs, dt: float | None) -> _Fix:
        """双阶段定位：快线给候选，慢线做校正；两线都没有则死推算保持。"""
        fast = inputs.fast
        slow = inputs.slow
        fast_x, fast_y = self._fast_candidate(fast)
        slow_x = slow.world_x if slow is not None else None
        slow_y = slow.world_y if slow is not None else None
        fast_conf = fast.confidence if fast is not None else 0.0
        slow_conf = slow.confidence if slow is not None else 0.0

        # 探测分歧：只要有两条线的同维度坐标，就必须量化差异（不论是否超阈）
        disagreement = 0.0
        if fast_y is not None and slow_y is not None:
            disagreement = abs(slow_y - fast_y)
        elif fast_x is not None and slow_x is not None:
            disagreement = abs(slow_x - fast_x)

        has_fast = fast_x is not None or fast_y is not None
        has_slow = slow_x is not None or slow_y is not None

        if has_fast and has_slow:
            err_x = None if (fast_x is None or slow_x is None) else slow_x - fast_x
            err_y = None if (fast_y is None or slow_y is None) else slow_y - fast_y
            worst = max((abs(v) for v in (err_x, err_y) if v is not None), default=0.0)
            if worst <= self._config.probe_agree_tol_px:
                x = self._pick(fast_x, slow_x, fused=True)
                y = self._pick(fast_y, slow_y, fused=True)
                return self._fix(x, y, LocSource.FUSED, max(fast_conf, slow_conf), disagreement)
            # 超阈：必须报分歧，并按可信度选边（不允许“平均一下糊过去”）
            failcodes = (FailCode.PROBE_DISAGREE,) if worst > self._config.probe_disagree_fail_px else ()
            prefer_slow = slow_conf >= fast_conf
            x = slow_x if prefer_slow or fast_x is None else fast_x
            y = slow_y if prefer_slow or fast_y is None else fast_y
            source = LocSource.SLOW if prefer_slow else LocSource.FAST
            return self._fix(x, y, source, max(fast_conf, slow_conf), disagreement, failcodes)

        if has_slow:
            return self._fix(slow_x, slow_y, LocSource.SLOW, slow_conf, disagreement)
        if has_fast:
            return self._fix(fast_x, fast_y, LocSource.FAST, fast_conf, disagreement)

        # 两线都没给位置：死推算（无历史定位则明确记为 none，不假装知道）
        if not self._has_fix:
            return self._fix(None, None, LocSource.NONE, 0.0, disagreement)
        decayed = max(CONFIDENCE_FLOOR, self._conf * DEAD_RECKON_DECAY)
        return self._fix(None, None, LocSource.DEAD_RECKON, decayed, disagreement)

    def _pick(self, fast_value: float | None, slow_value: float | None, *, fused: bool) -> float | None:
        """一致时的融合取值：两边都有则加权，只有一边则直接用。"""
        if fast_value is None:
            return slow_value
        if slow_value is None:
            return fast_value
        if not fused:
            return slow_value
        weight = self._config.fast_weight
        return fast_value * weight + slow_value * (1.0 - weight)

    def _fix(
        self,
        x: float | None,
        y: float | None,
        source: LocSource,
        confidence: float,
        disagreement: float,
        failcodes: tuple[FailCode, ...] = (),
    ) -> _Fix:
        """把可选坐标补成全量位姿：缺哪个维度就用上一帧值（不是 0）。"""
        if x is None and y is None:
            return _Fix(
                x=self._x,
                y=self._y,
                loc_source=source,
                confidence=confidence,
                probe_y_disagreement=disagreement,
                teleported=False,
                failcodes=failcodes,
            )
        resolved_x = self._x if x is None else x
        resolved_y = self._y if y is None else y
        teleported = False
        if self._has_fix:
            jump = max(abs(resolved_x - self._x), abs(resolved_y - self._y))
            if jump > self._config.teleport_jump_px:
                teleported = True
                confidence = confidence * CONFIDENCE_TELEPORT_PENALTY
        return _Fix(
            x=resolved_x,
            y=resolved_y,
            loc_source=source,
            confidence=max(CONFIDENCE_FLOOR, min(1.0, confidence)),
            probe_y_disagreement=disagreement,
            teleported=teleported,
            failcodes=failcodes,
        )

    def _apply_vr_clamp(self, x: float, y: float) -> tuple[float, float, bool]:
        """VR 夹边：把位姿夹进地图合法区域，并如实报告是否夹过。"""
        x_min, x_max, y_min, y_max = self._config.bounds
        clamped_x = min(max(x, x_min), x_max)
        clamped_y = min(max(y, y_min), y_max)
        clamped = abs(clamped_x - x) > CLAMP_EPSILON_PX or abs(clamped_y - y) > CLAMP_EPSILON_PX
        return clamped_x, clamped_y, clamped

    def _update_velocity(
        self,
        fix: _Fix,
        x: float,
        y: float,
        dt: float | None,
        *,
        clamped: bool,
    ) -> None:
        """速度只由“可信且未被夹边/传送污染”的位移估计，否则保持上一帧。"""
        self._teleport_expected = fix.teleported
        if dt is None or not fix.is_valid or clamped or fix.teleported:
            return
        vx = (x - self._x) / dt
        vy = (y - self._y) / dt
        limit = self._config.velocity_clamp_px_s
        self._vx = min(max(vx, -limit), limit)
        self._vy = min(max(vy, -limit), limit)

    def _resolve_platform(self, inputs: LocalizationInputs, x: float, y: float) -> int:
        """平台归属：慢线直给优先，其次自己按跨度匹配，最后记 UNKNOWN_PLATFORM_ID。"""
        slow = inputs.slow
        if slow is not None and slow.platform_id is not None:
            return slow.platform_id
        tolerance = self._config.platform_y_tolerance_px
        best_id = UNKNOWN_PLATFORM_ID
        best_dy = tolerance + 1e-9
        for span in self._config.platforms:
            if not span.contains(x, y, tolerance):
                continue
            dy = abs(y - span.y)
            if dy <= best_dy:
                best_id, best_dy = span.platform_id, dy
        return best_id

    def _resolve_mobs(self, inputs: LocalizationInputs) -> tuple[tuple[MobEntity, ...], float | None]:
        """T4/T6 裁定：``mobs=()`` 配 ``mobs_age_ms=None`` 才是“未知”。

        - 慢线本轮没有产出 ⇒ `((), None)`；
        - 慢线产出了但明说没看过怪 ⇒ `((), None)`（仍是未知，不冒充“清图完成”）；
        - 慢线看过 ⇒ 原样透传 `mobs` 并给出真实年龄（`x/y` 为 `None` 的怪一并透传，绝不补 0）。
        """
        slow = inputs.slow
        if slow is None or not slow.mobs_observed:
            return (), None
        age_ms = max(0.0, (inputs.now - slow.captured_at) * 1000.0)
        return slow.mobs, age_ms

    def _build_snapshot(
        self,
        inputs: LocalizationInputs,
        *,
        mobs: tuple[MobEntity, ...],
        mobs_age_ms: float | None,
        bounds_valid: bool,
        vr_clamped_x: float | None,
        vr_clamped_y: float | None,
        probe_y_disagreement: float,
    ) -> WorldSnapshot:
        config = self._config
        world = WorldState(
            world_x=self._x,
            world_y=self._y,
            vx=self._vx,
            vy=self._vy,
            cam_x=(inputs.fast.cam_x if inputs.fast is not None and inputs.fast.cam_x is not None else 0.0),
            cam_y=(inputs.fast.cam_y if inputs.fast is not None and inputs.fast.cam_y is not None else 0.0),
            platform_id=self._platform_id,
            loc_source=self._loc_source,
            vr_clamped_x=vr_clamped_x,
            vr_clamped_y=vr_clamped_y,
            bounds_valid=bounds_valid,
            probe_y_disagreement=probe_y_disagreement,
            teleport_expected=self._teleport_expected,
            confidence=self._conf,
        )
        horizon = config.prediction_horizon_sec
        prediction = MotionPrediction(
            predicted_x=self._x + self._vx * horizon,
            predicted_y=self._y + self._vy * horizon,
            vx=self._vx,
            vy=self._vy,
            confidence=self._conf,
            horizon_sec=horizon,
        )
        return WorldSnapshot(
            snapshot_seq=self._seq,
            captured_at=inputs.now,
            map_id=self._map_id,
            window_focused=inputs.window_focused,
            user_yielded=inputs.user_yielded,
            world=world,
            mobs=mobs,
            mobs_age_ms=mobs_age_ms,
            hp_ratio=(inputs.slow.hp_ratio if inputs.slow is not None else None),
            mp_ratio=(inputs.slow.mp_ratio if inputs.slow is not None else None),
            energy=config.energy if inputs.energy is None else inputs.energy,
            rest_state=config.rest_state if inputs.rest_state is None else inputs.rest_state,
            physics_signature=config.physics_signature,
            platform_mob_density=_mob_density(mobs),
            prediction=prediction,
        )


def _mob_density(mobs: tuple[MobEntity, ...]) -> dict[int, float]:
    """按 platform_id 统计怪数（M1 先不做面积归一，仅作决策层相对优先级）。

    只依赖 `platform_id`，**不读 `x/y`**：坐标不可信（为 `None`）的怪无法参与位置类计算，
    但“这平台上确实有怪”这个事实仍然成立。
    """
    density: dict[int, float] = {}
    for mob in mobs:
        density[mob.platform_id] = density.get(mob.platform_id, 0.0) + 1.0
    return density


def inputs_from_frame(
    frame: FramePacket | None,
    *,
    map_id: str,
    now: float | None = None,
    fast: FastView | None = None,
    slow: SlowView | None = None,
    user_yielded: bool = False,
    energy: float | None = None,
    rest_state: RestState | str | None = None,
) -> LocalizationInputs:
    """把 `FramePacket` + 快慢线结果组装成模型输入（唯一适配点）。

    `now` 缺省时按 `frame.captured_at` → `fast.captured_at` → `slow.captured_at` 的顺序取，
    仍然拿不到就抛错——时间戳是整个新鲜度体系的地基，不允许悄悄用 0。
    """
    if now is None:
        if frame is not None:
            now = frame.captured_at
        elif fast is not None:
            now = fast.captured_at
        elif slow is not None:
            now = slow.captured_at
        else:
            raise ValueError("inputs_from_frame 需要至少一个时间戳来源（frame/fast/slow 或显式 now）")
    return LocalizationInputs(
        map_id=map_id,
        now=now,
        frame_captured_at=(frame.captured_at if frame is not None else None),
        frame_black=(frame.is_black if frame is not None else False),
        window_focused=(frame.window_focused if frame is not None else True),
        fast=fast,
        slow=slow,
        user_yielded=user_yielded,
        energy=energy,
        rest_state=rest_state,
    )


__all__ = [
    "UNKNOWN_PLATFORM_ID",
    "WorldModel",
    "inputs_from_frame",
]
