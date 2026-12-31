"""异常哨兵：独立于识别管线的最外层保险（设计 §3.6）。

只报告"看到什么"，不报告"该怎么办"；对外报障一律翻译成 ``core.failcodes.FailCode``：

| 异常位 | FailCode |
| --- | --- |
| BLACK_SCREEN / CAPTURE_STALLED | ``SENSOR_LOST`` |
| DEATH_SUSPECT | ``HP_EMPTY_ALERT`` |
| MODAL_SUSPECTED | ``UNKNOWN``（掉线/测谎无模板，暂无法区分） |

死亡判据有两条**并联**通路（任一连续确认即上报）：
1. 灰屏 + 名字标签消失——原设计通路，适用于"死亡后画面变灰"的官方客户端；
2. **死亡弹窗模板匹配**——真机素材（WingsMS 私服）实测死亡时画面**完全不灰**（低饱和像素
   占比仅 0.20，远低于 0.85），且名字标签仍在，灰屏通路必然漏报；因此改用真截图截取的
   弹窗模板做 NCC 匹配（实测 death=1.00 / live=0.07，见 ``docs/PERCEPTION_DESIGN.md`` §15.5）。
   模板缺失时该通路自动关闭，行为退回通路 1（不抛异常、不假装识别）。

开销控制：全帧只做一次 64×36 的等步长抽样 + 均值，由 hub 按
``thresholds.sentinel_period_frames`` 节流调用（确定性节流，保证离线回放可复现）；
模板匹配只在 280×140 的弹窗 ROI 上做 1/4 降采样，与整帧无关。
"""

from __future__ import annotations

import numpy as np
import cv2

from perception.calib.loader import Calib, ModalTemplateCfg, Rect, resolve_asset
from perception.snapshot import ANOMALY_NAMES, AnomalyFlags, AnomalyKind

#: 哨兵内部判据用的小图尺寸（足够判断黑屏/灰屏，且几乎不耗 CPU）。
_STRIP_W = 64
_STRIP_H = 36
#: 亮块判据的抽样步长：弹窗亮块是大面积特征，1/4 抽样不影响结论。
_BRIGHT_STEP = 4
#: 灰屏判据在哨兵小图上做，饱和度为 0 的近灰像素占比超过阈值才可能是死亡界面。
_GRAY_MIN = 1e-6
#: 弹窗模板的降采样倍数：1/4 后模板约 70×35，匹配耗时 <0.1ms，且对 ±1px 抖动不敏感。
_TPL_DOWNSCALE = 4
#: 降采样图的灰度标准差下限：平坦画面（纯色/黑屏）做 NCC 无意义，直接判 0。
_TPL_FLAT_STD = 1.0


class Sentinel:
    """低频哨兵：黑屏 / 采集卡死 / 死亡 / 弹窗；每项都带去抖与首次出现时刻。"""

    __slots__ = (
        "_calib",
        "_th",
        "_roi",
        "_tpl_cfg",
        "_tpl",
        "_black_since",
        "_death_streak",
        "_modal_streak",
        "_first_seen",
    )

    def __init__(self, calib: Calib) -> None:
        self._calib = calib
        self._th = calib.thresholds
        self._roi = calib.roi.anomaly
        self._tpl_cfg: ModalTemplateCfg | None = self._roi.death_template
        self._tpl: np.ndarray | None = self._load_template(self._tpl_cfg)
        self._black_since: float | None = None
        self._death_streak = 0
        self._modal_streak = 0
        self._first_seen: dict[int, float] = {}

    @property
    def death_template_ready(self) -> bool:
        """死亡弹窗模板是否可用（``False`` 时死亡判据只剩灰屏通路）。"""
        return self._tpl is not None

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

        # ③ 死亡：两条通路并联，连续确认后上报。
        #    通路 A「灰屏 + 名字标签消失」：官方客户端死亡会整屏变灰；
        #    通路 B「死亡弹窗模板」：WingsMS 私服死亡不变灰（真机实测低饱和占比 0.20），
        #    灰屏判据必然漏报，只能靠真截图模板；模板缺失时本通路自动关闭。
        #    为什么不把"弹窗亮块"当独立票：它与掉线/测谎弹窗的亮块特征同构、ROI 还互相重叠，
        #    在没有各自模板的前提下用它只会制造误报。
        template_score = self._template_score(view)
        gray_death = low_sat_ratio > self._th.gray_ratio_min and nametag_found is False
        template_death = template_score >= self._tpl_match_min()
        death_like = gray_death or template_death
        self._death_streak = self._death_streak + 1 if death_like else 0
        if self._death_streak >= self._th.death_confirm_frames:
            bits |= AnomalyKind.DEATH_SUSPECT
            conf["death_suspect"] = template_score if template_death else low_sat_ratio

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

    # ------------------------------------------------------------------ 死亡弹窗模板

    def _tpl_match_min(self) -> float:
        return self._tpl_cfg.match_min if self._tpl_cfg is not None else 2.0

    @staticmethod
    def _load_template(cfg: ModalTemplateCfg | None) -> np.ndarray | None:
        """读模板 PNG（灰度、1/``_TPL_DOWNSCALE`` 降采样）。

        缺失/损坏一律返回 ``None``（死亡判据退回灰屏通路），**绝不静默用假模板**。
        ``cv2.imread`` 不认非 ASCII 路径，因此走 ``imdecode(np.fromfile(...))``。
        """
        if cfg is None:
            return None
        path = resolve_asset(cfg.path)
        try:
            raw = np.fromfile(str(path), dtype=np.uint8)
        except OSError:
            return None
        if raw.size == 0:
            return None
        image = cv2.imdecode(raw, cv2.IMREAD_GRAYSCALE)
        if image is None or image.shape[0] < _TPL_DOWNSCALE or image.shape[1] < _TPL_DOWNSCALE:
            return None
        small = cv2.resize(
            image,
            (image.shape[1] // _TPL_DOWNSCALE, image.shape[0] // _TPL_DOWNSCALE),
            interpolation=cv2.INTER_AREA,
        )
        return small.astype(np.float32)

    def _template_score(self, view: np.ndarray) -> float:
        """死亡弹窗 ROI 与模板的归一化互相关最大值（0~1；模板缺失或画面平坦时为 0）。"""
        tpl = self._tpl
        cfg = self._tpl_cfg
        if tpl is None or cfg is None:
            return 0.0
        rect = self._roi.death_modal
        pad = int(cfg.search_pad)
        x0 = max(0, rect.x - pad)
        y0 = max(0, rect.y - pad)
        x1 = min(view.shape[1], rect.x + rect.w + pad)
        y1 = min(view.shape[0], rect.y + rect.h + pad)
        if x1 - x0 < rect.w or y1 - y0 < rect.h:
            return 0.0  # ROI 被画面裁切：基准失效，不猜
        region = np.ascontiguousarray(view[y0:y1, x0:x1, :3])
        gray = cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
        if gray.shape[0] < tpl.shape[0] or gray.shape[1] < tpl.shape[1]:
            return 0.0
        small = cv2.resize(
            gray,
            (gray.shape[1] // _TPL_DOWNSCALE, gray.shape[0] // _TPL_DOWNSCALE),
            interpolation=cv2.INTER_AREA,
        ).astype(np.float32)
        if small.shape[0] < tpl.shape[0] or small.shape[1] < tpl.shape[1]:
            return 0.0
        if float(small.std()) < _TPL_FLAT_STD:
            return 0.0  # 平坦画面（黑屏/纯色）NCC 退化，直接判"不匹配"
        response = cv2.matchTemplate(small, tpl, cv2.TM_CCOEFF_NORMED)
        score = float(response.max())
        return score if np.isfinite(score) else 0.0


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
