"""Read-only HarmonyOS capability probe."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from typing import Iterable
import uuid

from . import __version__
from .hdc import CommandResult, HdcClient, HdcError, HdcTarget, find_hdc


PROBE_COMMANDS: tuple[tuple[str, str, float], ...] = (
    ("kernel", "uname -a", 10.0),
    ("os_version", "param get const.ohos.fullname", 10.0),
    ("product_model", "param get const.product.model", 10.0),
    ("cpu_abi", "param get const.product.cpu.abilist", 10.0),
    ("sp_daemon_help", "SP_daemon --help", 15.0),
    ("hidumper_help", "hidumper -h", 15.0),
    ("hidumper_cpu", "hidumper --cpuusage", 20.0),
    ("hidumper_mem", "hidumper --mem", 60.0),
    ("processes", "ps -ef", 20.0),
    ("proc_net_dev", "cat /proc/net/dev", 10.0),
)


def _result_dict(result: CommandResult) -> dict[str, object]:
    return {
        "argv": list(result.argv),
        "returncode": result.returncode,
        "ok": result.ok,
        "timed_out": result.timed_out,
        "text_failure": result.text_failure,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }


def infer_capabilities(results: dict[str, dict[str, object]]) -> dict[str, object]:
    """Extract only help-text clues; actual metric availability remains unverified."""
    help_result = results.get("sp_daemon_help", {})
    text = f"{help_result.get('stdout', '')}\n{help_result.get('stderr', '')}".lower()
    return {
        "sp_daemon_reachable": bool(help_result.get("ok")),
        "help_mentions": {
            "fps": "-f" in text or "fps" in text,
            "cpu": "-c" in text or "cpu" in text,
            "ram": "-r" in text or "ram" in text or "pss" in text,
            "temperature": "-t" in text or "temp" in text,
            "network": "-net" in text or "network" in text,
            "start_stop": "-start" in text and "-stop" in text,
        },
        "warning": "help_mentions 仅表示帮助文本出现该能力，不表示目标应用采集已成功。",
    }


def _target_dict(target: HdcTarget) -> dict[str, object]:
    return {
        "connect_key": target.connect_key,
        "state": target.state,
        "transport": target.transport,
        "usable": target.usable,
        "auto_selectable": target.auto_selectable,
        "raw": target.raw,
    }


def run_probe(
    client: HdcClient,
    connect_key: str,
    targets: Iterable[HdcTarget] = (),
) -> dict[str, object]:
    version = client.version()
    commands: dict[str, dict[str, object]] = {}
    for name, command, timeout_s in PROBE_COMMANDS:
        commands[name] = _result_dict(client.shell(connect_key, command, timeout_s=timeout_s))
    return {
        "schema_version": 1,
        "tool": "PerfCollectHarmony probe",
        "tool_version": __version__,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "connect_key": connect_key,
        "targets": [_target_dict(target) for target in targets],
        "hdc": _result_dict(version),
        "commands": commands,
        "capability_clues": infer_capabilities(commands),
    }


def render_markdown(report: dict[str, object]) -> str:
    commands = report["commands"]
    assert isinstance(commands, dict)
    clues = report["capability_clues"]
    assert isinstance(clues, dict)
    mentions = clues.get("help_mentions", {})
    lines = [
        "# PerfCollectHarmony 真机探针报告",
        "",
        f"- 采集时间（UTC）：{report['captured_at']}",
        f"- connect-key：`{report['connect_key']}`",
        f"- 探针版本：`{report['tool_version']}`",
        "",
        "## HDC 目标枚举",
        "",
    ]
    targets = report.get("targets", [])
    if isinstance(targets, list) and targets:
        lines.extend([
            "| connect-key | 传输 | 状态 | 默认候选 |",
            "|---|---|---|---|",
        ])
        for target in targets:
            assert isinstance(target, dict)
            lines.append(
                f"| `{target.get('connect_key', '')}` | "
                f"{target.get('transport', 'unknown')} | "
                f"{target.get('state', 'unknown')} | "
                f"{'是' if target.get('auto_selectable') else '否'} |"
            )
    else:
        lines.append("- 未记录目标枚举。")
    lines.extend([
        "",
        "## 命令结果",
        "",
        "| 项目 | 状态 |",
        "|---|---|",
    ])
    for name, result in commands.items():
        assert isinstance(result, dict)
        if result.get("ok"):
            status = "成功"
        elif result.get("timed_out"):
            status = (
                "超时（已有输出，可能不完整；见 probe.json）"
                if result.get("stdout")
                else "超时（无数据）"
            )
        else:
            status = "失败/不可用"
        lines.append(f"| `{name}` | {status} |")
    lines.extend(["", "## SP_daemon 帮助文本线索", ""])
    if isinstance(mentions, dict):
        for name, present in mentions.items():
            lines.append(f"- {name}: {'出现' if present else '未出现'}")
    lines.extend([
        "",
        "> 这些只是帮助文本线索，不代表真实采集成功。请以 `probe.json` 的原始输出和后续目标应用实测为准。",
        "",
    ])
    return "\n".join(lines)


def _default_output_dir() -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return Path("probe-output") / stamp


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="PerfCollectHarmony 只读真机能力探针")
    parser.add_argument("--hdc", help="hdc.exe 路径；省略时从 PATH 和 DevEco/SDK 目录自动查找")
    parser.add_argument("--connect-key", help="hdc connect-key；多设备时必填")
    parser.add_argument("--output", type=Path, help="输出目录")
    parser.add_argument("--wechat-pss-compare", action="store_true", help="手动标记微信小游戏进入前、局内、退出后，各采一次进程 PSS")
    return parser


def _run_wechat_pss_compare(hdc_path, key, output_dir):
    from .adapter import HarmonyAdapter
    from .wechat_pss import PHASES, capture_phase, compare_phases

    adapter = HarmonyAdapter.bounded(hdc_path)
    help_response = adapter.client.shell(key, 'SP_daemon --help', timeout_s=5)
    output_dir.mkdir(parents=True, exist_ok=False)
    comparison_id = uuid.uuid4().hex
    prompts = ('进入前：打开微信并停在进入小游戏之前。', '局内：进入小游戏并停留在要对照的画面。',
               '退出后：退出小游戏并回到微信。')
    print('三阶段请保持同一设备连接，分别完成场景操作后按回车采一次。')
    phases = []
    for phase, prompt in zip(PHASES, prompts):
        input(prompt + ' 按回车采样。')
        with (output_dir / f'{phase}-raw.jsonl').open('x', encoding='utf-8') as raw:
            def save_raw(receipt):
                raw.write(json.dumps(receipt, ensure_ascii=False) + '\n')
                raw.flush()
                os.fsync(raw.fileno())

            observation = capture_phase(adapter, key, comparison_id, phase, help_response, record_raw=save_raw)
        phases.append(observation)
        (output_dir / f'{phase}.json').write_text(json.dumps(observation, ensure_ascii=False, indent=2), encoding='utf-8')
    comparison = compare_phases(phases)
    (output_dir / 'wechat-pss-comparison.json').write_text(
        json.dumps(comparison, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f'微信 PSS 对照已保存：{output_dir.resolve()}')


def main(argv: Iterable[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        hdc_path = find_hdc(args.hdc)
        client = HdcClient(hdc_path)
        target = client.select_target(args.connect_key)
        if args.wechat_pss_compare:
            _run_wechat_pss_compare(hdc_path, target.connect_key, args.output or _default_output_dir())
            return 0
        report = run_probe(client, target.connect_key, client.last_targets)
    except (HdcError, OSError, ValueError, EOFError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        if not args.wechat_pss_compare:
            raise
        print('微信 PSS 对照已取消，已保存的阶段文件可单独查看。', file=sys.stderr)
        return 130

    output_dir = args.output or _default_output_dir()
    output_dir.mkdir(parents=True, exist_ok=False)
    (output_dir / "probe.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (output_dir / "probe.md").write_text(render_markdown(report), encoding="utf-8")
    print(f"探针完成：{output_dir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
