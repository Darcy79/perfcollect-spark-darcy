from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perfcollectharmony.hdc import CommandResult, HdcClient, HdcError, HdcMissingError, find_hdc, parse_targets


class HdcParsingTests(unittest.TestCase):
    def test_parse_empty_targets(self):
        self.assertEqual([], parse_targets("[Empty]\n"))

    def test_parse_compact_targets(self):
        targets = parse_targets("FMR0223C13000649\n192.0.2.10:8710\n")
        self.assertEqual(["FMR0223C13000649", "192.0.2.10:8710"], [t.connect_key for t in targets])
        self.assertTrue(all(t.usable for t in targets))

    def test_parse_verbose_state(self):
        targets = parse_targets("ABC123 USB Unauthorized Phone hdc\nDEF456 USB Connected Tablet hdc\n")
        self.assertEqual("unauthorized", targets[0].state)
        self.assertFalse(targets[0].usable)
        self.assertEqual("connected", targets[1].state)
        self.assertTrue(targets[1].usable)

    def test_parse_uart_transport_and_tty_key(self):
        targets = parse_targets("COM1 UART Ready unknown hdc\n/dev/ttyUSB0 Ready\n")
        self.assertEqual("uart", targets[0].transport)
        self.assertTrue(targets[0].is_uart)
        self.assertTrue(targets[1].is_uart)
        self.assertTrue(all(target.usable for target in targets))
        self.assertTrue(all(not target.auto_selectable for target in targets))

    def test_fail_text_overrides_zero_exit_code(self):
        result = CommandResult(("hdc", "shell"), 0, "[Fail]Device not founded", "")
        self.assertFalse(result.ok)
        self.assertTrue(result.text_failure)

    def test_hidumper_rejected_option_overrides_zero_exit_code(self):
        result = CommandResult(
            ("hdc", "shell", "hidumper --help"),
            0,
            "hidumper: option pid missed. help",
            "",
        )
        self.assertFalse(result.ok)
        self.assertTrue(result.text_failure)

    def test_hidumper_missing_pid_overrides_zero_exit_code(self):
        # 真机实测（2026-09-24，MODEL-B）：四个按 PID 的子命令传入不存在的 PID 时
        # 退出码均为 0，只在输出里写 "hidumper: No such process: <pid>"。
        for command in (
            "hidumper --net 999999",
            "hidumper --mem 999999 --prune",
            "hidumper --cpuusage 999999",
            "hidumper --storage 999999",
        ):
            with self.subTest(command=command):
                result = CommandResult(
                    ("hdc", "shell", command), 0, "hidumper: No such process: 999999", ""
                )
                self.assertFalse(result.ok)
                self.assertTrue(result.text_failure)


class HdcSelectionTests(unittest.TestCase):
    @staticmethod
    def _runner(output: str):
        def run(argv, timeout_s):
            del timeout_s
            return CommandResult(tuple(argv), 0, output, "")
        return run

    def test_multiple_targets_require_explicit_selection(self):
        client = HdcClient("hdc", runner=self._runner("A\nB\n"))
        with self.assertRaisesRegex(HdcError, "多个设备"):
            client.select_target()

    def test_explicit_target_is_selected(self):
        client = HdcClient("hdc", runner=self._runner("A\nB\n"))
        self.assertEqual("B", client.select_target("B").connect_key)

    def test_unauthorized_target_is_rejected(self):
        client = HdcClient("hdc", runner=self._runner("A USB Unauthorized Phone hdc\n"))
        with self.assertRaisesRegex(HdcError, "不可用"):
            client.select_target("A")

    def test_uart_is_ignored_when_usb_target_is_available(self):
        output = "COM1 UART Ready unknown hdc\nPHONE USB Connected Phone hdc\n"
        client = HdcClient("hdc", runner=self._runner(output))
        self.assertEqual("PHONE", client.select_target().connect_key)
        self.assertEqual(["COM1", "PHONE"], [target.connect_key for target in client.last_targets])

    def test_uart_only_has_clear_error(self):
        client = HdcClient("hdc", runner=self._runner("COM1 UART Ready unknown hdc\n"))
        with self.assertRaisesRegex(HdcError, "UART.*COM1"):
            client.select_target()

    def test_explicit_uart_target_is_selected(self):
        client = HdcClient("hdc", runner=self._runner("COM1 UART Ready unknown hdc\n"))
        self.assertEqual("COM1", client.select_target("COM1").connect_key)


class HdcDiscoveryTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows-only managed tool path')
    def test_managed_hdc_uses_only_pinned_directory_and_existing_installation_wins(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            digest = 'a' * 64
            cache = root / 'PerfCollect' / 'device-tools' / 'harmonyos'
            pinned = cache / digest / 'hdc.exe'
            unpinned = cache / ('b' * 64) / 'hdc.exe'
            unpinned.parent.mkdir(parents=True)
            unpinned.touch()
            manifest = root / 'windows-tool.json'
            manifest.write_text('{"sha256":"../elsewhere"}', encoding='utf-8')
            existing = root / 'existing.exe'
            with (mock.patch.dict(os.environ, {'LOCALAPPDATA': str(root)}, clear=True),
                  mock.patch('perfcollectharmony.hdc._WINDOWS_TOOL_MANIFEST', manifest),
                  mock.patch('perfcollectharmony.hdc._hdc_candidates', return_value=()),
                  mock.patch('perfcollectharmony.hdc._default_runner',
                             return_value=CommandResult(('fake',), 0, 'Ver: synthetic', '')) as run):
                with self.assertRaises(HdcMissingError) as missing:
                    find_hdc()
                self.assertEqual('prepare_harmonyos', missing.exception.preparation_action)
                run.assert_not_called()
                manifest.write_text(f'{{"sha256":"{digest}"}}', encoding='utf-8')
                pinned.parent.mkdir()
                pinned.touch()
                self.assertEqual(str(pinned.resolve()), find_hdc())
                run.assert_called_once_with((str(pinned), 'version'), 5.0)
                existing.touch()
                run.reset_mock()
                with mock.patch('perfcollectharmony.hdc._hdc_candidates', return_value=(existing,)):
                    self.assertEqual(str(existing.resolve()), find_hdc())
                run.assert_called_once_with((str(existing), 'version'), 5.0)

    def test_explicit_path_never_falls_back_and_unusable_installation_is_not_missing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / 'configured.exe'
            with (mock.patch('perfcollectharmony.hdc._hdc_candidates', return_value=(path,)) as existing,
                  mock.patch('perfcollectharmony.hdc._managed_hdc_candidates', return_value=()) as managed,
                  mock.patch('perfcollectharmony.hdc._default_runner', side_effect=OSError('synthetic invalid binary'))):
                with self.assertRaisesRegex(HdcError, '找不到指定') as missing:
                    find_hdc(path)
                self.assertIsNone(getattr(missing.exception, 'preparation_action', None))
                path.touch()
                with self.assertRaisesRegex(HdcError, '指定的 hdc 无法运行') as invalid:
                    find_hdc(path)
                self.assertIsNone(getattr(invalid.exception, 'preparation_action', None))
                existing.assert_not_called()
                managed.assert_not_called()
                with self.assertRaisesRegex(HdcError, '版本探测失败') as invalid:
                    find_hdc()
                self.assertIsNone(getattr(invalid.exception, 'preparation_action', None))

    def test_find_hdc_from_deveco_path_and_validate_version(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            deveco = Path(temp_dir) / "DevEco Studio"
            hdc = deveco / "sdk" / "default" / "openharmony" / "toolchains" / "hdc.exe"
            hdc.parent.mkdir(parents=True)
            hdc.touch()
            result = CommandResult((str(hdc), "version"), 0, "Ver: test", "")
            with (
                mock.patch.dict(os.environ, {"PATH": str(deveco / "bin")}, clear=True),
                mock.patch("perfcollectharmony.hdc.shutil.which", return_value=None),
                mock.patch("perfcollectharmony.hdc._default_runner", return_value=result) as runner,
            ):
                self.assertEqual(str(hdc.resolve()), find_hdc())
            self.assertEqual((str(hdc), "version"), runner.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
