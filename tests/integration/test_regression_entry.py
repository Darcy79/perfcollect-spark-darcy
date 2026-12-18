"""Check local and CI regression commands without launching nested test runs."""
import json
from pathlib import Path
import re
import sys
import unittest
from unittest import mock

from tools.checks import run_regression as runner


ROOT = Path(__file__).resolve().parents[2]


class RegressionEntryTests(unittest.TestCase):
    def setUp(self):
        # Do not print mock group launches among the real test results.
        printer = mock.patch.object(runner, "print", create=True)
        printer.start()
        self.addCleanup(printer.stop)

    def group_steps(self, group):
        workflow = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
        self.assertRegex(workflow, rf"(?m)^ +(?:run: +)?python (?:-B )?tools/checks/run_regression\.py {group} *$")
        with mock.patch.object(runner, "run_step", return_value=0) as step:
            self.assertEqual(runner.main([group]), 0)
        return step.call_args_list

    def test_core_runs_root_and_android_before_consistency(self):
        root, android, consistency = self.group_steps("core")
        for step in (root, android, consistency):
            self.assertEqual(step.args[1][0], sys.executable)
            self.assertEqual(step.kwargs.get("cwd", ROOT), ROOT)
        for step, folder in ((root, "tests"), (android, "platforms/android/tests")):
            command = step.args[1]
            self.assertIn("-m unittest discover", " ".join(command))
            self.assertEqual(command[command.index("-s") + 1], folder)
        self.assertEqual(android.kwargs["pythonpath"], ("collector",))
        self.assertIn("tools/check_consistency.py", consistency.args[1])

    def test_android_failure_stops_core_and_preserves_exit_code(self):
        with mock.patch.object(runner, "run_step", side_effect=[0, 17]) as step:
            self.assertEqual(runner.main(["core"]), 17)
        self.assertEqual(step.call_count, 2)
        self.assertIn("platforms/android/tests", step.call_args.args[1])

    def test_platform_and_web_groups_match_ci(self):
        workflow = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
        matrix = re.search(r"python-version: (\[.*?\])", workflow)
        self.assertIsNotNone(matrix)
        with mock.patch.object(runner, "installed_python", side_effect=lambda v: v), \
                mock.patch("desktop_runtime._capture_interpreter", return_value="ios-env"):
            self.assertEqual(list(runner.local_groups()), [
                ("core", "3.12"), ("web", "3.12"),
                *(("harmony", version) for version in json.loads(matrix[1])),
                ("ios", "ios-env"),
            ])
        harmony, = self.group_steps("harmony")
        self.assertEqual(harmony.kwargs["cwd"], ROOT / "platforms/harmonyos")
        self.assertIn("tools/verify.py", harmony.args[1])
        self.assertIn("--require-js", harmony.args[1])

        verify, offline = self.group_steps("ios")
        for step in (verify, offline):
            self.assertEqual(step.kwargs["pythonpath"],
                             ("collector", "platforms/ios/src", "platforms/ios/tests"))
        self.assertIn("verify_sources(", " ".join(verify.args[1]))
        self.assertIn("-m unittest", " ".join(offline.args[1]))
        for module in ("test_core", "test_workspace_apps", "test_network_source", "test_graphics_gpu"):
            self.assertIn(module, offline.args[1])

        scripts = []
        for step in self.group_steps("web"):
            command = step.args[1]
            self.assertEqual(Path(command[0]).stem.lower(), "bun")
            scripts.append(command[-1])
        self.assertCountEqual(scripts, [
            "tests/frontend/test_nearest_cat.js",
            "tests/frontend/test_frame_time_viewport.js",
            "tests/frontend/test_network_status.js",
        ])
