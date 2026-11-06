from private_recordings import local_recording
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perfcollectharmony.parser import parse_rounds


class ParserTests(unittest.TestCase):
    def test_real_stdout_last_two_complete_rounds(self):
        text = (local_recording('real_sp_daemon_last2.txt')).read_text(encoding="utf-8")
        self.assertTrue(text.endswith("command exec finished!\n"))
        self.assertEqual(2, text.count("order:0 "))
        self.assertIn("\n\norder:0 ", text)
        rounds = parse_rounds(text)
        self.assertEqual([196, 196], [len(row) for row in rounds])
        self.assertEqual(["345", "345"], [row["ttf"] for row in rounds])
        self.assertEqual(next(line.split('=',1)[1] for line in text.splitlines() if ' ProcAppName=' in line), rounds[0]["ProcAppName"])

    def test_single_round_and_terminal_line(self):
        text = "order:0 timestamp=1000\norder:1 fps=60\ncommand exec finished!\n"
        self.assertEqual([{"timestamp": "1000", "fps": "60"}], parse_rounds(text))

    def test_multiple_rounds_with_blank_lines_and_variable_field_counts(self):
        text = (
            "noise before capture\norder:0 timestamp=1000\norder:1 fps=45\n"
            "order:2 fpsJitters=16642031;;16644687\n\n"
            "order:0 timestamp=2000\norder:1 fps=NA\n"
            "order:2 fpsJitters=NA\norder:3 newFirmwareField=5\n"
            "command exec finished!\n"
        )
        self.assertEqual(
            [
                {"timestamp": "1000", "fps": "45", "fpsJitters": "16642031;;16644687"},
                {"timestamp": "2000", "fps": "NA", "fpsJitters": "NA", "newFirmwareField": "5"},
            ],
            parse_rounds(text),
        )

    def test_long_jitters_and_invalid_lines_are_safe(self):
        jitters = ";;".join(str(16000000 + i) for i in range(100))
        text = f"bad line\norder:2 orphan=1\norder:0 fpsJitters={jitters}\norder:4 invalid\n"
        self.assertEqual(jitters, parse_rounds(text)[0]["fpsJitters"])

    def test_empty_input(self):
        self.assertEqual([], parse_rounds("\ncommand exec finished!\n"))


if __name__ == "__main__":
    unittest.main()
