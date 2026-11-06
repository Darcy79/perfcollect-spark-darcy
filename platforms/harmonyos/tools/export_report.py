"""Generate an offline HTML or CSV report from a PerfCollectHarmony capture."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from perfcollectharmony.report import ReportError, export_html, export_csv  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从 Harmony JSONL 生成离线 HTML / CSV 报告")
    parser.add_argument("--input", type=Path, required=True, help="采集端生成的 capture.jsonl")
    parser.add_argument("--out", type=Path, help="导出路径；默认与输入同目录同名")
    parser.add_argument("--format", choices=("html", "csv"), default="html", help="默认 html；csv 为含来源与缺数原因的长表")
    args = parser.parse_args(argv)
    try:
        output = (export_csv if args.format == "csv" else export_html)(args.input, args.out)
    except (OSError, ReportError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    print(f"报告已生成：{output.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
