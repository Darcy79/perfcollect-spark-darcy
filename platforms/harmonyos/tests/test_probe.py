from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perfcollectharmony.hdc import CommandResult, HdcClient
from perfcollectharmony.probe import PROBE_COMMANDS, infer_capabilities, render_markdown, run_probe


class ProbeTests(unittest.TestCase):
    def test_hidumper_commands_and_timeout_output(self):
        commands = {name: (command, timeout) for name, command, timeout in PROBE_COMMANDS}
        self.assertEqual(("hidumper -h", 15.0), commands["hidumper_help"])
        self.assertEqual(("hidumper --mem", 60.0), commands["hidumper_mem"])

        def runner(argv, timeout_s):
            if argv[-1] == "hidumper --mem":
                self.assertEqual(60.0, timeout_s)
                return CommandResult(tuple(argv), -1, "PID 123 PSS 42 KB", "", timed_out=True)
            return CommandResult(tuple(argv), 0, "ok", "")

        report = run_probe(HdcClient("hdc", runner=runner), "PHONE")
        mem = report["commands"]["hidumper_mem"]
        self.assertFalse(mem["ok"])
        self.assertTrue(mem["timed_out"])
        self.assertEqual("PID 123 PSS 42 KB", mem["stdout"])
        markdown = render_markdown(report)
        self.assertIn("超时（已有输出，可能不完整；见 probe.json）", markdown)

    def test_timeout_without_stdout_is_not_reported_as_data(self):
        report = {
            "captured_at": "2026-09-21T00:00:00+00:00",
            "connect_key": "A",
            "tool_version": "test",
            "commands": {"hidumper_mem": {"ok": False, "timed_out": True, "stdout": ""}},
            "capability_clues": {"help_mentions": {}},
        }
        self.assertIn("超时（无数据）", render_markdown(report))

    def test_capabilities_are_only_help_clues(self):
        clues = infer_capabilities({
            "sp_daemon_help": {
                "ok": True,
                "stdout": "-f fps -c cpu -r pss -t temperature -net network -start -stop",
                "stderr": "",
            }
        })
        self.assertTrue(clues["sp_daemon_reachable"])
        self.assertTrue(all(clues["help_mentions"].values()))
        self.assertIn("不表示", clues["warning"])

    def test_render_markdown_marks_failure(self):
        report = {
            "captured_at": "2026-09-21T00:00:00+00:00",
            "connect_key": "A",
            "tool_version": "test",
            "targets": [{
                "connect_key": "COM1",
                "transport": "uart",
                "state": "ready",
                "auto_selectable": False,
            }],
            "commands": {"sp_daemon_help": {"ok": False}},
            "capability_clues": {"help_mentions": {"fps": False}},
        }
        text = render_markdown(report)
        self.assertIn("失败/不可用", text)
        self.assertIn("fps: 未出现", text)
        self.assertIn("`COM1`", text)
        self.assertIn("| uart | ready | 否 |", text)


if __name__ == "__main__":
    unittest.main()
