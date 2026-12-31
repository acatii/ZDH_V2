"""PerceptionHub：快线编排与快照组装（``core.step()`` 每帧调一次 ``tick(now)``）。

调度模型（拉模式，设计 §8.0 T8）：
- 纯函数式入口：时间由调用方传入 ``now``（单调秒，与采集同源），内部不读墙上时钟；
- 单阶段超预算（``budget_*_ms × budget_factor``）只把该字段置 ``None`` + ``BUDGET_EXCEEDED``，
  绝不拖垮整帧；
- 复用帧（``stale=True`` 且 ``content_seq`` 未变）复用上一轮结论，但年龄如实增长；
- ``generation`` 变化 = 坐标系可能已变，立刻清空全部缓存并把本轮字段判空。

本模块**不构造** ``WorldSnapshot``、不写世界坐标：``cam`` 只是候选，由 world_model 裁定。
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable

from core.slots import LatestSlot
from perception.calib.loader import Calib, load_calib
from perception.diagnostics import DegradedGovernor, StageTimers
from perception.fast.hpmp import BarReader
from perception.fast.minimap import MinimapReader
from perception.fast.nametag import NameTagReader
from perception.fast.sentinel import Sentinel, anomaly_failcodes
from perception.fast.terrain import TerrainReader
from perception.frame import FrameLike, frame_captured_at, to_bgra_view
from perception.snapshot import (
    AnomalyFlags,
    AnomalyKind,
    CalibAlert,
    DegradedState,
    PerceptionCalibError,
    PerceptionHealth,
    PerceptionSnapshot,
    Reason,
)

#: 快照里"字段 → 判空原因"的键名（固定集合，UI 诊断面板据此查表）。
FIELD_KEYS = ("frame", "hp", "mp", "cam", "minimap", "self_tag", "mobs", "buffs")

#: 地形配准降频：每 2 帧最多一次（对应设计 §3.1 的 30Hz 上限）。
_TERRAIN_EVERY_N_FRAMES = 2
#: 降级原因标签（进 DegradedState.reasons，可被 UI 直接显示）。
_DEGRADE_REASON = "fast_budget_exceeded"
#: 每阶段的前若干次采样不计入预算判死：OpenCV / FFT 首次调用含一次性初始化开销，
#: 把首帧尖峰当成"超预算"会让每次冷启动都白丢一帧数据。
_WARMUP_SAMPLES = 2
#: DPI 容差：系统 DPI 缩放上报值会有 ±1% 的抖动（123/120 之类），超过它才算"换了 DPI"。
_DPI_EPS = 0.01


class PerceptionHub:
    """快线编排器；一个实例对应一路采集（多开则多实例）。"""

    def __init__(
        self,
        calib: Calib | None = None,
        *,
        frame_source: Callable[[], FrameLike | None] | None = None,
        capture_slot: LatestSlot | None = None,
        slow=None,
        clock: Callable[[], float] | None = None,
        terrain_root: str | Path | None = None,
        model_root: str | Path | None = None,
    ) -> None:
        self._calib = calib if calib is not None else load_calib()
        self._th = self._calib.thresholds
        self._frame_source = frame_source
        self._capture_slot = capture_slot
        self._slow = slow
        self._clock = clock if clock is not None else time.perf_counter
        self._model_root = (
            Path(model_root) if model_root is not None else Path(__file__).resolve().parents[1]
        )

        self._hp = BarReader(self._calib.hsv.hp, self._calib.roi.hp_bar)
        self._mp = BarReader(self._calib.hsv.mp, self._calib.roi.mp_bar)
        self._minimap = MinimapReader(self._calib)
        self._nametag = NameTagReader(self._calib)
        self._terrain = TerrainReader(self._calib, root=terrain_root)
        self._sentinel = Sentinel(self._calib)
        self._timers = StageTimers()
        self._governor = DegradedGovernor()

        self._seq = 0
        self._generation = -1
        self._last_content_seq = -1
        self._last_captured_at: float | None = None
        self._cached: PerceptionSnapshot | None = None
        self._calib_reject = False
        self._anomalies = AnomalyFlags()
        self._death_evidence = False
        self._cam_hint: tuple[float, float] | None = None
        self._budget_hits = 0
        self._stage_seen: dict[str, int] = {}
        self._model_hash = self._hash_model()

    # ------------------------------------------------------------------ 对外接口

    @property
    def calib(self) -> Calib:
        return self._calib

    def reset(self) -> None:
        """清空全部缓存（换图 / 换号 / 手动重连时调用）。"""
        self._hp.reset()
        self._mp.reset()
        self._minimap.reset()
        self._nametag.reset()
        self._terrain.reset()
        self._sentinel.reset()
        self._timers.reset()
        self._governor.reset()
        self._generation = -1
        self._last_content_seq = -1
        self._last_captured_at = None
        self._cached = None
        self._calib_reject = False
        self._anomalies = AnomalyFlags()
        self._death_evidence = False
        self._cam_hint = None
        self._budget_hits = 0
        self._stage_seen.clear()
        if self._slow is not None and hasattr(self._slow, "invalidate"):
            self._slow.invalidate()

    def tick(self, now: float) -> PerceptionSnapshot:
        """本轮快照；``now`` 为与采集同源的单调秒。"""
        self._seq += 1
        frame = self._fetch_frame()
        if frame is None:
            return self._snapshot_no_frame(now)

        try:
            captured_at = frame_captured_at(frame)
        except ValueError:
            return self._empty_snapshot(now, Reason.FRAME_TORN, captured_at=self._last_captured_at or 0.0)

        generation = int(getattr(frame, "generation", 0))
        if generation != self._generation:
            self._invalidate_caches(generation)

        alert = self._calib_alert(frame, at=now)
        if alert is not None:
            # 分辨率/DPI 与标定不符：所有基于 ROI 的字段都不可信（设计 §12 风险 1），
            # 这一轮**不跑任何 reader**，全字段判空 + 明确告警（绝不静默降级）
            self._enter_calib_reject()
            snapshot = self._empty_snapshot(
                now, Reason.CALIB_MISMATCH, captured_at=captured_at, calib_alert=alert
            )
            self._cached = snapshot
            return snapshot
        if self._calib_reject:
            # 尺寸/DPI 恢复：自动回到正常流程（无需人工 reset）
            self._calib_reject = False
            self._cached = None

        content_seq = int(getattr(frame, "content_seq", -1))
        if bool(getattr(frame, "stale", False)) and content_seq == self._last_content_seq and self._cached:
            # 复用帧：结论沿用（相机静止时 DXGI 会持续复用同一帧），年龄如实增长
            return replace(self._cached, seq=self._seq, now=now)

        self._last_content_seq = content_seq
        self._last_captured_at = captured_at
        try:
            view = to_bgra_view(frame)
        except ValueError:
            return self._empty_snapshot(now, Reason.FRAME_TORN, captured_at=captured_at)

        return self._assemble(now, frame, view, captured_at)

    def ensure_calibrated(self, frame: FrameLike) -> None:
        """启动期守卫：画面尺寸/DPI 与标定不符**直接拒绝启动**（抛 ``PerceptionCalibError``）。

        与 ``capture.safety`` 的分工：capture 负责"运行时发现分辨率变了就软暂停"，
        感知负责"一开始就不允许带着错的 ROI 硬跑"——两边都不许静默降级。
        """
        alert = self._calib_alert(frame, at=0.0)
        if alert is not None:
            raise PerceptionCalibError(alert)

    def failcodes(self) -> tuple:
        """当前异常位对应的 ``FailCode``（对外报障的唯一合法词汇表）。"""
        return anomaly_failcodes(self._anomalies)

    # ------------------------------------------------------------------ 组装

    def _assemble(self, now: float, frame: FrameLike, view, captured_at: float) -> PerceptionSnapshot:
        reasons: dict[str, Reason] = {}
        tick_start = time.perf_counter_ns()

        hp = self._stage(
            "hp",
            self._th.budget_hpms_ms,
            lambda: self._hp.read(view, death_evidence=self._death_evidence),
            reasons,
        )
        mp = self._stage(
            "mp",
            self._th.budget_hpms_ms,
            lambda: self._mp.read(view, death_evidence=self._death_evidence),
            reasons,
        )
        minimap, cam = self._run_minimap(now, view, reasons)
        tag = self._stage("self_tag", self._th.budget_nametag_ms, lambda: self._nametag.read(view), reasons)
        cam = self._resolve_camera(
            now, view, cam, captured_at, int(getattr(frame, "frame_seq", 0)), reasons
        )
        self._poll_sentinel(now, view, frame, tag, captured_at, reasons)

        mobs, mob_reason = self._read_mobs(now)
        if mobs is None:
            reasons["mobs"] = mob_reason
        buffs, buff_reason = self._read_buffs()
        if buffs is None:
            reasons["buffs"] = buff_reason

        total_ms = (time.perf_counter_ns() - tick_start) / 1e6
        self._timers.record("total", total_ms)
        if total_ms > self._th.fast_budget_ms:
            self._budget_hits += 1
        else:
            self._budget_hits = max(0, self._budget_hits - 1)
        degraded = self._governor.observe(
            now,
            bad=self._timers.percentile("total", 95.0) > self._th.fast_budget_ms,
            reason=_DEGRADE_REASON,
        )

        snapshot = PerceptionSnapshot(
            seq=self._seq,
            captured_at=captured_at,
            now=now,
            hp=hp,
            mp=mp,
            cam=cam,
            minimap=minimap,
            self_tag=tag,
            mobs=mobs,
            buffs=buffs,
            anomalies=self._anomalies,
            reasons=reasons,
            degraded=degraded,
            health=self._health(degraded),
        )
        self._cached = snapshot
        return snapshot

    def _run_minimap(self, now: float, view, reasons: dict[str, Reason]):
        """小地图 + 小地图相机候选；判空原因分别归到 ``minimap`` / ``cam``。"""
        start = time.perf_counter_ns()
        state, cam, reason = self._minimap.read(view, now=now)
        elapsed_ms = (time.perf_counter_ns() - start) / 1e6
        self._timers.record("minimap", elapsed_ms)
        if self._over_budget("minimap", elapsed_ms, self._th.budget_minimap_ms):
            self._budget_hits += 1
            reasons["minimap"] = Reason.BUDGET_EXCEEDED
            return None, None
        if state is None:
            if reason is not None:
                reasons["minimap"] = reason
            return None, None
        if cam is None and reason is not None:
            reasons["cam"] = reason
        return state, cam

    def _resolve_camera(
        self,
        now: float,
        view,
        cam,
        captured_at: float,
        frame_seq: int,
        reasons: dict[str, Reason],
    ):
        """相机候选：小地图优先，地形兜底；置信度不足 / 超龄一律判空。"""
        if cam is not None and cam.conf < self._th.cam_conf_min:
            reasons["cam"] = Reason.LOW_CONF
            cam = None
        if cam is None and self._calib.terrain.enabled_when_minimap_down and frame_seq % _TERRAIN_EVERY_N_FRAMES == 0:
            start = time.perf_counter_ns()
            cam, terrain_reason = self._terrain.read(view, cam_hint=self._cam_hint, now=now)
            elapsed_ms = (time.perf_counter_ns() - start) / 1e6
            self._timers.record("terrain", elapsed_ms)
            if self._over_budget("terrain", elapsed_ms, self._th.budget_terrain_ms):
                self._budget_hits += 1
                cam = None
                reasons["cam"] = Reason.BUDGET_EXCEEDED
            elif cam is None and terrain_reason is not None:
                reasons["cam"] = terrain_reason
        if cam is None:
            reasons.setdefault("cam", Reason.LOW_CONF)
            return None
        if (now - captured_at) * 1000.0 > self._th.stale_cam_ms:
            reasons["cam"] = Reason.STALE
            return None
        self._cam_hint = (cam.x, cam.y)
        reasons.pop("cam", None)
        return cam

    def _poll_sentinel(self, now, view, frame, tag, captured_at, reasons) -> None:
        """按帧号确定性节流（60Hz 下每 30 帧一次）；未到采样帧时沿用上次结论。"""
        _ = reasons  # 哨兵不产生字段级判空原因，异常位走 anomalies
        frame_seq = int(getattr(frame, "frame_seq", 0))
        if frame_seq % self._th.sentinel_period_frames != 0:
            return
        flags = self._stage(
            "sentinel",
            self._th.budget_sentinel_ms,
            lambda: (
                self._sentinel.poll(
                    view,
                    now=now,
                    captured_at=captured_at,
                    black_suspect=bool(getattr(frame, "black_suspect", False)),
                    nametag_found=(tag is not None),
                ),
                None,
            ),
            reasons,
        )
        if flags is None:
            return  # 超预算被跳过：保留上一次结论，不凭空清空异常位
        self._anomalies = flags
        self._death_evidence = flags.has(AnomalyKind.DEATH_SUSPECT)

    def _read_mobs(self, now: float) -> tuple:
        if self._slow is None:
            return None, Reason.DISABLED
        mob_view = self._slow.latest()
        if mob_view is None:
            return None, getattr(self._slow, "reason", None) or Reason.NOT_CALIBRATED
        if (now - mob_view.source_captured_at) * 1000.0 > self._th.stale_mobs_hard_ms:
            return None, Reason.STALE
        return mob_view, None

    def _read_buffs(self) -> tuple:
        if self._slow is None:
            return None, Reason.DISABLED
        buffs, reason = self._slow.latest_buffs()
        if buffs is None:
            return None, reason or Reason.DISABLED
        return buffs, None

    # ------------------------------------------------------------------ 判空快照

    def _snapshot_no_frame(self, now: float) -> PerceptionSnapshot:
        """没有帧：全部判空，并按"帧到底有多旧"补一条采集卡死。"""
        if self._last_captured_at is not None:
            age_ms = (now - self._last_captured_at) * 1000.0
            self._anomalies = (
                AnomalyFlags(
                    bits=AnomalyKind.CAPTURE_STALLED,
                    conf={"capture_stalled": 1.0},
                    first_seen_at={"capture_stalled": now},
                )
                if age_ms > self._th.capture_stall_ms
                else AnomalyFlags()
            )
        return self._empty_snapshot(now, Reason.NO_FRAME, captured_at=self._last_captured_at or 0.0)

    def _empty_snapshot(
        self,
        now: float,
        reason: Reason,
        *,
        captured_at: float,
        calib_alert: CalibAlert | None = None,
    ) -> PerceptionSnapshot:
        degraded = self._governor.observe(now, bad=False, reason=None)
        return PerceptionSnapshot(
            seq=self._seq,
            captured_at=captured_at,
            now=now,
            calib_alert=calib_alert,
            anomalies=self._anomalies,
            reasons={key: reason for key in FIELD_KEYS},
            degraded=degraded,
            health=self._health(degraded),
        )

    # ------------------------------------------------------------------ 工具

    def _stage(self, key: str, budget_ms: float, fn, reasons: dict[str, Reason]):
        """执行一个阶段：计时 + 超预算丢弃 + 判空原因归档。"""
        start = time.perf_counter_ns()
        value, reason = fn()
        elapsed_ms = (time.perf_counter_ns() - start) / 1e6
        self._timers.record(key, elapsed_ms)
        if self._over_budget(key, elapsed_ms, budget_ms):
            self._budget_hits += 1
            reasons[key] = Reason.BUDGET_EXCEEDED
            return None
        if reason is not None:
            reasons[key] = reason
        return value

    def _over_budget(self, key: str, elapsed_ms: float, budget_ms: float) -> bool:
        """单阶段是否超预算（前 ``_WARMUP_SAMPLES`` 次采样豁免一次性初始化尖峰）。"""
        seen = self._stage_seen.get(key, 0)
        self._stage_seen[key] = seen + 1
        if seen < _WARMUP_SAMPLES:
            return False
        return elapsed_ms > budget_ms * self._th.budget_factor

    def _fetch_frame(self) -> FrameLike | None:
        if self._frame_source is not None:
            return self._frame_source()
        if self._capture_slot is not None:
            return self._capture_slot.get()
        return None

    def _invalidate_caches(self, generation: int) -> None:
        self._generation = generation
        self._cached = None
        self._last_content_seq = -1
        self._cam_hint = None
        self._hp.reset()
        self._mp.reset()
        self._minimap.reset()
        self._nametag.reset()
        self._sentinel.reset()
        if self._slow is not None and hasattr(self._slow, "invalidate"):
            self._slow.invalidate()

    def _calib_alert(self, frame: FrameLike, *, at: float) -> CalibAlert | None:
        """帧的尺寸/DPI 与标定是否一致；不一致时返回告警（``code`` 对齐 capture 词汇表）。

        尺寸优先于 DPI：尺寸变了 DPI 的影响已经没有意义，先修最致命的那一条。
        """
        expected_w = int(self._calib.capture.client_w)
        expected_h = int(self._calib.capture.client_h)
        actual_w = int(getattr(frame, "width", -1))
        actual_h = int(getattr(frame, "height", -1))
        expected_dpi = float(self._calib.capture.dpi_scale)
        raw_dpi = getattr(frame, "dpi_scale", None)
        actual_dpi = float(raw_dpi) if isinstance(raw_dpi, (int, float)) and not isinstance(raw_dpi, bool) else 0.0
        if actual_w != expected_w or actual_h != expected_h:
            return CalibAlert(
                code="resolution_changed",
                detail=(
                    f"画面尺寸 {actual_w}x{actual_h} 与标定 {expected_w}x{expected_h} 不符："
                    f"全部 ROI 坐标失效，已停止读取并告警（请按当前分辨率重新标定）"
                ),
                expected_size=(expected_w, expected_h),
                actual_size=(actual_w, actual_h),
                expected_dpi=expected_dpi,
                actual_dpi=actual_dpi,
                at=float(at),
            )
        if actual_dpi > 0.0 and abs(actual_dpi - expected_dpi) > _DPI_EPS:
            return CalibAlert(
                code="dpi_mismatch",
                detail=(
                    f"DPI 缩放 {actual_dpi:.2f} 与标定 {expected_dpi:.2f} 不符："
                    f"像素坐标会被系统缩放，已停止读取并告警（请恢复系统缩放或重新标定）"
                ),
                expected_size=(expected_w, expected_h),
                actual_size=(actual_w, actual_h),
                expected_dpi=expected_dpi,
                actual_dpi=actual_dpi,
                at=float(at),
            )
        return None

    def _enter_calib_reject(self) -> None:
        """进入"标定不符"状态：清空全部缓存并作废慢线，避免旧结论被继续消费。

        ``_last_captured_at`` 刻意保留：它只用于"采集是否卡死"的判定，与坐标系无关，
        清掉会让后续没帧时失去 ``CAPTURE_STALLED`` 证据。
        """
        if self._calib_reject:
            return
        last_captured_at = self._last_captured_at
        self.reset()
        self._last_captured_at = last_captured_at
        self._calib_reject = True

    def _health(self, degraded: DegradedState) -> PerceptionHealth:
        backend = "none"
        slow_p95 = 0.0
        if self._slow is not None:
            backend = str(getattr(self._slow, "backend_name", "none"))
            stats = getattr(self._slow, "stats", None)
            if callable(stats):
                slow_p95 = float(stats().elapsed_ms_p95)
        return PerceptionHealth(
            backend=backend,
            degraded=degraded,
            fast_ms_p99=self._timers.percentile("total", 99.0),
            slow_ms_p95=slow_p95,
            calib_hash=self._calib.hash,
            model_hash=self._model_hash,
        )

    def _hash_model(self) -> str:
        """模型文件的 sha256（缺失时为空串，绝不编造）。"""
        path = self._model_root / self._calib.model.path
        if not path.is_file():
            return ""
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        return f"sha256:{digest.hexdigest()}"
