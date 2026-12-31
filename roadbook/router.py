"""路书寻路：在只读目录面（`EdgeBook.summary`）上做 Dijkstra。

为什么寻路放在 `roadbook` 而不是 `decision`：
决策层是 60Hz 热路径，它只需要“下一跳是哪条边”；把图搜索的复杂度（堆、松弛、排序稳定性）
留在知识层，决策层就能保持一行 `next_edge()`。同时这条边界保证 `decision` 只用契约
（`EdgeSummary`/`EdgeBook`），不碰任何图结构内部实现。

确定性与可复现：
- 邻接表按 `edge_id` 排序，堆里用 (累计代价, 入堆序号) 双键，代价相同时按入堆顺序出堆
  —— 同样的 `(EdgeBook, 起终点, 拉黑集合)` 必得同一条路径，回放才能逐帧对齐；
- 代价只由边自身字段派生（`timeout_sec` + 动态敏感度惩罚），不读时间、不读随机。

代价模型（工程初值，M3 用实测成功率校准）：
    cost(edge) = timeout_sec * (1 + SENSITIVITY_WEIGHT * dynamic_sensitivity)
即“耗时差不多的两条路，优先选敏感度低的”，避免为了抄近路去踩概率性跳跃。
"""

from __future__ import annotations

import heapq

from core.contracts import EdgeBook, EdgeSummary

# 动态敏感度的代价权重：0 = 只按耗时选路；1 = 敏感度与耗时等权。
SENSITIVITY_WEIGHT = 1.0


def edge_cost(edge: EdgeSummary, *, sensitivity_weight: float = SENSITIVITY_WEIGHT) -> float:
    """单条边的通行代价（秒的等价量）。非负，可比较。"""
    timeout = max(0.0, float(edge.timeout_sec))
    return timeout * (1.0 + float(sensitivity_weight) * max(0.0, float(edge.dynamic_sensitivity)))


def _blocked(edge: EdgeSummary, blocked_edges: frozenset[str], blocked_platforms: frozenset[int]) -> bool:
    """边是否被拉黑（按边 id 或端点平台）。"""
    return (
        edge.edge_id in blocked_edges
        or edge.src_platform in blocked_platforms
        or edge.dst_platform in blocked_platforms
    )


def _adjacency(book: EdgeBook) -> dict[int, list[EdgeSummary]]:
    """按源平台分组的邻接表；组内按 edge_id 排序保证遍历顺序确定。"""
    table: dict[int, list[EdgeSummary]] = {}
    for edge in sorted(book.summary, key=lambda item: item.edge_id):
        table.setdefault(edge.src_platform, []).append(edge)
    return table


def find_path(
    book: EdgeBook,
    start_platform: int,
    goal_platform: int,
    *,
    blocked_edges: frozenset[str] = frozenset(),
    blocked_platforms: frozenset[int] = frozenset(),
    sensitivity_weight: float = SENSITIVITY_WEIGHT,
) -> tuple[EdgeSummary, ...] | None:
    """返回从 `start_platform` 到 `goal_platform` 的边序列。

    - 起点等于终点 ⇒ 返回空元组（“已经在目标上”，不是失败）；
    - 不可达 ⇒ 返回 ``None``（调用方必须显式处理，禁止用空元组冒充不可达）；
    - 已知边/平台的拉黑集合会被严格尊重，不会被“抄近路”绕过。
    """
    if start_platform == goal_platform:
        return ()
    if start_platform in blocked_platforms or goal_platform in blocked_platforms:
        return None

    table = _adjacency(book)
    # best: 平台 -> (累计代价, 边序列)
    best: dict[int, tuple[float, tuple[EdgeSummary, ...]]] = {
        start_platform: (0.0, ())
    }
    counter = 0
    heap: list[tuple[float, int, int, tuple[EdgeSummary, ...]]] = [
        (0.0, counter, start_platform, ())
    ]
    while heap:
        cost, _, platform_id, path = heapq.heappop(heap)
        known = best.get(platform_id)
        if known is None or cost > known[0]:
            continue
        if platform_id == goal_platform:
            return path
        for edge in table.get(platform_id, ()):
            if _blocked(edge, blocked_edges, blocked_platforms):
                continue
            next_cost = cost + edge_cost(edge, sensitivity_weight=sensitivity_weight)
            next_path = path + (edge,)
            seen = best.get(edge.dst_platform)
            if seen is not None and next_cost >= seen[0]:
                continue
            best[edge.dst_platform] = (next_cost, next_path)
            counter += 1
            heapq.heappush(heap, (next_cost, counter, edge.dst_platform, next_path))
    return None


def next_edge(
    book: EdgeBook,
    start_platform: int,
    goal_platform: int,
    *,
    blocked_edges: frozenset[str] = frozenset(),
    blocked_platforms: frozenset[int] = frozenset(),
    sensitivity_weight: float = SENSITIVITY_WEIGHT,
) -> EdgeSummary | None:
    """只取下一跳；已到达或不可达都返回 ``None``（用 `find_path` 区分这两种情况）。"""
    path = find_path(
        book,
        start_platform,
        goal_platform,
        blocked_edges=blocked_edges,
        blocked_platforms=blocked_platforms,
        sensitivity_weight=sensitivity_weight,
    )
    if not path:
        return None
    return path[0]


__all__ = ["SENSITIVITY_WEIGHT", "edge_cost", "find_path", "next_edge"]
