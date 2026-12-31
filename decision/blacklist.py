"""临时拉黑簿：某条边/某个平台刚刚失败过，在规定时间内不再选它。

为什么必须有 TTL 而不是永久拉黑：
- 失败往往是**临时状态**造成的（站位差 2px、刚好有怪挡路、感知抖了一帧），永久拉黑会让
  路书越跑越空，最后无路可走；
- 但也必须“拉黑得足够久”才有意义：如果下一帧又去试同一条边，就会出现 60Hz 撞墙循环，
  这比不动更危险（硬件会被反复点按刷屏）。

所以：拉黑 = 带过期时间的软封锁。过期自动失效，不需要任何清理线程（时间由调用方传入）。

另有一条刻意设计：**拉黑按 key 原子记录、不合并同类项**。同一 key 再次失败会刷新过期时间
（说明上次的处理没生效），这是唯一允许的“覆盖”语义。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

# 默认拉黑时长（秒）：约等于一次“走位重试 + 感知刷新”的周期。
BLACKLIST_DEFAULT_TTL_SEC = 8.0

# 平台级拉黑 key 前缀（边级直接用 edge_id，不加前缀，避免两种 id 撞车）。
PLATFORM_KEY_PREFIX = "platform:"


def platform_key(platform_id: int) -> str:
    """平台级拉黑 key。"""
    return f"{PLATFORM_KEY_PREFIX}{int(platform_id)}"


@dataclass(frozen=True, slots=True)
class BlacklistEntry:
    """一条拉黑记录（可审计：谁、什么时候、为什么、到什么时候）。"""

    key: str
    reason: str
    marked_at: float
    expires_at: float

    def is_active(self, now: float) -> bool:
        """是否仍在封锁期（含端点，保证同帧判定的确定性）。"""
        return float(now) < self.expires_at


class BlacklistBook:
    """内存拉黑簿：`mark` 写入、`is_blocked` 查询、`active` 审计、过期影子条目自然淘汰。"""

    def __init__(self, *, default_ttl_sec: float = BLACKLIST_DEFAULT_TTL_SEC) -> None:
        if not math.isfinite(default_ttl_sec) or default_ttl_sec <= 0:
            raise ValueError(f"default_ttl_sec 必须为正有限数: {default_ttl_sec!r}")
        self._default_ttl = float(default_ttl_sec)
        self._entries: dict[str, BlacklistEntry] = {}

    # ---- 写 ----

    def mark(
        self,
        key: str,
        *,
        now: float,
        reason: str = "",
        ttl_sec: float | None = None,
    ) -> BlacklistEntry:
        """拉黑一个 key（同 key 重复失败会刷新过期时间）。"""
        name = str(key).strip()
        if not name:
            raise ValueError("拉黑 key 不得为空")
        if not math.isfinite(float(now)):
            raise ValueError(f"非法时间: {now!r}")
        ttl = self._default_ttl if ttl_sec is None else float(ttl_sec)
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError(f"ttl_sec 必须为正有限数: {ttl_sec!r}")
        entry = BlacklistEntry(
            key=name,
            reason=str(reason),
            marked_at=float(now),
            expires_at=float(now) + ttl,
        )
        self._entries[name] = entry
        return entry

    def clear(self, key: str | None = None) -> None:
        """清除一条或全部拉黑（成功执行即解封；换图时清空）。"""
        if key is None:
            self._entries.clear()
            return
        self._entries.pop(str(key), None)

    # ---- 读 ----

    def is_blocked(self, key: str, *, now: float) -> bool:
        """该 key 是否仍在封锁期。"""
        entry = self._entries.get(str(key))
        if entry is None:
            return False
        if entry.is_active(float(now)):
            return True
        del self._entries[str(key)]
        return False

    def blocked_keys(self, *, now: float) -> frozenset[str]:
        """当前所有生效的封锁 key（供寻路一次性取用）。"""
        return frozenset(
            key for key, entry in self._entries.items() if entry.is_active(float(now))
        )

    def blocked_platforms(self, *, now: float) -> frozenset[int]:
        """当前生效的平台级封锁（从 `platform:<id>` 解析）。"""
        result: set[int] = set()
        for key in self.blocked_keys(now=now):
            if key.startswith(PLATFORM_KEY_PREFIX):
                tail = key[len(PLATFORM_KEY_PREFIX) :]
                if tail.isdigit():
                    result.add(int(tail))
        return frozenset(result)

    def active(self, *, now: float) -> tuple[BlacklistEntry, ...]:
        """按 key 排序的生效条目（审计/日志用，顺序固定便于断言）。"""
        return tuple(
            entry for key, entry in sorted(self._entries.items()) if entry.is_active(float(now))
        )


__all__ = [
    "BLACKLIST_DEFAULT_TTL_SEC",
    "PLATFORM_KEY_PREFIX",
    "platform_key",
    "BlacklistEntry",
    "BlacklistBook",
]
