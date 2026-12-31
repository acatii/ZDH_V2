"""采集监督器：降级链、重建、判据与单槽发布。

分两层，刻意拆开：

- ``CaptureCore``：**纯逻辑**（不建线程、不 sleep），靠注入的时钟与现成后端对象工作，
  因此降级/回切/黑屏/帧年龄等判据可以穷举单测，不依赖真实窗口与真机；
- ``CaptureService``：**线程壳**，负责起停、按帧率节拍调用、把结果发布进
  ``core.slots.LatestSlot``（容量恒为 1）并驱动 ``SafetyStateMachine``。

降级/回切规则（M0 拍板后定稿）：
1. 降级本身**不改变安全等级**，只做"告警 + 降频 + 放宽新鲜度阈值"；
2. 只有"2s 窗口实测 fps < min_fps（且已无更差后端可退）"、"连续黑屏"、"失焦/最小化"
   才进入 L1 及以上；前两条分别对应 ``FPS_LOW`` 与 ``BLACK_SCREEN`` / ``FOCUS_LOST``；
3. 回切（升级）需要"连续探测成功 + 最短停留时间"，避免反复抖动。
4. **目标消失（``TARGET_GONE``）不进降级链**：换后端采不到同一个目标，重建/降级纯属浪费，
   且会把整条链打死落到 L2（一次掉线就要人工复位）。因此目标消失只做三件事：
   抬 ``TARGET_GONE``（L1 软暂停）→ 作废旧帧与旧几何 → 等目标回来后强制重建一次。

标定守卫（M2 新增，见 ``capture/calibration.py``）：
5. **启动期**：第一帧与标定几何（尺寸 / DPI）不符 → 直接拒绝启动（抛 ``CalibrationMismatch``），
   绝不"先跑起来再说"；
6. **运行期**：帧几何与标定不符 → 抬 ``RESOLUTION_CHANGED``（L1，首个动作 ``RELEASE_ALL``）并
   **锁存**：只要画面没回到标定几何（或用户没显式 ``recalibrate()``），就不允许自动恢复。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from core.contracts import FramePacket
from core.slots import LatestSlot

import capture.win32 as w32
from capture.calibration import CalibrationMismatch, ExpectedGeometry
from capture.config import CaptureConfig
from capture.frame import (
    BYTES_PER_PIXEL,
    CapturedFrame,
    FrameSource,
    FrameSurface,
    GrabResult,
    GrabStatus,
    SourceState,
)
from capture.safety import SafetyAction, SafetySnapshot, SafetyStateMachine, Trigger


# --------------------------------------------------------------------------------------
# 亮度判据
# --------------------------------------------------------------------------------------


def measure_luma(surface: FrameSurface, grid: int) -> tuple[float, float]:
    """稀疏采样测亮度，返回 ``(均值, 标准差)``（0~255）。

    只读 ``grid*grid`` 个点，成本与分辨率无关；用于把"又暗又均匀"与"暗但有内容"区分开
    ——单纯看平均亮度会把过场黑边、UI 变暗误判成黑屏。
    """
    if grid < 2:
        raise ValueError(f"grid 至少为 2，实际 {grid}")
    pixels = surface.pixels
    stride = surface.stride
    width = surface.width
    height = surface.height
    xs = [min(width - 1, (width - 1) * i // (grid - 1)) for i in range(grid)]
    ys = [min(height - 1, (height - 1) * i // (grid - 1)) for i in range(grid)]
    total = 0.0
    total_sq = 0.0
    count = 0
    for y in ys:
        row = y * stride
        for x in xs:
            off = row + x * BYTES_PER_PIXEL
            # BGRA8：0.114B + 0.587G + 0.299R（整数近似，够用且快）
            luma = 0.114 * pixels[off] + 0.587 * pixels[off + 1] + 0.299 * pixels[off + 2]
            total += luma
            total_sq += luma * luma
            count += 1
    mean = total / count
    variance = max(0.0, total_sq / count - mean * mean)
    return mean, variance**0.5


def is_black_surface(surface: FrameSurface, cfg: CaptureConfig) -> bool:
    """按配置判定"又暗又均匀"。"""
    mean, std = measure_luma(surface, cfg.black_grid)
    return mean <= cfg.black_luma_threshold and std <= cfg.black_var_threshold


# --------------------------------------------------------------------------------------
# 监督器纯逻辑
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CaptureSnapshot:
    """采集侧只读快照（UI 健康面板 / 日志 / 上层判定共用）。"""

    backend: str
    state: SourceState
    generation: int
    fps: float
    stale: bool
    frame_age_ms: float | None
    black_streak: int
    consecutive_failures: int
    rebuild_count: int
    backend_since: float
    alerts: tuple[str, ...]
    triggers: tuple[Trigger, ...]
    safety: SafetySnapshot
    target_present: bool = True
    calibration_ok: bool = True
    """当前帧是否与标定几何一致（未声明标定时恒 True）。"""

    calibration_detail: str = ""
    """不一致时的可读原因（与 `CalibrationMismatch` 文案一致），一致时为空串。"""

    @property
    def paused(self) -> bool:
        """是否应视为"暂停"（L1 及以上）。"""
        return self.safety.level.value > 0


class CaptureCore:
    """采集决策核心：吃 ``GrabResult``，吐 ``CapturedFrame``，并维护健康/触发源。"""

    def __init__(
        self,
        chain: Sequence[tuple[str, FrameSource]],
        cfg: CaptureConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
        start_index: int = 0,
        backend_since: float | None = None,
    ) -> None:
        if not chain:
            raise ValueError("降级链不能为空")
        self._chain = list(chain)
        self._cfg = cfg
        self._clock = clock
        self._index = max(0, min(start_index, len(chain) - 1))
        now = clock()
        self._backend_since = now if backend_since is None else backend_since

        self._opened = False
        self._seq = 0
        self._content_seq = 0
        self._generation = 0
        self._last_frame: CapturedFrame | None = None
        self._last_geometry: tuple[int, int, float] | None = None
        self._last_new_frame_at = now
        self._consecutive_failures = 0
        self._rebuild_attempts = 0
        self._rebuild_count = 0
        self._black_streak = 0
        self._black_since: float | None = None
        self._last_grab_times: deque[float] = deque()
        self._fps_window_started_at = now
        self._alerts: deque[str] = deque(maxlen=16)
        self._triggers: dict[Trigger, float] = {}
        self._upgrade_hits = 0
        self._last_upgrade_probe_at = 0.0
        self._grab_ms: deque[float] = deque(maxlen=120)
        self._failed_backends: set[int] = set()
        # ---- 目标存活（窗口/进程）状态 ----
        self._target_hwnd = 0
        self._target_pid = 0
        self._target_missing = False
        self._target_authoritative = False
        self._next_target_poll_at = now
        # ---- 标定几何守卫（尺寸 / DPI）----
        self._expected = ExpectedGeometry(
            width=int(cfg.expected_client_width),
            height=int(cfg.expected_client_height),
            dpi_scale=float(cfg.expected_dpi_scale),
            dpi_tolerance=float(cfg.dpi_tolerance),
        )
        self._calib_mismatch: CalibrationMismatch | None = None

    # ------------------------------------------------------------------ 查询

    @property
    def backend(self) -> str:
        """当前后端名。"""
        return self._chain[self._index][0]

    @property
    def source(self) -> FrameSource:
        """当前后端实例。"""
        return self._chain[self._index][1]

    @property
    def generation(self) -> int:
        """重建代数；变化即坐标映射可能失效。"""
        return self._generation

    @property
    def last_frame(self) -> CapturedFrame | None:
        """最近一次发布的帧。"""
        return self._last_frame

    @property
    def triggers(self) -> tuple[Trigger, ...]:
        """当前激活的安全触发源（供 ``SafetyStateMachine.apply`` 对齐）。"""
        return tuple(sorted(self._triggers, key=lambda t: t.value))

    @property
    def has_alternative(self) -> bool:
        """是否还有更差的后端可退。"""
        return self._index < len(self._chain) - 1

    def fps(self, now: float) -> float:
        """滑动窗口内的**采集活性**帧率（含"无新帧"的复用，静态画面不会误判掉帧）。

        窗口未填满时返回 0（"未知"），避免启动瞬间把 3 帧/50ms 误判成低帧率而立刻降级。
        """
        window = self._cfg.fps_window_s
        if (now - self._fps_window_started_at) < window:
            return 0.0
        self._prune_grab_times(now)
        return len(self._last_grab_times) / window

    def snapshot(self, safety: SafetySnapshot, now: float) -> CaptureSnapshot:
        """拼装只读快照。"""
        frame = self._last_frame
        age = frame.age_ms(now) if frame is not None else None
        return CaptureSnapshot(
            backend=self.backend,
            state=self._state(now),
            generation=self._generation,
            fps=self.fps(now),
            stale=bool(frame.stale) if frame is not None else True,
            frame_age_ms=age,
            black_streak=self._black_streak,
            consecutive_failures=self._consecutive_failures,
            rebuild_count=self._rebuild_count,
            backend_since=self._backend_since,
            alerts=tuple(self._alerts),
            triggers=self.triggers,
            safety=safety,
            target_present=not self._target_missing,
            calibration_ok=self._calib_mismatch is None,
            calibration_detail=str(self._calib_mismatch) if self._calib_mismatch else "",
        )

    def next_interval_ms(self) -> float:
        """当前应遵循的采集间隔：主后端按目标帧率，兜底后端降频。"""
        cfg = self._cfg
        fps = cfg.target_fps if self._index == 0 else cfg.degraded_fps
        return 1000.0 / float(fps)

    def pause_frame_age_ms(self) -> float:
        """当前生效的暂停门限（兜底后端放宽）。"""
        return (
            self._cfg.pause_frame_age_ms
            if self._index == 0
            else self._cfg.degraded_pause_frame_age_ms
        )

    # ------------------------------------------------------------------ 生命周期

    def open_current(self) -> None:
        """打开当前后端；失败即降级，直到链尾。"""
        while True:
            source = self.source
            try:
                source.open(self._cfg)
            except Exception as exc:  # noqa: BLE001 - 任何后端失败都只能降级
                self._alert(f"open_failed:{self.backend}:{type(exc).__name__}")
                if not self._degrade(self._clock(), reason="open_failed"):
                    self._opened = False
                    raise
                continue
            self._opened = True
            self._backend_since = self._clock()
            self._fps_window_started_at = self._clock()
            self._seed_target()
            return

    def close(self) -> None:
        """关闭当前后端（幂等）。"""
        try:
            self.source.close()
        except Exception:  # noqa: BLE001
            pass
        self._opened = False

    # ------------------------------------------------------------------ 标定守卫（尺寸 / DPI）

    @property
    def expected_geometry(self) -> ExpectedGeometry:
        """当前生效的标定几何（未声明时 `declared=False`）。"""
        return self._expected

    @property
    def calibration_mismatch(self) -> CalibrationMismatch | None:
        """当前是否存在标定不一致（`None` = 一致或未声明标定）。"""
        return self._calib_mismatch

    def verify_calibration(self, attempts: int = 3) -> CalibrationMismatch | None:
        """启动期标定校验：抓第一帧比对几何，不符即抛 `CalibrationMismatch`。

        为什么必须在 `start()` 之前做：一旦采集线程跑起来，感知层就会开始消费帧并产出
        基于错误 ROI 的决策。那时再发现"尺寸不对"，手上可能已经按下去了。

        抓不到帧（`FAILED` / `NO_NEW_FRAME`）时**不在这里拒绝**：链路本身坏了由降级/安全
        链路负责，把"没帧"也算成"标定不符"会让排障方向完全错。
        """
        if not self._expected.declared:
            return None
        frame = None
        for _ in range(max(1, attempts)):
            try:
                result = self.source.grab(int(self._cfg.grab_deadline_ms))
            except Exception as exc:  # noqa: BLE001 - 抓帧异常交给正常链路
                self._alert(f"calibration_skip:grab:{type(exc).__name__}")
                return None
            if result.frame is not None:
                frame = result.frame
                break
        if frame is None:
            self._alert("calibration_skip:no_frame")
            return None
        mismatch = self._expected.mismatch(frame.width, frame.height, frame.dpi_scale)
        if mismatch is not None:
            self._calib_mismatch = mismatch
            self._alert(f"calibration_mismatch:startup:{mismatch.field}")
            raise mismatch
        return None

    def recalibrate(self, width: int, height: int, dpi_scale: float = 0.0) -> None:
        """接受一套新的标定几何（用户在 UI 里重新标定后调用）。

        这是**唯一**的解锁路径：只有人确认过新的分辨率/DPI，才允许把 `RESOLUTION_CHANGED`
        放下来。调用方必须同时更新感知层的标定文件，否则"采集放行、ROI 还指着老位置"。
        """
        self._expected = ExpectedGeometry(
            width=int(width),
            height=int(height),
            dpi_scale=float(dpi_scale),
            dpi_tolerance=self._cfg.dpi_tolerance,
        )
        self._calib_mismatch = None
        self._clear(Trigger.RESOLUTION_CHANGED)
        self._alert(f"recalibrated:{self._expected.describe()}")

    # ------------------------------------------------------------------ 目标存活

    @property
    def target_present(self) -> bool:
        """目标窗口/进程是否仍在（无窗口模式恒 True）。"""
        return not self._target_missing

    @property
    def target_hwnd(self) -> int:
        """监督器侧记录的目标句柄（供日志/UI 排障）。"""
        return self._target_hwnd

    def _target_watch_enabled(self) -> bool:
        """是否配置了具体目标窗口；整屏自检模式不做目标存活判定。"""
        cfg = self._cfg
        return bool(cfg.window_title_keyword or cfg.window_class)

    def _seed_target(self) -> None:
        """open 成功后记录目标句柄与 pid，供后续轮询比对。"""
        if not self._target_watch_enabled():
            self._target_hwnd = 0
            self._target_pid = 0
            self._target_missing = False
            self._target_authoritative = False
            return
        hwnd = w32.find_window(self._cfg.window_title_keyword, self._cfg.window_class)
        self._target_hwnd = int(hwnd)
        self._target_pid = w32.window_pid(hwnd) if hwnd else 0

    def poll_target(self, now: float) -> None:
        """目标存活轮询：消失即抬 ``TARGET_GONE``（L1 软暂停），回来后强制重建一次。

        三层检出，任何一层命中都算检出（全部是只读调用）：
        1. 后端每次 ``grab`` 自查（``IsWindow`` + 进程存活），延迟 ≈ 1 帧；
        2. 本方法按 ``target_poll_ms`` 兜底轮询，延迟 ≤ ``target_poll_ms``（默认 100ms）；
        3. 目标回来时按关键字重新定位 → ``_recover(force=True)``（``generation+1``、旧帧作废）。
        """
        if not self._target_watch_enabled():
            # 整屏自检模式：本层没有"目标窗口"的概念，因此**不碰**触发源——
            # 后端若显式上报过 TARGET_GONE，由 feed 在恢复出帧时撤销。
            return
        if now < self._next_target_poll_at:
            return
        self._next_target_poll_at = now + self._cfg.target_poll_ms / 1000.0

        status = w32.check_target(self._target_hwnd, self._target_pid)
        if status is w32.TargetStatus.OK:
            if self._target_missing:
                self._revive_target(now, "target_back")
            self._clear(Trigger.TARGET_GONE)
            return
        if status is w32.TargetStatus.UNAVAILABLE:
            # 非 Windows / 尚未取到句柄：无法判定。此时**既不抬也不清**触发源——
            # 后端已经明确上报过的"目标消失"不能被一个"判不了"覆盖掉。
            return

        # 句柄失效 / 进程退出：可能是"客户端重启、窗口重建"，按关键字再找一次。
        cfg = self._cfg
        hwnd = w32.find_window(cfg.window_title_keyword, cfg.window_class)
        if hwnd and w32.check_target(hwnd, 0) is w32.TargetStatus.OK:
            self._target_hwnd = int(hwnd)
            self._target_pid = w32.window_pid(hwnd)
            self._revive_target(now, "target_relocated")
            self._clear(Trigger.TARGET_GONE)
            return
        self._mark_target_missing(now, f"{status.value}:{self.backend}")

    def _mark_target_missing(self, now: float, reason: str, *, authoritative: bool = True) -> None:
        """目标消失：抬触发源并作废旧帧；**不**动重建/降级计数。"""
        if not self._target_missing:
            self._alert(f"target_gone:{reason}")
        self._target_missing = True
        self._target_authoritative = self._target_authoritative or authoritative
        self._raise(Trigger.TARGET_GONE, now)
        # 目标没了，旧帧与旧几何一律作废：下游不得再用它们做坐标类决策。
        self._last_frame = None
        self._last_geometry = None
        self._black_streak = 0
        self._black_since = None
        self._consecutive_failures = 0
        self._rebuild_attempts = 0
        self._last_new_frame_at = now

    def _revive_target(self, now: float, reason: str) -> None:
        """目标回来：新句柄意味着后端缓存全部作废，必须强制重建一次。"""
        self._target_missing = False
        self._target_authoritative = False
        self._alert(reason)
        self._recover(now, force=True)

    # ------------------------------------------------------------------ 主入口

    def feed(self, result: GrabResult, now: float) -> CapturedFrame | None:
        """处理一次抓取结果，返回可发布帧（``None`` 表示本轮不发布）。"""
        self._last_grab_times.append(now)
        status = result.status

        if status is GrabStatus.NEW_FRAME and result.frame is not None:
            self._consecutive_failures = 0
            self._rebuild_attempts = 0
            if self._target_missing and not self._target_authoritative:
                # 后端自己恢复了出帧（例如窗口被重建后重新定位成功）；
                # 若"消失"是监督器轮询给出的权威结论，则不允许被几帧画面推翻。
                self._target_missing = False
                self._clear(Trigger.TARGET_GONE)
                self._alert("target_back")
            return self._accept_frame(result.frame, now)

        if status is GrabStatus.NO_NEW_FRAME:
            self._consecutive_failures = 0
            return self._reuse_last(now)

        if status is GrabStatus.TARGET_GONE:
            # 目标窗口/进程消失：本轮立刻抬 TARGET_GONE（同轮即发布 L1 + RELEASE_ALL），
            # 并且**绝不**进入重建/降级计数——换后端也采不到同一个目标。
            self._mark_target_missing(now, result.error or "target_gone", authoritative=False)
            return None

        if status is GrabStatus.LOST:
            self._alert(f"lost:{self.backend}:{result.error or ''}")
            if self._recover(now):
                return None
            return None

        # FAILED
        self._consecutive_failures += 1
        self._alert(f"grab_failed:{self.backend}:{result.error or ''}")
        if self._consecutive_failures >= self._cfg.rebuild_max_attempts:
            self._recover(now)
        return None

    def tick(self, now: float) -> None:
        """周期性判据：目标存活、帧年龄、失焦、帧率、长期无新帧、回切探测。"""
        cfg = self._cfg
        frame = self._last_frame

        # 目标存活（窗口句柄 / 进程）：最先判，目标没了其余判据全部失去意义。
        self.poll_target(now)
        if self._target_missing:
            self._clear(Trigger.FRAME_TOO_OLD)
            self._clear(Trigger.FPS_LOW)
            self._clear(Trigger.BLACK_SCREEN)
            return

        # 帧年龄（双阈值的第一档：暂停门限）
        if frame is not None:
            age = frame.age_ms(now)
            if age > self.pause_frame_age_ms():
                self._raise(Trigger.FRAME_TOO_OLD, now)
            else:
                self._clear(Trigger.FRAME_TOO_OLD)

            if cfg.window_focus_required and cfg.window_title_keyword:
                if frame.packet.window_focused:
                    self._clear(Trigger.FOCUS_LOST)
                else:
                    self._raise(Trigger.FOCUS_LOST, now)

        # 黑屏触发源
        if self._black_streak >= cfg.black_consecutive:
            self._raise(Trigger.BLACK_SCREEN, now)
        else:
            self._clear(Trigger.BLACK_SCREEN)

        # 帧率判据：低于阈值时优先继续降级，已无退路才报 FPS_LOW
        fps = self.fps(now)
        if fps > 0.0 and fps < cfg.min_fps:
            if self.has_alternative and self._degrade(now, reason="fps_low"):
                self._clear(Trigger.FPS_LOW)
            else:
                self._raise(Trigger.FPS_LOW, now)
        else:
            self._clear(Trigger.FPS_LOW)

        # 长期无新帧：探测重建（区分"静止画面"与"链路僵死"）
        stale_ms = (now - self._last_new_frame_at) * 1000.0
        if stale_ms > cfg.stale_suspect_ms and self._opened and not self._target_missing:
            self._alert("stale_suspect")
            self._recover(now, force=True)

        self._maybe_upgrade(now)

    # ------------------------------------------------------------------ 帧处理

    def _accept_frame(self, raw, now: float) -> CapturedFrame:
        """新帧：编序号、跑黑屏判据、几何突变检测、标定一致性判定。"""
        cfg = self._cfg
        geometry = (raw.width, raw.height, round(float(raw.dpi_scale), 3))
        changed = self._last_geometry is not None and geometry != self._last_geometry
        if changed:
            # 分辨率 / DPI 突变：坐标映射全部失效，必须重建并等稳定。
            self._alert(f"geometry_changed:{self._last_geometry}->{geometry}")
            self._raise(Trigger.RESOLUTION_CHANGED, now)
            self._recover(now, force=True)
        self._last_geometry = geometry

        mismatch = self._expected.mismatch(raw.width, raw.height, raw.dpi_scale)
        self._calib_mismatch = mismatch
        if mismatch is not None:
            # 与标定不符：**锁存** RESOLUTION_CHANGED（L1 + RELEASE_ALL）。
            # 关键点是"锁存"：画面稳定下来不等于标定恢复，未知标定下绝不允许自动回 L0。
            self._raise(Trigger.RESOLUTION_CHANGED, now)
        elif not changed:
            # 未声明标定，或已回到标定几何：按既有逻辑解除（升档后至少保持一帧）。
            self._clear(Trigger.RESOLUTION_CHANGED)

        black = bool(raw.black_suspect)
        if cfg.enable_black_check and raw.surface is not None:
            black = black or is_black_surface(raw.surface, cfg)
        if black:
            self._black_streak += 1
            if self._black_since is None:
                self._black_since = now
        else:
            self._black_streak = 0
            self._black_since = None

        self._seq += 1
        self._content_seq += 1
        self._last_new_frame_at = now
        frame = CapturedFrame(
            packet=FramePacket(
                frame_seq=self._seq,
                captured_at=now,
                width=int(raw.width),
                height=int(raw.height),
                is_black=black,
                window_focused=bool(raw.window_focused),
                source_name=self.backend,
            ),
            content_seq=self._content_seq,
            stale=False,
            generation=self._generation,
            surface=raw.surface,
        )
        self._last_frame = frame
        return frame

    def _reuse_last(self, now: float) -> CapturedFrame | None:
        """无新帧：复用上一帧（``captured_at`` 不变，``stale=True``）。"""
        if not self._cfg.allow_stale_reuse or self._last_frame is None:
            self._consecutive_failures += 1
            return None
        previous = self._last_frame
        self._seq += 1
        frame = CapturedFrame(
            packet=FramePacket(
                frame_seq=self._seq,
                # 刻意保持原 captured_at：这是下游识别"内容未变"的唯一信号。
                captured_at=previous.packet.captured_at,
                width=previous.packet.width,
                height=previous.packet.height,
                is_black=previous.packet.is_black,
                window_focused=previous.packet.window_focused,
                source_name=self.backend,
            ),
            content_seq=previous.content_seq,
            stale=True,
            generation=self._generation,
            surface=previous.surface,
        )
        self._last_frame = frame
        return frame

    # ------------------------------------------------------------------ 重建 / 降级 / 回切

    def _recover(self, now: float, force: bool = False) -> bool:
        """原地重建当前后端；失败则降级。返回是否仍可用。"""
        if not self._opened and not force:
            return False
        self._rebuild_attempts += 1
        self._alert(f"rebuild:{self.backend}:{self._rebuild_attempts}")
        try:
            self.source.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.source.open(self._cfg)
        except Exception as exc:  # noqa: BLE001
            self._alert(f"rebuild_failed:{self.backend}:{type(exc).__name__}")
            if self._rebuild_attempts >= self._cfg.rebuild_max_attempts:
                return self._degrade(now, reason="rebuild_failed")
            return False
        # 重建成功：世代自增，作废旧帧（避免新旧坐标混用）
        self._generation += 1
        self._rebuild_count += 1
        self._rebuild_attempts = 0
        self._consecutive_failures = 0
        self._last_frame = None
        self._last_geometry = None
        self._last_new_frame_at = now
        self._opened = True
        self._fps_window_started_at = now
        mark = getattr(self.source, "mark_rebuilt", None)
        if callable(mark):
            mark()
        return True

    def _degrade(self, now: float, reason: str) -> bool:
        """退到下一个后端；无路可退则返回 False（上层据此落 L2）。"""
        if not self.has_alternative:
            self._raise(Trigger.SOURCE_LOST, now)
            return False
        try:
            self.source.close()
        except Exception:  # noqa: BLE001
            pass
        self._index += 1
        self._failed_backends.add(self._index)
        self._alert(f"degrade->{self.backend}:{reason}")
        self._rebuild_attempts = 0
        self._consecutive_failures = 0
        self._black_streak = 0
        self._last_frame = None
        self._last_geometry = None
        self._upgrade_hits = 0
        self._last_upgrade_probe_at = now
        self._last_grab_times.clear()
        try:
            self.source.open(self._cfg)
        except Exception as exc:  # noqa: BLE001 - 降级目标也打不开就继续退
            self._alert(f"degrade_open_failed:{self.backend}:{type(exc).__name__}")
            self._opened = False
            return self._degrade(now, reason="degrade_open_failed")
        self._opened = True
        self._backend_since = now
        self._last_new_frame_at = now
        self._fps_window_started_at = now
        self._seed_target()
        return True

    def _maybe_upgrade(self, now: float) -> None:
        """回切探测：连续成功 + 最短停留时间才升级，避免抖动。"""
        cfg = self._cfg
        if self._index == 0:
            return
        if (now - self._backend_since) < cfg.min_dwell_s:
            return
        if (now - self._last_upgrade_probe_at) < cfg.upgrade_probe_interval_s:
            return
        self._last_upgrade_probe_at = now
        candidate_index = self._index - 1
        name, candidate = self._chain[candidate_index]
        try:
            probe = candidate.probe(self._cfg)
        except Exception:  # noqa: BLE001
            probe = None
        if probe is None or not probe.available:
            self._upgrade_hits = 0
            return
        try:
            candidate.open(self._cfg)
            candidate.close()
        except Exception:  # noqa: BLE001
            self._upgrade_hits = 0
            return
        self._upgrade_hits += 1
        if self._upgrade_hits < cfg.upgrade_confirm_count:
            return
        self._alert(f"upgrade->{name}")
        try:
            self.source.close()
        except Exception:  # noqa: BLE001
            pass
        self._index = candidate_index
        self._upgrade_hits = 0
        self._generation += 1
        self._last_frame = None
        self._last_geometry = None
        try:
            self.source.open(self._cfg)
        except Exception as exc:  # noqa: BLE001 - 回切失败就留在原后端，不算错误
            self._alert(f"upgrade_failed:{name}:{type(exc).__name__}")
            self._index += 1
            self._opened = False
            return
        self._opened = True
        self._backend_since = now
        self._last_new_frame_at = now
        self._last_grab_times.clear()
        self._fps_window_started_at = now
        self._seed_target()

    # ------------------------------------------------------------------ 小工具

    def _prune_grab_times(self, now: float) -> None:
        window = self._cfg.fps_window_s
        while self._last_grab_times and (now - self._last_grab_times[0]) > window:
            self._last_grab_times.popleft()

    def _alert(self, message: str) -> None:
        if not self._alerts or self._alerts[-1] != message:
            self._alerts.append(message)

    def _raise(self, trigger: Trigger, now: float) -> None:
        self._triggers.setdefault(trigger, now)

    def _clear(self, trigger: Trigger) -> None:
        self._triggers.pop(trigger, None)

    def _state(self, now: float) -> SourceState:
        if not self._opened:
            return SourceState.LOST
        if self._target_missing:
            # 源本身没坏，但目标没了 = 当前采集不可用；原因由 TARGET_GONE 触发源携带。
            return SourceState.LOST
        if self._triggers.get(Trigger.SOURCE_LOST) is not None:
            return SourceState.LOST
        if self._rebuild_attempts > 0:
            return SourceState.RECOVERING
        if self._index > 0 or self._triggers:
            return SourceState.DEGRADED
        return SourceState.OK


# --------------------------------------------------------------------------------------
# 线程壳
# --------------------------------------------------------------------------------------


class CaptureService:
    """采集服务：独立线程 + 单槽发布 + 安全状态机联动。

    单槽直接复用 ``core.slots.LatestSlot``（容量恒为 1），不另造队列：写入即覆盖，
    读取不清空，永不阻塞 —— 积压旧帧比丢帧更危险。
    """

    def __init__(
        self,
        chain: Sequence[tuple[str, FrameSource]],
        cfg: CaptureConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        safety: SafetyStateMachine | None = None,
        name: str = "capture",
    ) -> None:
        self._cfg = cfg or CaptureConfig()
        self._clock = clock
        self._core = CaptureCore(chain, self._cfg, clock=clock)
        self._safety = safety or SafetyStateMachine(self._cfg.safety)
        self._slot: LatestSlot[CapturedFrame] = LatestSlot(f"{name}-frame")
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._actions: deque[SafetyAction] = deque(maxlen=32)
        self._actions_lock = threading.Lock()
        self._last_error: str | None = None
        self._name = name

    # ------------------------------------------------------------------ 属性

    @property
    def slot(self) -> LatestSlot[CapturedFrame]:
        """单槽（容量 1），上层可直接读，也可走 ``latest()``。"""
        return self._slot

    @property
    def safety(self) -> SafetyStateMachine:
        """安全状态机（供上层读取等级 / 人工复位）。"""
        return self._safety

    @property
    def core(self) -> CaptureCore:
        """决策核心（测试与诊断可读）。"""
        return self._core

    @property
    def calibration_mismatch(self) -> CalibrationMismatch | None:
        """当前标定不一致（`None` = 一致或未声明标定）；UI 据此提示"请重新标定"。"""
        return self._core.calibration_mismatch

    def recalibrate(self, width: int, height: int, dpi_scale: float = 0.0) -> None:
        """接受新标定并解除 `RESOLUTION_CHANGED` 锁存（人工确认后才允许继续跑）。"""
        self._core.recalibrate(width, height, dpi_scale)

    @property
    def running(self) -> bool:
        """线程是否在跑。"""
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------ 生命周期

    def start(self) -> None:
        """打开后端 → 校验标定 → 启动采集线程。

        标定不符时**拒绝启动**（抛 `CalibrationMismatch` 并关掉刚打开的后端）：宁可让用户
        先重新标定，也不能带着错误尺寸跑出错误按键。
        """
        if self.running:
            return
        self._core.open_current()
        try:
            self._core.verify_calibration()
        except BaseException:
            self._core.close()
            raise
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name=f"{self._name}-thread", daemon=True)
        self._thread.start()

    def stop(self, timeout_s: float = 2.0) -> None:
        """停止采集线程并关闭后端；幂等。"""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout_s)
        self._thread = None
        self._core.close()
        with self._actions_lock:
            self._actions.append(
                self._safety.force_release(self._clock(), reason="capture_stop")[0]
            )

    # ------------------------------------------------------------------ 读取

    def latest(self, max_age_ms: float | None = None) -> CapturedFrame | None:
        """取最新帧；``max_age_ms`` 给定时超过年龄返回 None（精确动作门限用）。

        默认按"精确动作门限" ``max_frame_age_ms`` 校验，调用方不需要自己算年龄。
        """
        frame = self._slot.get()
        if frame is None:
            return None
        limit = self._cfg.max_frame_age_ms if max_age_ms is None else max_age_ms
        if frame.age_ms(self._clock()) > limit:
            return None
        return frame

    def snapshot(self) -> CaptureSnapshot:
        """健康快照。"""
        return self._core.snapshot(self._safety.snapshot(), self._clock())

    def drain_actions(self) -> tuple[SafetyAction, ...]:
        """取走待执行的安全动作（顺序已由状态机保证：升档时首个必为 ``RELEASE_ALL``）。"""
        with self._actions_lock:
            actions = tuple(self._actions)
            self._actions.clear()
        return actions

    # ------------------------------------------------------------------ 线程主体

    def _loop(self) -> None:
        while not self._stop.is_set():
            interval_ms = self._core.next_interval_ms()
            deadline_ms = max(1, int(min(interval_ms, self._cfg.grab_deadline_ms)))
            started = self._clock()
            try:
                result = self._core.source.grab(deadline_ms)
            except Exception as exc:  # noqa: BLE001 - 插件违规抛异常时不能带走采集线程
                self._last_error = f"{type(exc).__name__}: {exc}"
                result = GrabResult.failed(self._last_error)
            now = self._clock()
            try:
                frame = self._core.feed(result, now)
            except Exception as exc:  # noqa: BLE001 - 判据内部异常同样不允许打断线程
                self._last_error = f"feed:{type(exc).__name__}: {exc}"
                frame = None
            if frame is not None:
                self._slot.put(frame)

            self._core.tick(now)
            self._publish_safety(now)

            # 节拍控制：确保不超过目标/降级帧率
            budget_s = interval_ms / 1000.0
            elapsed = self._clock() - started
            wait_s = budget_s - elapsed
            if wait_s > 0:
                self._stop.wait(wait_s)

    def _publish_safety(self, now: float) -> None:
        """把触发源对齐到状态机，并把产出动作塞进待执行队列。"""
        actions = self._safety.apply(self._core.triggers, now)
        if not actions:
            return
        with self._actions_lock:
            self._actions.extend(actions)


__all__ = [
    "measure_luma",
    "is_black_surface",
    "CaptureSnapshot",
    "CaptureCore",
    "CaptureService",
]
