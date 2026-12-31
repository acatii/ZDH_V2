"""极简行为树：`Sequence` / `Selector` / `Condition` / `Action`（同步、无副作用副作用框架）。

为什么自己写而不是引第三方：行为树的价值在于**语义确定**——同一个 tick 必须得到同一个
状态迁移。第三方库通常带黑板、装饰器、异步节点等一整套设施，我们需要的是其中 1%：
“按优先级从上往下问，谁先答 SUCCESS 就听谁的”。

三条约定：
1. `tick()` 是纯同步调用，**不允许**在里面 sleep / 读写文件 / 起线程；
2. `RUNNING` 表示“本帧还没结论”，调用方必须原样保留上下文（本仓库的决策链是每帧重算，
   因此 RUNNING 只用于“本帧已经做了动作、暂时别再决策”这一种情形）；
3. 节点不自己捕获异常——决策链上抛错必须炸掉，静默兜底会让故障变成灵异事件。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Generic, Protocol, TypeVar

Ctx = TypeVar("Ctx")


class Status(str, Enum):
    """节点返回值（字符串枚举，便于日志直接落盘）。"""

    SUCCESS = "success"
    FAILURE = "failure"
    RUNNING = "running"


class Node(Protocol[Ctx]):
    """节点协议：只要求一个 `tick(ctx)`。"""

    def tick(self, ctx: Ctx) -> Status: ...


@dataclass(frozen=True, slots=True)
class Condition(Generic[Ctx]):
    """条件叶：谓词为真 SUCCESS，否则 FAILURE（永不 RUNNING）。"""

    name: str
    predicate: Callable[[Ctx], bool]

    def tick(self, ctx: Ctx) -> Status:
        return Status.SUCCESS if self.predicate(ctx) else Status.FAILURE


@dataclass(frozen=True, slots=True)
class Action(Generic[Ctx]):
    """动作叶：返回什么就是什么（允许返回 RUNNING 表示“本帧已忙碌”）。"""

    name: str
    fn: Callable[[Ctx], Status]

    def tick(self, ctx: Ctx) -> Status:
        return self.fn(ctx)


@dataclass(frozen=True, slots=True)
class Sequence(Generic[Ctx]):
    """顺序节点：全 SUCCESS 才 SUCCESS；遇到 FAILURE 立即失败；遇到 RUNNING 立即返回。"""

    name: str
    children: tuple[Node[Ctx], ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        object.__setattr__(self, "children", tuple(self.children))
        if not self.children:
            raise ValueError(f"Sequence {self.name} 至少需要一个子节点")

    def tick(self, ctx: Ctx) -> Status:
        for child in self.children:
            status = child.tick(ctx)
            if status is not Status.SUCCESS:
                return status
        return Status.SUCCESS


@dataclass(frozen=True, slots=True)
class Selector(Generic[Ctx]):
    """选择节点：按优先级从上往下，谁先 SUCCESS 就用谁；全失败才 FAILURE。"""

    name: str
    children: tuple[Node[Ctx], ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        object.__setattr__(self, "children", tuple(self.children))
        if not self.children:
            raise ValueError(f"Selector {self.name} 至少需要一个子节点")

    def tick(self, ctx: Ctx) -> Status:
        for child in self.children:
            status = child.tick(ctx)
            if status is not Status.FAILURE:
                return status
        return Status.FAILURE


def always(status: Status) -> Action[Ctx]:
    """常量子节点（测试与占位用：明确写死结果，避免隐式默认）。"""
    return Action(name=f"always_{status.value}", fn=lambda _ctx: status)


__all__ = ["Ctx", "Status", "Node", "Condition", "Action", "Sequence", "Selector", "always"]
