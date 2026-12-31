"""M1.5 分层边界自检：把 `ui/tests/test_boundaries.py` 的 AST 扫描推广到 `capture/` 与 `perception/`。

为什么要有这条：分层铁律靠人工 grep 守不住——一次 `from world_model.model import ...`
就能让采集层反向依赖世界模型，等到运行时才发现时，架构已经不可回退了。
本文件用 AST 静态扫描在提交期就把它拦下来（不 import 被测包，不执行任何被测代码）。

两条规则：
1. **依赖方向**：`capture/` / `perception/` 不得 import `world_model` / `decision` / `skills` /
   `runtime`，也不得互相依赖；允许的第三方依赖必须逐个登记（新增依赖不登记就红）。
2. **感知不写世界坐标**：`perception/`（以及更底层的 `capture/`）不得出现 `world_x` / `world_y`
   这类标识符或字面量，也不得构造 `WorldState` / `WorldSnapshot`——世界坐标是 `world_model` 的唯一职责。
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# 每个包允许的 stdlib / 第三方 / 内部依赖：显式登记，新增依赖必须改这里（这是故意的摩擦）。
ALLOWED_STDLIB: dict[str, set[str]] = {
    "capture": {
        "__future__",
        "collections",
        "ctypes",
        "dataclasses",
        "enum",
        "sys",
        "threading",
        "time",
        "typing",
    },
    "perception": {
        "__future__",
        "collections",
        "ctypes",
        "dataclasses",
        "enum",
        "hashlib",
        "json",
        "math",
        "pathlib",
        "sys",
        "threading",
        "time",
        "types",
        "typing",
    },
}

ALLOWED_THIRD_PARTY: dict[str, set[str]] = {
    "capture": {"mss"},
    "perception": {"numpy", "cv2"},
}

ALLOWED_INTERNAL: dict[str, set[str]] = {
    "capture": {"capture", "core.contracts", "core.slots"},
    "perception": {"perception", "core.contracts", "core.failcodes", "core.slots"},
}

# 明确禁止：上层引擎与其它层的实现细节（跨层只能走 core.contracts）。
FORBIDDEN_ROOTS: dict[str, set[str]] = {
    "capture": {
        "world_model",
        "decision",
        "skills",
        "runtime",
        "roadbook",
        "memory",
        "hardware_shell",
        "interrupts",
        "consolidator",
        "humanize",
        "firmware",
        "tools",
        "ui",
        "tests",
        "perception",  # 采集层不得反向依赖感知层
    },
    "perception": {
        "world_model",
        "decision",
        "skills",
        "runtime",
        "roadbook",
        "memory",
        "hardware_shell",
        "interrupts",
        "consolidator",
        "humanize",
        "firmware",
        "tools",
        "ui",
        "tests",
        "capture",  # 感知层只吃帧数据，不碰采集实现
    },
}

# 世界坐标字样：感知/采集层一旦出现，说明坐标换算越界了。
WORLD_COORD_NAMES = {"world_x", "world_y"}
WORLD_COORD_STRINGS = {"world_x", "world_y"}
WORLD_STATE_CLASSES = {"WorldState", "WorldSnapshot"}

# 扫描下限：文件太少说明路径写错，用例会“假绿”。
MIN_FILES = {"capture": 10, "perception": 15}


def _iter_modules(package: str) -> list[Path]:
    root = REPO_ROOT / package
    return sorted(p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _imported_modules(tree: ast.Module) -> set[str]:
    """只收绝对 import；相对 import 视为包内依赖（由 AST 无法跨包越界）。"""
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module)
    return modules


def _is_allowed(package: str, module: str) -> tuple[bool, str]:
    root = module.split(".")[0]
    if module in ALLOWED_INTERNAL[package] or root in {
        item.split(".")[0] for item in ALLOWED_INTERNAL[package]
    }:
        return True, ""
    if root in FORBIDDEN_ROOTS[package]:
        return False, f"越界依赖 {module}"
    if root in ALLOWED_THIRD_PARTY[package] or root in ALLOWED_STDLIB[package]:
        return True, ""
    return False, f"未登记依赖 {module}（新增依赖需在 ALLOWED_* 登记）"


def _world_coord_hits(tree: ast.Module) -> list[str]:
    """找世界坐标的写入/引用痕迹：标识符、属性名、字面量键、契约类构造。"""
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in WORLD_COORD_NAMES:
            hits.append(f"L{node.lineno}: 标识符 {node.id}")
        elif isinstance(node, ast.Attribute) and node.attr in WORLD_COORD_NAMES:
            hits.append(f"L{node.lineno}: 属性 {node.attr}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in WORLD_COORD_STRINGS:
                hits.append(f"L{node.lineno}: 字面量 {node.value!r}")
        elif isinstance(node, ast.Call):
            func = node.func
            name = getattr(func, "id", None) or getattr(func, "attr", None)
            if name in WORLD_STATE_CLASSES:
                hits.append(f"L{node.lineno}: 构造 {name}")
    return hits


# --------------------------------------------------------------------------------------
# 扫描范围自检（防止路径写错导致“零违规 = 全绿”）
# --------------------------------------------------------------------------------------


def test_scan_scope_is_not_empty() -> None:
    for package, minimum in MIN_FILES.items():
        files = _iter_modules(package)
        assert len(files) >= minimum, f"{package}/ 只扫到 {len(files)} 个文件（下限 {minimum}）"


def test_scanner_detects_known_violations() -> None:
    """自检扫描器本身：构造一段违规代码，必须被识别（否则规则是摆设）。"""
    bad = ast.parse(
        "import world_model.model\n"
        "from decision import planner\n"
        "x = snap.world_x\n"
        "d = {'world_y': 1}\n"
        "s = WorldSnapshot()\n"
    )
    assert len(_world_coord_hits(bad)) == 3
    allowed, reason = _is_allowed("capture", "world_model.model")
    assert allowed is False and "越界" in reason
    allowed, reason = _is_allowed("perception", "requests")
    assert allowed is False and "未登记" in reason


# --------------------------------------------------------------------------------------
# 规则 1：依赖方向
# --------------------------------------------------------------------------------------


def test_capture_does_not_import_engine_layers() -> None:
    violations: list[str] = []
    for path in _iter_modules("capture"):
        for module in _imported_modules(_parse(path)):
            ok, reason = _is_allowed("capture", module)
            if not ok:
                violations.append(f"capture/{path.relative_to(REPO_ROOT / 'capture')} -> {reason}")
    assert not violations, "capture/ 出现越界依赖:\n" + "\n".join(sorted(violations))


def test_perception_does_not_import_engine_layers() -> None:
    violations: list[str] = []
    for path in _iter_modules("perception"):
        for module in _imported_modules(_parse(path)):
            ok, reason = _is_allowed("perception", module)
            if not ok:
                violations.append(
                    f"perception/{path.relative_to(REPO_ROOT / 'perception')} -> {reason}"
                )
    assert not violations, "perception/ 出现越界依赖:\n" + "\n".join(sorted(violations))


def test_capture_and_perception_are_mutually_independent() -> None:
    """两个底座层必须互不依赖：采集只产帧，感知只读帧。"""
    for package, other in (("capture", "perception"), ("perception", "capture")):
        for path in _iter_modules(package):
            for module in _imported_modules(_parse(path)):
                assert module.split(".")[0] != other, f"{package}/{path.name} 反向依赖了 {other}/"


# --------------------------------------------------------------------------------------
# 规则 2：感知/采集层不写世界坐标
# --------------------------------------------------------------------------------------


def test_capture_never_touches_world_coordinates() -> None:
    violations: list[str] = []
    for path in _iter_modules("capture"):
        for hit in _world_coord_hits(_parse(path)):
            violations.append(f"capture/{path.name}:{hit}")
    assert not violations, "capture/ 不得涉及世界坐标:\n" + "\n".join(violations)


def test_perception_never_writes_world_coordinates() -> None:
    violations: list[str] = []
    for path in _iter_modules("perception"):
        for hit in _world_coord_hits(_parse(path)):
            violations.append(f"perception/{path.name}:{hit}")
    assert not violations, "perception/ 不得写世界坐标（该职责属于 world_model）:\n" + "\n".join(
        violations
    )
