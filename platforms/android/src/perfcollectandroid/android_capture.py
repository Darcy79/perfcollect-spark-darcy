"""Android capture orchestration; public entry point only routes requests here."""
import os
import queue
import signal
import sys
import threading
import time
from datetime import datetime

from platforms.android.connection.adb import AdbError
from android_backend import configure_sampling, create_process_collectors
from android_preparation import AndroidPreparation, AndroidPreparationCancelled
from platforms.android.runtime.cpu_probe import validate_probe_options
from android_runtime import AndroidRuntime
from perfcollect.capture.sampling import MetricMailbox
from android_aggregation import SampleAggregator
from .android_sampling import android_record_sink
from perfcollect.capture.sampling_config import load_sampling_intervals
from .android_stop import AndroidCaptureSession as CaptureSession, AndroidTargetContext
from perfcollect.capture.target_switcher import TargetSwitcher
from perfcollect.storage.sample_recording import SampleRecording, finish_sample_recording
from perfcollect.storage.jsonl_writer import JsonlWriter
from perfcollect.capture.capture_outcome import CaptureOutcome
from perfcollect.capture.console_output import format_sample_status
from perfcollect.capture.event_sink import JsonlEventSink
from perfcollect.storage.capture_storage import DETAILS_DIRECTORY, compress_closed_file, report_detail_path
from perfcollect.capture.capture_output_scope import CaptureOutputScope
from android_report_outputs import export_android_outputs as finalize_capture_outputs
from perfcollect.storage.runtime_config import load_config, persist_runtime_target
from perfcollect.capture.runtime_health import backoff_sleep
from android_health import AndroidRuntimeHealthTracker, row_has_any_value

from perfcollect.capture.capture_timing import resolve_capture_timing

def run_android_capture(args, on_config_error, _prepared_web=None, _prepared_serial=None, *, ui_factory=None):
    args.port = 8080 if args.port is None else args.port
    try:
        cfg = load_config(args.config)
        if not isinstance(cfg, dict):
            raise ValueError("采集配置根节点必须是对象")
        args.interval, args.duration = resolve_capture_timing(args.interval, args.duration, cfg)
        sampler_intervals = load_sampling_intervals(args.sampling_config)
        args.probe_interval = validate_probe_options(
            None if args.cpu_probe == "auto" else args.cpu_probe, args.probe_interval,
        )
    except (ValueError, OSError) as e:
        if _prepared_web is not None:
            raise ValueError(f"采集配置错误：{e}") from e
        on_config_error(str(e))
    package = args.package if args.package is not None else cfg.get("package", "com.tencent.mm")
    process_pattern = args.process_pattern if args.process_pattern is not None \
        else cfg.get("process_pattern", "appbrand")
    serial = _prepared_serial or args.serial or cfg.get("serial", "")
    outdir = args.output          # 输出根目录（output/）
    os.makedirs(outdir, exist_ok=True)

    preparation = AndroidPreparation()
    prepared_connection = None
    try:
        try:
            prepared_connection = preparation.connect(serial, fps_query_mode=args.fps_query_mode)
        except AdbError as error:
            print(f"[-] {error}")
            raise SystemExit(1) from error
        result = _run_android_capture(args, on_config_error, cfg, sampler_intervals, package, process_pattern,
                                    outdir, preparation, prepared_connection, _prepared_web, serial, ui_factory)
        return result or CaptureOutcome("cancelled", "before_sampling", samples=0)
    except AndroidPreparationCancelled:
        print("[=] 已取消，未创建任何采集数据。")
        return CaptureOutcome("cancelled", "before_sampling", samples=0)
    finally:
        if prepared_connection is not None:
            primary = sys.exc_info()[1]
            try:
                prepared_connection.close()
            except Exception as error:
                if primary is None:
                    raise
                primary.android_cleanup_errors = tuple(prepared_connection.cleanup_errors)
                print(f"[!] Android连接清理失败: {error}", file=sys.stderr)


def _run_android_capture(args, on_config_error, cfg, sampler_intervals, package, process_pattern,
                         outdir, preparation, prepared_connection, _prepared_web, serial, ui_factory):
    adb, connection = prepared_connection.adb, prepared_connection.info
    print(f"[+] 已连接设备: {adb.serial}（{connection['label']}）")
    if connection["network_note"]:
        print("[!] " + connection["network_note"])

    # 仅打印当前前台应用（方便确定要测哪个 App），然后退出
    if args.show_foreground:
        try:
            out = adb.shell(["dumpsys", "window"])
            for line in out.splitlines():
                if "mCurrentFocus" in line:
                    print(f"[+] 当前前台窗口: {line.strip()}")
                    break
            else:
                print("[-] 未取到前台窗口")
        except Exception as e:
            print(f"[-] 获取前台窗口失败: {e}")
        sys.exit(0)

    try:
        args.cpu_probe, sampling_info, query_backend_status = configure_sampling(
            adb, cpu_probe=args.cpu_probe, fps_probe=args.fps_probe,
            fps_query_mode=args.fps_query_mode, probe_interval=args.probe_interval,
            sampler_intervals=sampler_intervals, report_interval=args.interval,
            connection=connection)
    except (ValueError, OSError) as error:
        on_config_error(str(error))
    if args.cpu_probe:
        print(f"[+] CPU探针: {sampling_info['cpu_probe']['implementation']}，周期 {args.probe_interval}s")
    else:
        print(f"[!] CPU使用查询采集: {sampling_info['cpu_probe']['reason']}")

    # Ctrl+C、Web 停止/退出与后台采集线程共用同一会话生命周期。
    session = CaptureSession()
    ui = None

    def _handler(sig, frame):
        if session.is_stopping:
            # 第二次 Ctrl+C：彻底退出（含 Web 服务）
            if _prepared_web is not None:
                session.request_shutdown()
                if ui:
                    ui.close_workspace()
                return
            if ui:
                ui.stop()
            sys.exit(0)
        session.request_stop()

    # 向导开始前注册：等待选择进程时按 Ctrl+C 也走标准会话收口路径。
    signal.signal(signal.SIGINT, _handler)

    def _cancel_before_capture(message="[=] 已取消，未创建任何采集数据。"):
        """初始化阶段的统一取消卡口，避免收到 SIGINT 后继续创建输出。"""
        if not session.is_stopping:
            return False
        print(message)
        if ui and _prepared_web is None:
            ui.stop()
        return True

    # ---------------- 启动向导（2026-09-11）：先探测、用户确认后才开始记录 ----------------
    # 背景：微信可同时存在 appbrand0/1/2 三个实例，自动选进程曾两次采到闲置实例
    # （2026-09-11 实测：采到 appbrand0 PSS 231MB / CPU 增量近 0，而游戏实际在
    # appbrand1：PSS 1035MB；FPS 层名 AppBrandUI1 与进程 appbrand0 不匹配）。
    # 新流程：探测（只读，**不创建任何采集输出**）→ 网页列出候选与推荐 → 用户选定
    # → 才创建 jsonl 并开始采样。命令行 --auto（或不带 --web）保持旧的自动解析行为。
    wizard = bool(args.web and not args.auto)
    pending_target = {"package": package, "process_pattern": process_pattern}

    if args.web:
        if ui_factory is None:
            from android_web_bridge import create_android_ui
            ui_factory = create_android_ui
        ui = ui_factory(args, outdir, adb, process_pattern, _prepared_web)
        port = ui.port
        if session.shutdown_requested:
            ui.close_workspace()
        ui.set_status(connection=connection, device=adb.serial, device_info={
            "connection": dict(connection),
            "network_state": dict(getattr(prepared_connection, "network_state", {"state": "unknown"})),
        })

        def _stop_capture():
            """看板 POST /api/stop：请求停止，并中止后台应用名解析。"""
            session.request_stop()
            ui.set_status(phase="saving", running=False)
            ui.abort_label_resolve()
            print("[>] 已从看板收到停止采集请求", flush=True)

        def _shutdown_all():
            """看板 POST /api/shutdown：停止采集后自然退出程序。"""
            session.request_shutdown()
            if _prepared_web is not None:
                ui.close_workspace()
            ui.abort_label_resolve()
            print("[>] 已从看板收到退出程序请求", flush=True)

        # 向导阶段即可停止/退出，不再等采集器初始化完成后才注册。
        ui.set_stop_callback(_stop_capture)
        ui.set_shutdown_callback(_shutdown_all)

        if wizard:
            def _select_pending_target(new_package, new_pattern=""):
                """启动前只更新目标；真正的采集器在用户确认后再创建。"""
                new_package = (new_package or "").strip()
                new_pattern = new_pattern or ""
                cfg["package"] = new_package
                cfg["process_pattern"] = new_pattern
                try:
                    persist_runtime_target(
                        args.config, new_package, new_pattern)
                except Exception as exc:
                    print(f"[!] 目标持久化失败（不影响本次选择）: {exc}", flush=True)
                pending_target["package"] = new_package
                pending_target["process_pattern"] = new_pattern
                ui.set_pending_target(new_package, new_pattern)
                if new_pattern:
                    message = f"已选择 {new_package}，请确认候选进程后开始采集"
                else:
                    message = f"已选择 {new_package}，可直接开始采集"
                print(f"[>] {message}", flush=True)
                return True, message

            # 采集开始前也必须允许下拉框改变目标；开始后会替换为 TargetSwitcher。
            ui.set_switch_callback(_select_pending_target)
            ui.set_pending_target(package, process_pattern)
        # 启动指引（exe 版没有 bat 的说明文字，关键信息必须在这里讲清楚）：
        # 看板地址 / 历史报告地址 / 数据目录绝对路径 / 如何开始与停止
        print("")
        print("=" * 60)
        print("  PerfCollect-CN 看板已启动")
        open_hint = "（即将自动打开浏览器）" if not args.no_browser else ""
        print(f"  实时看板  : http://localhost:{port}  {open_hint}".rstrip())
        print(f"  历史报告  : http://localhost:{port}/report.html")
        print(f"  数据目录  : {os.path.abspath(outdir)}")
        if wizard:
            print("  采集流程  : ① 网页上选择目标进程 ② 点「开始采集」→ 才开始记录数据")
        else:
            print("  停止方式  : 本窗口按 Ctrl+C 一次停采集，再按一次退出")
        print("=" * 60)
        print("")
        if not args.no_browser and _prepared_web is None:
            ui.open_browser()

    chosen_pid, chosen_name = None, None
    if wizard:
        print("[*] 正在确认采集目标（只读，不记录任何采集数据）…", flush=True)
        probe_info = ui.probe_candidates(force=True)
        if probe_info.get("direct"):
            print(f"[+] 已选择普通 App: {package}（开始后自动解析主进程）")
        elif probe_info.get("ok"):
            layer = probe_info.get("layer") or {}
            print("[+] 候选进程（网页上可选择，★为推荐）：")
            for c in probe_info["candidates"]:
                mark = " ★推荐" if c.get("recommended") else ""
                print(f"    pid={c['pid']:<7} {c['name']:<30} 内存 {c['rss_mb']}MB  "
                      f"CPU增量 {c['cpu_delta_pct']}%{mark}")
            if layer.get("name"):
                print(f"[+] 游戏渲染层: {layer['name']}"
                      f"（AppBrandUI{layer.get('appbrand_index')}）")
            print(f"[+] 推荐: pid={probe_info.get('recommended_pid')}"
                  f"（{probe_info.get('recommend_detail')}）")
        else:
            print(f"[!] 探测未成功: {probe_info.get('error')}")
        if ui:
            ui.set_status(phase="waiting", candidates=probe_info,
                           device=adb.serial, target=package,
                           process_pattern=process_pattern)
        console_start = None
        if _prepared_web is not None:
            from perfcollect.workbench.workspace import ConsoleStartInput
            console_start = ConsoleStartInput()
        if console_start is None or console_start.console is not None:
            print("[*] 网页上选择目标进程 → 点「开始采集」；也可直接在本窗口按回车（用推荐项）"
                  "或输入 pid 后回车；命令行 --auto 可跳过向导")
        else:
            print("[*] 网页上选择目标进程 → 点「开始采集」；命令行 --auto 可跳过向导")
        # 终端兜底输入（网页界面做好之前的可用路径）：后台线程读一行，主循环轮询
        _in_q = queue.Queue()

        def _stdin_reader():
            try:
                _in_q.put(input())
            except Exception:
                pass

        if _prepared_web is None:
            threading.Thread(target=_stdin_reader, daemon=True, name="stdin-reader").start()
        _last_wait_log = 0.0
        while not session.is_stopping:
            req = ui.take_start_request() if ui else None
            if req:
                chosen_pid = req.get("pid")
                chosen_name = req.get("name")
                print(f"[>] 收到开始指令（网页）: pid={chosen_pid} {chosen_name}", flush=True)
                break
            if console_start is not None:
                line = console_start.poll()
                if line is not None:
                    line = line.strip()
            else:
                try:
                    line = (_in_q.get_nowait() or "").strip()
                except queue.Empty:
                    line = None
            if line is not None:
                if line == "":
                    rec = (probe_info or {}).get("recommended_pid")
                    if rec:
                        chosen_pid = rec
                        for c in (probe_info or {}).get("candidates", []):
                            if c["pid"] == rec:
                                chosen_name = c["name"]
                                break
                        print(f"[>] 回车确认 → 使用推荐 pid={chosen_pid} {chosen_name}", flush=True)
                        break
                    if not pending_target["process_pattern"]:
                        print(f"[>] 回车确认 → 采集 {pending_target['package']}（自动解析主进程）",
                              flush=True)
                        break
                    print("[!] 无推荐项可用，请在网页上选择（或输入 pid）", flush=True)
                elif line.isdigit():
                    chosen_pid = int(line)
                    for c in (probe_info or {}).get("candidates", []):
                        if c["pid"] == chosen_pid:
                            chosen_name = c["name"]
                            break
                    print(f"[>] 已选定 pid={chosen_pid} {chosen_name}", flush=True)
                    break
                elif line:
                    print(f"[!] 无法识别输入 {line!r}：回车用推荐项，或输入候选 pid", flush=True)
                threading.Thread(target=_stdin_reader, daemon=True,
                                 name="stdin-reader").start()
            if time.time() - _last_wait_log > 30:
                _last_wait_log = time.time()
                print("[*] 仍在等待「开始采集」…（网页点按钮 / 本窗口回车 / Ctrl+C 退出）",
                      flush=True)
            time.sleep(0.3)
        if session.is_stopping:
            _cancel_before_capture()
            return
        if not chosen_pid and pending_target["process_pattern"]:
            # 理论上 /api/start 会带 pid；这里兜底用推荐项，避免"开始了却没有目标"
            rec = (probe_info or {}).get("recommended_pid")
            if rec:
                chosen_pid = rec
                for c in (probe_info or {}).get("candidates", []):
                    if c["pid"] == rec:
                        chosen_name = c["name"]
                        break
                print(f"[!] 未指定进程，回退到推荐 pid={chosen_pid}")

        # 用户可能在等待页将微信切换为普通 APK（或切回微信），后续所有采集器
        # 必须使用确认时的最终目标，而不是进程启动时从 config 读到的旧值。
        package = pending_target["package"]
        process_pattern = pending_target["process_pattern"]

    if _cancel_before_capture():
        return

    if ui:
        # 确认目标后不再排队解析应用名，避免与正式准备/采样争抢ADB。
        # 已在途的名称查询结束后才会检查取消；这里不等待，也不强杀查询。
        ui.abort_label_resolve()

    # 确认后的目标交给Android准备边界；保留原提示时机及固定PID语义。
    def show_resolved(resolver, pid):
        if chosen_pid:
            print(f"[+] 目标进程（用户指定）: {chosen_name or package} pid={pid}")
        elif pid:
            print(f"[+] 目标进程: {package}（匹配 {process_pattern or '主进程'}） pid={pid}")
        else:
            print(f"[!] 未找到 {package} 的进程，请确认小游戏已打开且在前台。")

    try:
        prepared_target = preparation.prepare_target(
            prepared_connection, package, process_pattern, fixed_pid=chosen_pid,
            fixed_name=chosen_name, cancelled=lambda: session.is_stopping,
            on_resolved=show_resolved)
    except AndroidPreparationCancelled:
        _cancel_before_capture()
        return
    resolver, pid, collectors = prepared_target.resolver, prepared_target.pid, prepared_target.collectors
    # v75：FPS 0.5s、主循环通常 1s；只存 latest 会覆盖前一窗口。
    # 保留最多 256 个待落盘窗口（约 128s），溢出会显式记录 dropped，不静默丢失。
    metric_mailbox = MetricMailbox({"fps": 256})
    deadline_ns = None

    def cutoff_ns():
        stopped_ns = getattr(session, "stop_ns", None)
        if stopped_ns is None:
            return deadline_ns
        return stopped_ns if deadline_ns is None else min(stopped_ns, deadline_ns)

    target_context = AndroidTargetContext(
        package, process_pattern, resolver, pid, collectors, cutoff_ns=cutoff_ns)

    try:
        metadata = preparation.probe_device(
            prepared_connection, cancelled=lambda: session.is_stopping,
            on_cores=lambda cores: print(f"[+] CPU 核数: {cores}"))
    except AndroidPreparationCancelled:
        _cancel_before_capture()
        return
    cores, device_info = metadata.cores, metadata.device_info
    if device_info.get("model"):
        print(f"[+] 设备: {device_info.get('market_name') or device_info.get('model')}"
              f"（{device_info.get('model')}）")

    if _cancel_before_capture():
        return

    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    with CaptureOutputScope(outdir, "android", run_id) as outputs:
        paths = outputs.paths
        run_dir = paths.run_dir
        out_file = paths.jsonl
        jsonl_writer = JsonlWriter(out_file).start()
        close_jsonl = outputs.own(jsonl_writer.close)
        # meta 必须先于 Web 回调和采样线程注册，确保任何并发事件都排在首行之后。
        jsonl_writer.write({
            "ts": round(time.time(), 3),
            "event": "meta",
            "schema_version": 3,
            "platform": paths.platform,
            "sampling": sampling_info,
            "sample_recording": {"schema_version": 1, "directory": DETAILS_DIRECTORY, "suffix": ".samples.jsonl"},
            "fps_window_mode": "preserved",
            "frame_interval_mode": "surfaceflinger_observed",
            "metric_freshness_mode": "sampled_at",
            "cores": cores,
            "proc_name": target_context.state().proc_name or package,
            "device": device_info,
        }, flush=True)
        samples_file = report_detail_path(out_file, ".samples.jsonl", create_directory=True)
        sample_recording = SampleRecording(samples_file, sampling_info=sampling_info).start()
        outputs.own(sample_recording.writer.close)
        target_context.set_record_sink(android_record_sink(sample_recording.record))
        if sampling_info["experimental_cpu_cadence"]:
            print("[!] 使用自定义 CPU 查询周期；实际周期与开销需真机验证，不代表精度保证。")
        print(f"[*] 开始采集（间隔 {args.interval}s，{'Ctrl+C 停止' if not args.duration else f'{args.duration}s'}）")
        print(f"[*] 数据目录: {run_dir}")

        events_file = report_detail_path(out_file, ".events.jsonl")
        diagnostic_file = report_detail_path(out_file, ".crash.log")
        # 公共主流程拥有路径和sink；Android只接收事件投递接口，不创建报告文件。
        events_sink = JsonlEventSink(events_file, diagnostic_file)
        close_events = outputs.own(events_sink.close)
        runtime = AndroidRuntime(
            adb, serial, session, target_context, metric_mailbox, sampler_intervals,
            jsonl_writer, events_sink.write_many, cpu_path=args.cpu_probe,
            probe_interval=args.probe_interval, chosen_pid=chosen_pid,
            set_status=ui.set_status if ui else None,
            log=lambda message: print(message, flush=True))
        def _stop_event_capture():
            try:
                runtime.close_events()
            except Exception as error:
                print(f"[!] logcat 停止/尾部事件落盘失败: {error}")
            finally:
                close_events()

        n = 0
        end_reason = "stop_requested"
        cancelled_before_workers = False
        wrote_any = False   # 首点门槛：写出第一行有效数据前跳过全空行（任务⑤）
        sample_aggregator = None
        try:
            runtime.start_events()
            # 实时 Web 看板：服务启动与"打开浏览器"已在启动向导阶段提前完成，
            # 这里只在**用户确认、采集真正开始后**更新状态——向导模式下此前不产生任何输出文件。
            if ui:
                ui.set_status(sampling=sampling_info, running=True, device=adb.serial, pid=pid, run_id=run_id,
                               report_name=paths.report_name, platform=paths.platform,
                               target=package, process_pattern=process_pattern,
                               cores=cores, device_info=device_info,
                               started_at=datetime.now().strftime("%H:%M:%S"),
                               phase="running",
                               target_source=("user" if chosen_pid else "auto"))

                # 热切换编排已从 main.py 收口到独立组件；目标相关采集器重建，
                # 设备网络和电池随会话保留，切换事件先于新目标可见。
                target_switcher = TargetSwitcher(
                    adb, cfg, args.config, target_context, metric_mailbox,
                    jsonl_writer, ui, collectors_factory=create_process_collectors)
                ui.set_switch_callback(target_switcher.apply)

            if session.is_stopping:
                cancelled_before_workers = True
                return

            start = time.time()
            start_ns = time.monotonic_ns()
            last_captured_at = start
            if args.duration:
                deadline_ns = start_ns + round(args.duration * 1_000_000_000)
            sample_aggregator = SampleAggregator(start)
            runtime.start_workers()
            runtime_health = AndroidRuntimeHealthTracker(sampler_intervals)
            runtime.begin_reporting()
            while not session.is_stopping:
                sample_recording.check()
                if ui:
                    ui.set_status(sampling_runtime=runtime.sampling_status(),
                                   cpu_backend=runtime.cpu_status(query_backend_status))
                ts = time.time()
                if deadline_ns is not None and time.monotonic_ns() >= deadline_ns:
                    end_reason = "duration_elapsed"
                    break
                # 指标窗口与目标标签来自同一原子快照，避免热切换时跨代错标。
                latest, pending, dropped, target_state = target_context.snapshot_mailbox(
                    metric_mailbox, sampler_intervals, drain_keys=("fps",))
                runtime.observe_target(target_state, max(0.0, (ts - start) * 1000.0))
                row = sample_aggregator.build(
                    ts, target_state.package, latest, pending, dropped,
                    target_generation=target_state.generation)

                # 运行健康状态只计算状态沿；ADB/Web/落盘副作用仍由主流程执行。
                health = runtime_health.update(row)
                # 缺数/断连事件落盘（2026-09-11 事故复盘）：状态沿触发，去重不刷屏。
                # 事件行带 event 字段，前端 prepareRows / 导出 data_rows /
                # data_health 均按该字段跳过，不参与采样点统计。
                for ev in health["channel_events"]:
                    jsonl_writer.write({"ts": round(ts, 3), **ev})
                if health["probe_required"]:
                    if adb.is_device_alive():
                        print("[!] 连续采样失败但设备在线：请确认目标应用在前台/渲染层存在", flush=True)
                        if ui:
                            ui.set_status(running=False)
                    else:
                        print("[!] 检测到设备断连！请检查所选USB或无线ADB连接；不会自动切换设备/连接，长流可能回退查询", flush=True)
                        if ui:
                            ui.set_status(running=False, device="断连")
                elif health["recovered"] and ui:
                    ui.set_status(running=True, device=adb.serial)

                for msg in health["health_alerts"]:
                    print(f"[!] 数据健全性告警: {msg}", flush=True)

                # 首点门槛（2026-09-11）：采集启动后各指标线程尚未产出首份快照时，
                # 首行全空（实测首点 t≈0.4s 全指标 None）。跳过"任何指标都无值"的行
                # 直到写出第一行有效数据；之后即使某行暂时全空也照写（中断/恢复形态
                # 要留痕）。主循环节奏未变，不影响 t_ms 起点语义与 --duration 计时。
                if wrote_any or row_has_any_value(row):
                    jsonl_writer.write(row, flush=True)
                    last_captured_at = ts
                    n += 1
                    wrote_any = True
                    if ui:
                        ui.add_sample(row)

                runtime.poll_events()

                print(format_sample_status(row))
                # v61：连续失败退避——设备半死（每次 adb shell 阻塞至 timeout）时
                # 降低主循环空转频率，避免把断连告警拖到最坏 3 分钟；恢复即回正常节奏。
                delay = backoff_sleep(args.interval, health["fail_streak"])
                if deadline_ns is not None:
                    delay = min(delay, (deadline_ns - time.monotonic_ns()) / 1_000_000_000)
                session.wait(delay)
        finally:
            # duration 到期时也统一停止生产者；阻塞中的 adb 调用只有限等待，不强杀线程。
            try:
                session.request_stop()
                stopped_ns = cutoff_ns()
                runtime.stop_workers()
                finish_sample_recording(session, target_context, sample_recording, timeout=0,
                                        scheduler=runtime.scheduler, cpu_backend=runtime.cpu_backend)
                if sample_aggregator is not None:
                    latest, pending, dropped, target = target_context.snapshot_mailbox(
                        metric_mailbox, sampler_intervals, drain_keys=("fps",))
                    if pending.get("fps"):
                        completed_ns = stopped_ns if stopped_ns is not None else time.monotonic_ns()
                        stopped_at = max(last_captured_at, start + (completed_ns - start_ns) / 1_000_000_000)
                        row = sample_aggregator.build(stopped_at, target.package, latest, pending,
                                                      dropped, target_generation=target.generation)
                        jsonl_writer.write(row, flush=True)
                        n += 1
                        if ui:
                            ui.add_sample(row)
            finally:
                try:
                    if ui:
                        ui.set_status(running=False, sampling_runtime=runtime.sampling_status(),
                                       cpu_backend=runtime.cpu_status(query_backend_status))
                finally:
                    try:
                        _stop_event_capture()
                    finally:
                        close_jsonl()

            if cancelled_before_workers:
                if ui and _prepared_web is None:
                    ui.stop()
                print("[=] 已在采样线程启动前停止，仅含 meta 的采集文件已安全关闭。")


        if ui:
            ui.set_status(phase="saving", running=False)
        runtime.raise_if_failed()

        try:
            samples_size = os.path.getsize(samples_file)
        except OSError:
            samples_size = None

        if events_sink and events_sink.count:
            print(f"[+] 目标事件已保存: {events_file}（{events_sink.count} 条）")
        elif runtime.monitor:
            print("[*] 本次未捕获到目标相关崩溃或日志事件")
        if events_sink and events_sink.diagnostic_count:
            print(f"[+] 崩溃/进程诊断日志已保存: {diagnostic_file}"
                  f"（{events_sink.diagnostic_count} 条）")

        # 收尾阶段导出，不占采样线程。CSV 先于 HTML，便于在 HTML 标注生成失败。
        export_result = finalize_capture_outputs(out_file, generate_csv=not args.no_csv)
        if (samples_size is not None and export_result is not None
                and all(artifact.status != "failed" for artifact in export_result.artifacts)):
            try:
                compress_closed_file(samples_file, expected_bytes=samples_size)
            except Exception as error:
                print(f"[!] 采样明细压缩失败: {error}", flush=True)
        if ui and export_result is not None:
            ui.set_status(report_exports=export_result.to_dict())
        print(f"[=] 采集结束，共 {n} 个采样点。已保存: {out_file}")

    outcome = CaptureOutcome("complete", end_reason, samples=n)
    if ui:
        ui.set_status(running=False, capture_outcome=outcome.to_dict())
        if _prepared_web is not None:
            return outcome
        if session.shutdown_requested:
            # 看板"退出程序"：停止流程已走完（含 HTML 报告生成），直接结束进程
            print("[*] 已收到看板退出请求，程序退出。")
            ui.stop()
            return outcome
        print(f"[*] Web 看板仍在运行（可查看刚采集的数据与历史报告）:")
        print(f"[*]   实时看板/历史: http://localhost:{ui.port}")
        print(f"[*]   历史报告页: http://localhost:{ui.port}/report.html")
        print(f"[*] 再次按 Ctrl+C 退出")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass

    return outcome
