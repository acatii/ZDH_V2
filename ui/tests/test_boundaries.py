"""边界自检：``ui/`` 只允许依赖契约与常量，不得碰引擎实现、不得依赖 Qt。

这条用例是 spec §16.1 第 2/10/11 条的可执行版本：
静态扫描 ``ui/`` 下所有模块的 import，发现越界立即失败。
"""

from __future__ import annotations

import ast
from pathlib import Path

UI_ROOT = Path(__file__).resolve().parents[1]

# 允许的顶层包：标准库不在此表（无点号的模块名一律视为标准库/第三方，见下方规则）。
ALLOWED_INTERNAL = {"ui", "core.contracts", "config"}

# 明确禁止：引擎实现、采集/感知、Qt 绑定（UI 视图层后续也只能惰性 import PySide6）。
FORBIDDEN_PREFIXES = (
    "PySide6",
    "PyQt5",
    "PyQt6",
    "shiboken",
    "capture",
    "perception",
    "world_model",
    "runtime",
    "decision",
    "skills",
    "roadbook",
    "memory",
    "hardware_shell",
    "interrupts",
    "consolidator",
    "humanize",
    "firmware",
    "tools",
    "tests",
)

# 允许的第三方/标准库模块（显式白名单；新增依赖必须在这里登记，避免悄悄引入 Qt）。
ALLOWED_THIRD_PARTY = {"pytest"}


def _iter_modules() -> list[Path]:
    return sorted(
        path
        for path in UI_ROOT.rglob("*.py")
        if "__pycache__" not in path.parts
    )


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module)
    return modules


def test_ui_has_modules_to_scan() -> None:
    assert len(_iter_modules()) >= 8, "扫描范围为空的用例是假绿，必须有下限"


def test_ui_never_imports_engine_or_qt() -> None:
    violations: list[str] = []
    for path in _iter_modules():
        for module in _imported_modules(path):
            root = module.split(".")[0]
            if module in ALLOWED_INTERNAL or root in {m.split(".")[0] for m in ALLOWED_INTERNAL}:
                continue
            if module in ALLOWED_THIRD_PARTY or root in ALLOWED_THIRD_PARTY:
                continue
            if root in FORBIDDEN_PREFIXES:
                violations.append(f"{path.relative_to(UI_ROOT)} -> {module}")
                continue
            # 其余必须是无点号的顶层标准库模块（json/struct/mmap/...）
            if "." in module:
                violations.append(f"{path.relative_to(UI_ROOT)} -> 未登记的内部依赖 {module}")
    assert not violations, "ui 层出现越界依赖:\n" + "\n".join(violations)


def test_core_imports_are_limited_to_contracts() -> None:
    offenders: list[str] = []
    for path in _iter_modules():
        for module in _imported_modules(path):
            if module == "core" or module.startswith("core."):
                if module != "core.contracts":
                    offenders.append(f"{path.relative_to(UI_ROOT)} -> {module}")
    assert not offenders, "只允许 import core.contracts:\n" + "\n".join(offenders)
