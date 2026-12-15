"""PerfCollect CLI and public workspace bootstrap."""
import argparse
from pathlib import Path
from perfcollect.capture.capture_timing import resolve_capture_timing
from perfcollect.capture.sampling_config import MIN_ANDROID_INTERVAL_S


def main(_prepared_web=None, _prepared_serial=None):
    ap = argparse.ArgumentParser(description="自研 PerfCollect 采集器（第一阶段：FPS/CPU/内存）")
    collector_dir = Path(__file__).resolve().parent
    ap.add_argument("--config", default=str(collector_dir / "config.json"), help="配置文件路径")
    ap.add_argument("--package", default=None, help="覆盖目标包名（测其他 App，如 --package com.example.game）")
    ap.add_argument("--process-pattern", default=None,
                    help="覆盖进程匹配模式；测原生 App 时传空字符串 --process-pattern \"\"")
    ap.add_argument("--show-foreground", action="store_true",
                    help="仅打印当前前台应用的包名/窗口，然后退出（用于找要测的 App）")
    ap.add_argument("--serial", default="", help="ADB设备完整标识；仅一个在线连接时自动选择，多连接须指定")
    ap.add_argument("--duration", type=float, default=None,
                    help="采集时长(秒)，覆盖 config.duration_s；0=手动停止")
    ap.add_argument("--interval", type=float, default=None,
                    help="采样间隔(秒)，覆盖 config.interval_ms")
    probe_options = ap.add_mutually_exclusive_group()
    ap.add_argument("--fps-query-mode", choices=("persistent", "oneshot", "probe"), default="probe",
                        help="FPS查询通信：probe默认C探针，失败回退长连接；persistent强制长连接；oneshot逐次查询")
    ap.add_argument("--fps-probe", default="auto", help="probe模式的FPS ARM ELF路径，默认auto选择内置产物")
    probe_options.add_argument("--cpu-probe", default="auto", help="CPU 探针 DEX/ARM ELF 路径；默认 auto 按设备ABI选择内置C探针")
    probe_options.add_argument("--no-cpu-probe", dest="cpu_probe", action="store_const", const=None, help="关闭CPU探针，使用ADB查询")
    ap.add_argument("--probe-interval", type=float, default=MIN_ANDROID_INTERVAL_S, help="CPU 设备探针采样周期（秒，默认与最快均为0.5）")
    ap.add_argument("--sampling-config", default=None, help="独立指标周期 JSON（秒），不改变报告汇总周期")
    ap.add_argument("--output", default=str(collector_dir / "output"), help="输出目录")
    ap.add_argument("--web", action="store_true", help="启动实时 Web 看板")
    ap.add_argument("--port", type=int, default=None,
                    help="Web端口；不传时优先8080，占用则递增；显式指定时不换端口")
    ap.add_argument("--no-browser", action="store_true",
                    help="启动看板后不自动打开浏览器（无头/CI 场景用）")
    ap.add_argument("--desktop-ready-file", help=argparse.SUPPRESS)
    ap.add_argument("--desktop-platform", choices=("android", "ios", "harmonyos"), help=argparse.SUPPRESS)
    ap.add_argument("--no-csv", action="store_true",
                    help="采集结束后不自动生成 CSV（仍可手动导出）")
    ap.add_argument("--auto", action="store_true",
                    help="跳过启动向导：自动解析目标进程并立即开始采集（旧行为/脚本用）")
    args = ap.parse_args()
    if args.port is not None and not 0 <= args.port <= 65535:
        ap.error("端口必须在0~65535之间")
    # 启动工作台不依赖采集配置、ADB或手机；选择连接后才校验采集参数。
    if args.web and not args.auto and not args.show_foreground and _prepared_web is None:
        from perfcollect.workbench.workspace import run_workspace
        return run_workspace(args, lambda web, selected: main(web, selected))
    from android_capture import run_android_capture
    return run_android_capture(args, ap.error, _prepared_web, _prepared_serial)


if __name__ == "__main__":
    result = main()
    if isinstance(result, int):
        raise SystemExit(result)
