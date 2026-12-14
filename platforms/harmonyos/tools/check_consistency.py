"""Read-only checks for release metadata, public docs and test inventory."""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
PLAN_WORDS = ("下一步", "未完成", "待验证", "待办", "路线图", "里程碑", "TODO")
VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:[._-]?dev[._-]?(\d+))?$", re.I)


def normalize_version(value: str) -> str:
    """Normalize the project's PEP 440 final/dev version spellings."""
    match = VERSION.fullmatch(value.strip())
    if not match:
        raise ValueError(f"不支持的 PEP 440 项目版本格式：{value!r}")
    major, minor, micro, dev = match.groups()
    base = ".".join(str(int(part)) for part in (major, minor, micro))
    return f"{base}.dev{int(dev)}" if dev is not None else base


def _extract(text: str, pattern: str, label: str, errors: list[str]) -> str | None:
    match = re.search(pattern, text, re.M)
    if match is None:
        errors.append(f"{label}：未找到版本字段")
        return None
    try:
        return normalize_version(match.group(1))
    except ValueError as exc:
        errors.append(f"{label}：{exc}")
        return None


def check(root: Path = ROOT) -> tuple[list[str], dict]:
    errors: list[str] = []
    try:
        readme = (root / "README.md").read_text(encoding="utf-8")
        changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
        package = (root / "src/perfcollectharmony/__init__.py").read_text(encoding="utf-8")
        project = (root / "pyproject.toml").read_text(encoding="utf-8")
    except OSError as exc:
        return [f"读取项目文件失败：{exc}"], {}

    versions = {
        "CHANGELOG": _extract(changelog, r"^##\s+(\d+\.\d+\.\d+-dev\.\d+)\b", "CHANGELOG", errors),
        "__version__": _extract(package, r'^__version__\s*=\s*["\']([^"\']+)["\']', "__version__", errors),
        "pyproject": _extract(project, r'^version\s*=\s*["\']([^"\']+)["\']', "pyproject", errors),
    }
    present = {name: value for name, value in versions.items() if value is not None}
    if len(set(present.values())) > 1:
        errors.append("版本不一致：" + ", ".join(f"{name}={value}" for name, value in present.items()))

    try:
        # Keep discovery independent of the caller's loader and package layout.
        tests_dir = str(root / "tests")
        count = unittest.TestLoader().discover(
            start_dir=tests_dir, pattern="test_*.py",
            top_level_dir=tests_dir).countTestCases()
    except (ImportError, OSError) as exc:
        errors.append(f"单元测试收集失败：{exc}")
        count = None
    claims = re.findall(r"(?:单元测试|Python\s*测试)\s*(?:共|有|：|:|为)?\s*(\d+)\s*(?:条|项|个)?", readme)
    claims += re.findall(r"(\d+)\s*(?:条|项|个)\s*(?:单元测试|Python\s*测试)", readme)
    for claim in claims:
        if count is not None and int(claim) != count:
            errors.append(f"README 测试条数不一致：声称 {claim}，实际 {count}")

    for name, content in (("README.md", readme), ("CHANGELOG.md", changelog)):
        for line_no, line in enumerate(content.splitlines(), 1):
            for word in PLAN_WORDS:
                if word in line:
                    errors.append(f"{name}:{line_no}：根目录文档含规划性措辞 {word!r}")

    section = re.search(r"^## 目录结构\s*$(.*?)(?=^## |\Z)", readme, re.M | re.S)
    if section is None:
        errors.append("README：未找到「目录结构」小节")
        mentioned: set[str] = set()
    else:
        mentioned = set(re.findall(
            r"(?:src/perfcollectharmony|tools(?:/[A-Za-z_]\w*)?)/[A-Za-z_]\w*\.py", section.group(1)))
        for path in sorted(mentioned):
            if not (root / path).is_file():
                errors.append(f"README 目录结构列出不存在的文件：{path}")
    actual = {path.relative_to(root).as_posix() for path in (root / "src/perfcollectharmony").glob("*.py")}
    actual.update(path.relative_to(root).as_posix() for path in (root / "tools").glob("*.py"))
    actual.update(path.relative_to(root).as_posix() for path in (root / "tools").glob("*/*.py"))
    hints = sorted(actual - mentioned)
    return errors, {"versions": versions, "test_count": count, "unlisted": hints}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查项目版本、测试数与公开文档的一致性")
    parser.parse_args(argv)
    errors, summary = check()
    for hint in summary.get("unlisted", []):
        print(f"[提示] README 目录结构未列出：{hint}")
    if errors:
        print("[失败] 一致性检查：")
        for error in errors:
            print(f"  - {error}")
        return 1
    print(f"[通过] 一致性检查：版本 {summary['versions']['pyproject']}，"
          f"单元测试 {summary['test_count']} 条，目录结构引用有效")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
