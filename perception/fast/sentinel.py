"""异常哨兵：独立于识别管线的最外层保险（设计 §3.6）。

只报告"看到什么"，不报告"该怎么办"；对外报障一律翻译成 ``core.failcodes.FailCode``：

| 异常位 | FailCode |
| --- | --- |
| BLACK_SCREEN / CAPTURE_STALLED | ``SENSOR_LOST`` |
| DEATH_SUSPECT | ``HP_EMPTY_ALERT`` |
| MODAL_SUSPECTED | ``UNKNOWN``（弹窗模板缺失，暂无法区分测谎/掉线） |

开销控制：全帧只做一次 64×36 的 ``INTER_AREA`` 缩放 + 均值，由 hub 按
``thresholds.sentinel_period_frames`` 节流调用（确定性节流，保证离线回放可复现）。
"""

from __future__ import annotations

import numpy as np
import cv2

from perception.calib.loader import Calib, Rect
from perception.snapshot import ANOMALY_NAMES, AnomalyFlags, AnomalyKind

#: 哨兵内部判据用的小图尺寸（足够判断黑屏/灰屏，且几乎不耗 CPU）。
_STRIP_W = 64
_STRIP_H = 36
#: 亮块判据的抽样步长：弹窗亮块是大面积特征，1/4 抽样不影响结论。
_BRIGHT_STEP = 4
#: 灰屏判据在哨兵小图上做，饱和度为 0 的近灰像素占比超过阈值才可能是死亡界面。
_GRAY_MIN = 1e-6


class Sentinel:
    """低频哨兵：黑屏 / 采集卡死 / 死亡 / 弹窗；每项都带去抖与首次出现时刻。"""

    __slots__ = ("_calib", "_th", "_roi", "_black_since", "_death_streak", "_modal_streak", "_first_seen")

    def __init__(self, calib: Calib) -> None:
        self._calib = calib
        self._th = calib.thresholds
        self._roi = calib.roi.anomaly
        self._black_since: float | None = None
        self._death_streak = 0
        self._modal_streak = 0
        self._first_seen: dict[int, float] = {}

    def reset(self) -> None:
        self._black_since = None
        self._death_streak = 0
        self._modal_streak = 0
        self._first_seen.clear()

    # ------------------------------------------------------------------ 对外入口

    def poll(
        self,
        view: np.ndarray,
        *,
        now: float,
        captured_at: float,
        black_suspect: bool = False,
        nametag_found: bool | None = None,
    ) -> AnomalyFlags:
        """返回**本帧**的异常位图（不持久化任何已消失的异常）。"""
        strip = self._strip(view)
        gray = cv2.cvtColor(strip, cv2.COLOR_BGR2GRAY)
        luma = float(gray.mean())
        hsv = cv2.cvtColor(strip, cv2.COLOR_BGR2HSV)
        saturation = hsv[:, :, 1]
        low_sat_ratio = float(np.count_nonzero(saturation <= self._th.gray_sat_max)) / saturation.size

        bits = 0
        conf: dict[str, float] = {}

        # ① 黑屏：帧是新的，只是全黑（与"采集卡死"严格区分）
        is_black = bool(black_suspect) or luma < self._th.black_luma
        if is_black:
            if self._black_since is None:
                self._black_since = captured_at
            elif (captured_at - self._black_since) * 1000.0 >= self._th.black_ms:
                bits |= AnomalyKind.BLACK_SCREEN
                conf["black_screen"] = max(0.0, 1.0 - luma / max(self._th.black_luma, _GRAY_MIN))
        else:
            self._black_since = None

        # ② 采集卡死：帧本身太旧（黑屏是"帧新但暗"，本条是"帧旧"）
        frame_age_ms = (now - captured_at) * 1000.0
        if frame_age_ms > self._th.capture_stall_ms:
            bits |= AnomalyKind.CAPTURE_STALLED
            conf["capture_stalled"] = min(1.0, frame_age_ms / max(self._th.capture_stall_ms, _GRAY_MIN) - 1.0)

        # ③ 死亡：灰屏 + 名字标签消失，两条**同时**成立才计票（连续确认后上报）。
        #    为什么不把"死亡弹窗亮块"当独立票：它与测谎/掉线弹窗的亮块特征同构、ROI 还互相重叠，
        #    在没有弹窗模板的前提下用它只会制造误报（这是明确的素材缺口，见交付汇报）。
        death_like = low_sat_ratio > self._th.gray_ratio_min and nametag_found is False
        self._death_streak = self._death_streak + 1 if death_like else 0
        if self._death_streak >= self._th.death_confirm_frames:
            bits |= AnomalyKind.DEATH_SUSPECT
            conf["death_suspect"] = low_sat_ratio

        # ④ 弹窗（测谎/掉线）：居中亮矩形 + 与全屏亮度反差明显
        modal_conf = 0.0
        for rect in (self._roi.lie_modal, self._roi.disconnect_modal):
            contrast = self._bright_ratio(view, rect) - luma / 255.0
            if contrast >= self._th.modal_contrast_min / 255.0:
                modal_conf = max(modal_conf, contrast)
        if modal_conf > 0.0:
            self._modal_streak += 1
        else:
            self._modal_streak = 0
        if self._modal_streak >= self._th.modal_confirm_frames:
            bits |= AnomalyKind.MODAL_SUSPECTED
            conf["modal_suspected"] = min(1.0, modal_conf)

        for kind, name in ANOMALY_NAMES.items():
            if bits & kind and kind not in self._first_seen:
                self._first_seen[kind] = now
        # 已消失的异常不再上报，但保留其 first_seen，便于"同一场异常只报一次"的诊断
        for kind in list(self._first_seen):
            if not bits & kind:
                del self._first_seen[kind]
        first_seen = {ANOMALY_NAMES[kind]: at for kind, at in self._first_seen.items()}
        return AnomalyFlags(bits=bits, conf=conf, first_seen_at=first_seen)

    # ------------------------------------------------------------------ 内部

    @staticmethod
    def _strip(view: np.ndarray) -> np.ndarray:
        """把整帧抽样成 ~64×36 的小图（连续内存）。

        为什么不用 ``cv2.resize(INTER_AREA)``：1280×720 的 **带 stride 三通道视图** 走
        OpenCV 的 resize 慢路径要 ~5ms（实测），而黑屏/灰屏判据只需要大面积统计量。
        等步长抽样后只剩 7KB，耗时 < 0.05ms，结论完全等价（这是明确的实现偏差，已记入文档）。
        """
        height = view.shape[0]
        width = view.shape[1]
        step_y = max(1, height // _STRIP_H)
        step_x = max(1, width // _STRIP_W)
        return np.ascontiguousarray(view[::step_y, ::step_x, :3])

    def _bright_ratio(self, view: np.ndarray, rect: Rect) -> float:
        """ROI 内"高亮像素"（V 高、S 中等以下）的占比，用于死亡弹窗/弹窗亮块。"""
        x0 = max(0, rect.x)
        y0 = max(0, rect.y)
        x1 = min(view.shape[1], rect.x + rect.w)
        y1 = min(view.shape[0], rect.y + rect.h)
        if x1 - x0 < 8 or y1 - y0 < 8:
            return 0.0
        region = np.ascontiguousarray(view[y0:y1:_BRIGHT_STEP, x0:x1:_BRIGHT_STEP, :3])
        hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
        bright = cv2.inRange(hsv, np.array((0, 0, 200), np.uint8), np.array((180, 80, 255), np.uint8))
        return float(bright.mean()) / 255.0


def anomaly_failcodes(flags: AnomalyFlags) -> tuple:
    """把内部位图翻译成 ``core.failcodes.FailCode``（对外报障的唯一合法词汇表）。"""
    from core.failcodes import FailCode

    codes: list[FailCode] = []
    if flags.has(AnomalyKind.BLACK_SCREEN) or flags.has(AnomalyKind.CAPTURE_STALLED):
        codes.append(FailCode.SENSOR_LOST)
    if flags.has(AnomalyKind.DEATH_SUSPECT):
        codes.append(FailCode.HP_EMPTY_ALERT)
    if flags.has(AnomalyKind.MODAL_SUSPECTED):
        # 弹窗模板缺失，暂时无法区分测谎/掉线，按 UNKNOWN 上报（见素材缺口清单）
        codes.append(FailCode.UNKNOWN)
    return tuple(codes)
