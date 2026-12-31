"""分层边界自检：把 `ui/tests/test_boundaries.py` 的 AST 扫描推广到 `capture/`、`perception/`，
并在 M2 追加 `roadbook/`、`skills/`、`decision/`、`humanize/` 四个纯逻辑层。

为什么要有这条：分层铁律靠人工 grep 守不住——一次 `from world_model.model import ...`
就能让采集层反向依赖世界模型，等到运行时才发现时，架构已经不可回退了。
本文件用 AST 静态扫描在提交期就把它拦下来（不 import 被测包，不执行任何被测代码）。

规则：
1. **依赖方向**：`capture/` / `perception/` 不得 import `world_model` / `decision` / `skills` /
   `runtime`，也不得互相依赖；允许的第三方依赖必须逐个登记（新增依赖不登记就红）。
2. **感知不写世界坐标**：`perception/`（以及更底层的 `capture/`）不得出现 `world_x` / `world_y`
   这类标识符或字面量，也不得构造 `WorldState` / `WorldSnapshot`——世界坐标是 `world_model` 的唯一职责。
3. **M2 纯逻辑层不碰 IO / 时钟 / 阻塞**：`roadbook/` `skills/` `decision/` `humanize/` 不得 import
   读时钟、串口、摄像头、窗口、线程相关模块，也不得调用 `sleep()` / 裸 `open()`；
   时间只能来自 `WorldSnapshot.captured_at`。
4. **decision 出站唯一出口**：`decision/` 任何文件都不得调用 `.send()`，只能经
   `hardware_shell.dispatch.emit_command()` 下发；`skills/` 也不得 import `emit_command`（技能不造指令）。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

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
    # 纯逻辑层：只允许纯计算与数据解析，禁止任何时钟/IO 模块。
    "roadbook": {
        "__future__",
        "dataclasses",
        "heapq",
        "json",
        "math",
        "pathlib",
        "typing",
    },
    "skills": {"__future__", "dataclasses", "math", "typing"},
    "decision": {"__future__", "dataclasses", "enum", "math", "typing"},
    "humanize": {"__future__", "dataclasses"},
}

ALLOWED_THIRD_PARTY: dict[str, set[str]] = {
    "capture": {"mss"},
    # onnxruntime：慢线推理后端（可选运行时，未安装时后端如实报 BACKEND_ERROR）
    "perception": {"numpy", "cv2", "onnxruntime"},
    # 纯逻辑层不依赖任何第三方库：零安装即可回放。
    "roadbook": set(),
    "skills": set(),
    "decision": set(),
    "humanize": set(),
}

ALLOWED_INTERNAL: dict[str, set[str]] = {
    "capture": {"capture", "core.contracts", "core.slots"},
    "perception": {"perception", "core.contracts", "core.failcodes", "core.slots"},
    # 路书借用记忆层的几何桶常量（同一套桶键，避免出现第二份数字）。
    "roadbook": {"roadbook", "core.contracts", "config.timing", "memory.geom_bucket"},
    # 技能允许规划守卫（唯一实现），但不允许 import 下发出口。
    "skills": {
        "skills",
        "core.contracts",
        "core.random_source",
        "config.timing",
        "hardware_shell.guard",
    },
    "decision": {
        "decision",
        "core.contracts",
        "hardware_shell.dispatch",
        "humanize.modifier",
        "roadbook",
    },
    "humanize": {"humanize", "core.contracts", "core.random_source"},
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
    "roadbook": {
        "world_model",
        "decision",
        "skills",
        "runtime",
        "capture",
        "perception",
        "hardware_shell",
        "humanize",
        "interrupts",
        "consolidator",
        "firmware",
        "tools",
        "ui",
        "tests",
    },
    "skills": {
        "world_model",
        "decision",
        "runtime",
        "roadbook",
        "memory",
        "capture",
        "perception",
        "humanize",
        "interrupts",
        "consolidator",
        "firmware",
        "tools",
        "ui",
        "tests",
    },
    "decision": {
        "world_model",
        "skills",
        "runtime",
        "memory",
        "capture",
        "perception",
        "interrupts",
        "consolidator",
        "firmware",
        "tools",
        "ui",
        "tests",
    },
    "humanize": {
        "world_model",
        "decision",
        "skills",
        "runtime",
        "roadbook",
        "memory",
        "capture",
        "perception",
        "hardware_shell",
        "interrupts",
        "consolidator",
        "firmware",
        "tools",
        "ui",
        "tests",
    },
}

# 精确到模块的额外禁令：根允许、但这几个模块一定不许（比根级白名单更细）。
FORBIDDEN_MODULE_PREFIXES: dict[str, tuple[str, ...]] = {
    # 技能只产出 SkillIntent；下发出口属于 decision，技能自己造指令会架空唯一出口。
    "skills": ("hardware_shell.dispatch",),
    "humanize": ("hardware_shell",),
    "roadbook": ("hardware_shell",),
}

# M2 纯逻辑层禁止的导入根：读时钟、干 IO、开串口/摄像头/窗口、起线程。
FORBIDDEN_IMPORT_ROOTS = frozenset(
    {
        "time",
        "os",
        "io",
        "socket",
        "subprocess",
        "serial",
        "cv2",
        "PySide6",
        "threading",
        "multiprocessing",
        "shutil",
        "requests",
    }
)

# M2 纯逻辑层禁止的调用名：阻塞睡眠与裸文件 IO（回放时要能完全离线复现）。
FORBIDDEN_CALL_NAMES = frozenset({"sleep", "open"})

ENGINE_PACKAGES = ("roadbook", "skills", "decision", "humanize")

# 世界坐标字样：感知/采集层一旦出现，说明坐标换算越界了。
WORLD_COORD_NAMES = {"world_x", "world_y"}
WORLD_COORD_STRINGS = {"world_x", "world_y"}
WORLD_STATE_CLASSES = {"WorldState", "WorldSnapshot"}

# 扫描下限：文件太少说明路径写错，用例会“假绿”。
MIN_FILES = {
    "capture": 10,
    "perception": 15,
    "roadbook": 6,
    "skills": 5,
    "decision": 5,
    "humanize": 2,
}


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


def _call_hits(tree: ast.Module, names: frozenset[str]) -> list[str]:
    """找指定名字的调用（`sleep()` / `open()` / `send()` 这类副作用入口）。"""
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name in names:
                hits.append(f"L{node.lineno}: 调用 {name}()")
    return hits


def _is_allowed(package: str, module: str) -> tuple[bool, str]:
    for prefix in FORBIDDEN_MODULE_PREFIXES.get(package, ()):
        if module == prefix or module.startswith(prefix + "."):
            return False, f"越界依赖 {module}"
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


# --------------------------------------------------------------------------------------
# 规则 3（M2）：纯逻辑层的依赖方向
# --------------------------------------------------------------------------------------


def test_purity_scanner_detects_known_violations() -> None:
    """自检新规则本身：违规代码必须被识别，否则“零违规”毫无意义。"""
    bad = ast.parse(
        "import time\n"
        "import serial\n"
        "from hardware_shell.dispatch import emit_command\n"
        "time.sleep(1)\n"
        "open('x')\n"
        "sender.send(cmd)\n"
    )
    assert {"time", "serial"} <= _imported_modules(bad)
    hits = _call_hits(bad, FORBIDDEN_CALL_NAMES)
    assert any("sleep" in hit for hit in hits)
    assert any("open" in hit for hit in hits)

    allowed, reason = _is_allowed("skills", "hardware_shell.dispatch")
    assert allowed is False and "越界" in reason
    allowed, _ = _is_allowed("skills", "hardware_shell.guard")
    assert allowed is True, "守卫规划是技能层唯一允许的硬件依赖"
    allowed, reason = _is_allowed("decision", "skills.engine")
    assert allowed is False and "越界" in reason


@pytest.mark.parametrize("package", ENGINE_PACKAGES)
def test_engine_layers_only_depend_on_their_registered_modules(package: str) -> None:
    violations: list[str] = []
    for path in _iter_modules(package):
        for module in _imported_modules(_parse(path)):
            ok, reason = _is_allowed(package, module)
            if not ok:
                violations.append(f"{package}/{path.name} -> {reason}")
    assert not violations, f"{package}/ 出现越界依赖:\n" + "\n".join(sorted(violations))


# --------------------------------------------------------------------------------------
# 规则 4（M2）：纯逻辑层不碰 IO / 时钟 / 阻塞
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("package", ENGINE_PACKAGES)
def test_engine_layers_have_no_io_clock_or_sleep(package: str) -> None:
    """时间只能来自 `WorldSnapshot.captured_at`：一旦有人 import `time` 或写 `sleep`，
    离线回放就不可能逐帧复现（这是回放分叉最常见的根因）。"""
    violations: list[str] = []
    for path in _iter_modules(package):
        tree = _parse(path)
        for module in _imported_modules(tree):
            if module.split(".")[0] in FORBIDDEN_IMPORT_ROOTS:
                violations.append(f"{package}/{path.name}: 导入了 {module}")
        for hit in _call_hits(tree, FORBIDDEN_CALL_NAMES):
            violations.append(f"{package}/{path.name}:{hit}")
    assert not violations, f"{package}/ 出现 IO / 时钟 / 阻塞调用:\n" + "\n".join(
        sorted(violations)
    )


# --------------------------------------------------------------------------------------
# 规则 5（M2）：decision 出站唯一出口
# --------------------------------------------------------------------------------------


def test_decision_never_calls_send_directly() -> None:
    """`decision` 是本仓唯一允许下发指令的引擎层，且必须经 `emit_command()`；
    任何直连 `.send()` 都会绕开守卫上限校验与降级逻辑。"""
    violations: list[str] = []
    for path in _iter_modules("decision"):
        for hit in _call_hits(_parse(path), frozenset({"send"})):
            violations.append(f"decision/{path.name}:{hit}")
    assert not violations, "decision 直连 sender.send()，唯一出口被绕过:\n" + "\n".join(
        violations
    )


def test_decision_routes_through_emit_command() -> None:
    """正向证据：出口函数确实被接线（否则上面的“禁止 send”可以靠什么都不发来满足）。"""
    source = (REPO_ROOT / "decision" / "manager.py").read_text(encoding="utf-8")
    assert "from hardware_shell.dispatch import" in source
    assert "emit_command(" in source
