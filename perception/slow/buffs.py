"""Buff 图标的三态防抖状态机（纯逻辑；图标匹配本身等 M3 素材到位再接入）。

为什么必须有状态机：游戏内 buff 临近到期时图标会以 0.4~0.6s 周期闪烁，
单帧判定会把"闪一下"当成"已消失"，进而触发无谓的补 buff。

语义边界（设计 §4.3）：
- ``MAYBE_ABSENT`` **不算消失**：对外仍报 ``PRESENT`` + ``absent_for_ms``，让 decision 自行取舍；
- 只有 ``absent_frames`` 与 ``absent_ms`` **同时**满足才进入 ``ABSENT``（时基优先于帧数）；
- 恢复需要连续 ``present_frames`` 帧 PRESENT，防止单帧误亮；
- ``observed=None`` 表示"这一帧看不清"，状态原样保留、``conf=None``（不猜）。
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from perception.calib.loader import REPO_ROOT, BuffsCfg, Thresholds

STATE_PRESENT = "PRESENT"
STATE_MAYBE_PRESENT = "MAYBE_PRESENT"
STATE_MAYBE_ABSENT = "MAYBE_ABSENT"
STATE_ABSENT = "ABSENT"


class BuffDebounce:
    """单个槽位的去抖器；``update`` 幂等于同一 ``(observed, now)`` 序列。"""

    __slots__ = ("_index", "_th", "_state", "_present_run", "_absent_run", "_absent_since", "_icon_id", "_conf")

    def __init__(self, index: int, thresholds: Thresholds) -> None:
        self._index = int(index)
        self._th = thresholds
        self._state = STATE_ABSENT
        self._present_run = 0
        self._absent_run = 0
        self._absent_since: float | None = None
        self._icon_id: str | None = None
        self._conf: float | None = None

    @property
    def state(self) -> str:
        return self._state

    def reset(self) -> None:
        self._state = STATE_ABSENT
        self._present_run = 0
        self._absent_run = 0
        self._absent_since = None
        self._icon_id = None
        self._conf = None

    def update(
        self,
        observed: bool | None,
        now: float,
        *,
        icon_id: str | None = None,
        conf: float | None = None,
    ):
        """喂一帧观测，返回去抖后的 ``BuffSlot``。"""
        from perception.snapshot import BuffSlot

        if observed is None:
            # 看不清：状态不动，也不刷新图标（避免"消失的 buff 被旧图标续命"）
            return BuffSlot(self._index, self._icon_id, None, self._state, self._absent_for_ms(now))

        if observed:
            self._present_run += 1
            self._absent_run = 0
            self._absent_since = None
            if self._state == STATE_MAYBE_ABSENT:
                # 回抖：还没到 ABSENT 的时基门槛，一帧非空立刻恢复（防"闪一下"误报消失）
                self._state = STATE_PRESENT
            elif self._present_run >= self._th.buff_present_frames:
                self._state = STATE_PRESENT
            elif self._state in (STATE_ABSENT, STATE_MAYBE_PRESENT):
                self._state = STATE_MAYBE_PRESENT
            if icon_id is not None:
                self._icon_id = icon_id
            self._conf = conf
            return BuffSlot(self._index, self._icon_id, self._conf, self._state, 0.0)

        # 本帧为空
        self._present_run = 0
        self._absent_run += 1
        if self._absent_since is None:
            self._absent_since = now
        absent_for_ms = self._absent_for_ms(now)
        if self._state == STATE_PRESENT:
            self._state = STATE_MAYBE_ABSENT
        if self._absent_run >= self._th.buff_absent_frames and absent_for_ms >= self._th.buff_absent_ms:
            self._state = STATE_ABSENT
            self._icon_id = None
            self._conf = None
        return BuffSlot(self._index, self._icon_id, self._conf, self._state, absent_for_ms)

    def _absent_for_ms(self, now: float) -> float:
        if self._absent_since is None:
            return 0.0
        return max(0.0, (now - self._absent_since) * 1000.0)


class BuffTracker:
    """整条 buff 栏的去抖器集合；槽位索引即标定顺序。"""

    __slots__ = ("_slots",)

    def __init__(self, thresholds: Thresholds, count: int) -> None:
        if count <= 0:
            raise ValueError("buff 槽位数量必须为正")
        self._slots = tuple(BuffDebounce(index, thresholds) for index in range(int(count)))

    def reset(self) -> None:
        for slot in self._slots:
            slot.reset()

    def update(self, observed: Mapping[int, bool | None], now: float) -> tuple:
        """按槽位索引喂观测（缺省槽位视为"看不清"）；返回全部槽位的去抖结果。"""
        results = []
        for index, slot in enumerate(self._slots):
            results.append(slot.update(observed.get(index), now))
        return tuple(results)


class BuffIconCatalog:
    """Buff 图标素材登记表：**只回答"素材在不在"，不做任何匹配**。

    M2 的定位是"留配置口"：先把"有哪些图标、空槽长什么样"的登记与校验打通，
    匹配算法等真实素材到位再接（设计 §4.3 / §14.4 第 3 条）。
    没有素材时必须如实上报"不可用"，**绝不为没有的图标编造模板或空结果**。
    """

    __slots__ = ("_root", "_templates", "_empty_template")

    def __init__(self, cfg: BuffsCfg, root: str | Path | None = None) -> None:
        self._root = Path(root) if root is not None else REPO_ROOT
        self._templates = dict(cfg.templates)
        self._empty_template = cfg.empty_template

    def _path(self, rel_path: str) -> Path:
        candidate = Path(rel_path)
        return candidate if candidate.is_absolute() else self._root / candidate

    @property
    def icon_ids(self) -> tuple[str, ...]:
        """已登记图标 id（排序，保证回放确定性）。"""
        return tuple(sorted(self._templates))

    @property
    def missing(self) -> tuple[str, ...]:
        """模板文件缺失的图标 id（排序）；空元组表示素材齐全。"""
        return tuple(sorted(icon for icon, rel in self._templates.items() if not self._path(rel).is_file()))

    @property
    def empty_template_ready(self) -> bool:
        """空槽参考图是否已提供（未提供 ⇒ 无法判定"这一格是空的"）。"""
        return bool(self._empty_template) and self._path(self._empty_template).is_file()

    @property
    def ready(self) -> bool:
        """整套素材是否可用于匹配（空模板齐全 + 至少一个图标 + 无缺失）。"""
        return self.empty_template_ready and bool(self._templates) and not self.missing
