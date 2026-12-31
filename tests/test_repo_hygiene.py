"""M1.5 仓库卫生：`.gitignore` 必须兜住大数据与模型权重。

用 `git check-ignore` 校验是权威做法（见 `docs/TEST_AND_EVAL_PLAN.md` §1.7 记录的证据），
但那条依赖 git 可执行文件与仓库状态；这里再补一条纯文本断言，保证规则本身不被顺手删掉。
"""

from __future__ import annotations

from pathlib import Path

GITIGNORE = Path(__file__).resolve().parents[1] / ".gitignore"

REQUIRED_PATTERNS = ("data/", "models/", "*.pt", "*.onnx")


def test_gitignore_exists_and_covers_heavy_artifacts() -> None:
    assert GITIGNORE.is_file(), "仓库根缺 .gitignore：一次误提交就能把权重库灌进历史"
    lines = {
        line.strip()
        for line in GITIGNORE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    missing = [pattern for pattern in REQUIRED_PATTERNS if pattern not in lines]
    assert not missing, f".gitignore 缺少必需规则: {missing}（现有 {sorted(lines)}）"


def test_gitignore_does_not_negate_heavy_artifacts() -> None:
    """否定规则（`!`）不得把权重/数据重新放出来，否则上面那条就是假绿。"""
    lines = GITIGNORE.read_text(encoding="utf-8").splitlines()
    negations = [line.strip() for line in lines if line.strip().startswith("!")]
    offenders = [
        line
        for line in negations
        if any(token in line for token in ("data/", "models/", ".pt", ".onnx"))
    ]
    assert not offenders, f"否定规则重新放出了大文件: {offenders}"
