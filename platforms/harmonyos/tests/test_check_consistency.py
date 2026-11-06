from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.check_consistency import check, normalize_version  # noqa: E402


class ConsistencyTests(unittest.TestCase):
    def test_dev_version_normalization(self):
        self.assertEqual("0.1.0.dev2", normalize_version("0.1.0-dev.2"))
        self.assertEqual("0.1.0.dev2", normalize_version("0.1.0.dev2"))
        with self.assertRaisesRegex(ValueError, "PEP 440"):
            normalize_version("version two")

    def test_checks_versions_count_docs_and_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = root / "src/perfcollectharmony"
            tools = root / "tools"
            tests = root / "tests"
            for folder in (package, tools, tests):
                folder.mkdir(parents=True)
            (package / "__init__.py").write_text('__version__ = "0.1.0.dev2"\n', encoding="utf-8")
            (package / "sample.py").write_text("", encoding="utf-8")
            (tools / "sample.py").write_text("", encoding="utf-8")
            (tests / "test_dummy.py").write_text(
                "import unittest\nclass Example(unittest.TestCase):\n"
                "    def test_one(self): pass\n", encoding="utf-8")
            (root / "pyproject.toml").write_text(
                '[project]\nversion = "0.1.0.dev2"\n', encoding="utf-8")
            (root / "CHANGELOG.md").write_text(
                "# Changelog\n## 0.1.0-dev.2 — today\n", encoding="utf-8")
            readme = "# Project\n单元测试 1 条\n## 目录结构\n```\n" \
                     "src/perfcollectharmony/sample.py\ntools/sample.py\n```\n"
            (root / "README.md").write_text(readme, encoding="utf-8")
            errors, summary = check(root)
            self.assertEqual([], errors)
            self.assertEqual(1, summary["test_count"])

            (root / "README.md").write_text(
                readme.replace("1 条", "2 条").replace("tools/sample.py", "tools/missing.py")
                + "下一步\n", encoding="utf-8")
            (root / "pyproject.toml").write_text(
                '[project]\nversion = "0.1.0.dev3"\n', encoding="utf-8")
            errors, _ = check(root)
            self.assertTrue(any("版本不一致" in error for error in errors))
            self.assertTrue(any("测试条数不一致" in error for error in errors))
            self.assertTrue(any("规划性措辞" in error for error in errors))
            self.assertTrue(any("不存在的文件" in error for error in errors))

            (root / "README.md").write_text(
                readme.replace("单元测试 1 条", "3 条单元测试"), encoding="utf-8")
            errors, _ = check(root)
            self.assertTrue(any("声称 3，实际 1" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
