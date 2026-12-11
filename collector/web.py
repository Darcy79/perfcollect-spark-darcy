# -*- coding: utf-8 -*-
"""自研 PerfCollect — Web 看板服务端（纯 Python 标准库，本地运行不传云端）

与 main.py 集成：main.py 传入 --web 后，采集循环每采一点调用
web.add_sample(row)，页面通过轮询 /api/latest 实时刷新。

端点：
    GET /                    实时看板页
    GET /report.html         历史报告页
    GET /assets/*            静态文件（echarts.min.js / app.js / report.js / style.css）
    GET /api/status          采集状态 {running, device, pid, run_id, outdir, ...}
    GET /api/latest          最近采样点（环形缓冲，最多 600 点）
    GET /api/runs            output 目录历史 jsonl 列表（行数按 mtime/size 缓存）
    GET /api/report?name=xx  指定历史报告完整数据（JSON 数组，按 mtime 缓存）
    GET /api/zip?name=xx     下载单份报告的同主干产物 ZIP
    GET /api/events?name=xx  logcat 事件标注列表
    GET /api/annotations?name=xx  性能区间备注列表
    POST /api/stop           停止采集（复用首次 Ctrl+C 的完整停止路径）
    POST /api/shutdown       彻底退出程序（停止采集 + 结束进程）
    POST /api/switch-target  热切换被测应用
    POST /api/rename         记录备注/重命名
    POST /api/report-favorite  设置单份历史报告的本机收藏状态
    POST /api/open-folder    在本机文件管理器打开报告目录
    POST /api/annotations    新增/删除性能区间备注
"""

from pathlib import Path
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

from workspace_targets import DirectApplicationTargets
from capture_storage import DETAILS_DIRECTORY, DETAIL_SUFFIXES, existing_sample_detail, report_detail_path, report_partition
from timeline_annotations import AnnotationStore
from prepared_downloads import DownloadBusy, PreparedDownloads
from report_zip import REPORT_ARTIFACT_SUFFIXES, build_report_zip
from run_lock import is_run_active
from report_view import enhance_served_report
from frame_tails import FrameTails
from network_traffic import AndroidNetworkTotals, android_network_chart_rows
from sample_diagnostics import load_diagnostics

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web")
RING_SIZE = 600  # 默认2Hz报告保留约5分钟；只影响实时缓存
_REPORT_STAMP = re.compile(r"(?:^|_)(\d{8}_\d{6})\.jsonl$")
_DIR_STAMP = re.compile(r"(?:^|_)(\d{8}_\d{6})$")
_WINDOWS_RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", re.I)
_FAVORITE_SUFFIX = ".favorite"



def _is_report_sidecar(name):
    normalized = str(name).replace('\\','/')
    return (normalized.endswith(('.events.jsonl','.samples.jsonl','.native.jsonl'))
            or normalized.endswith('/owned-raw/segments.jsonl')
            or '/ios-fps-native/' in '/' + normalized
            or '/' + DETAILS_DIRECTORY + '/' in '/' + normalized
            or '/ios-continuous/' in '/' + normalized
            or '/_preparation/' in '/' + normalized)


def open_report_folder(folder):
    """只将已校验的绝对目录路径交给系统文件管理器。"""
    if os.name == "nt":
        from windows_report_folder import open_in_foreground
        open_in_foreground(folder)
    else:
        command = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.run([command, folder], check=True, timeout=10)


def report_run_id(relative_name):
    """优先从 JSONL 文件名、再从所属目录解析可验证的采集时间戳。"""
    filename = os.path.basename(relative_name)
    match = _REPORT_STAMP.search(filename)
    if not match:
        for part in reversed(relative_name.replace("\\", "/").split("/")[:-1]):
            match = _DIR_STAMP.search(part)
            if match:
                break
    if not match:
        return None
    stamp = match.group(1)
    try:
        datetime.strptime(stamp, "%Y%m%d_%H%M%S")
    except ValueError:
        return None
    return stamp


def clean_run_label(raw):
    """空字符串表示取消改名；纯空白及 Windows 非法目录名明确拒绝。"""
    if raw == "":
        return ""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("名称不能只有空白")
    # 沿用旧 API 的混合非法字符清洗口径：如“ 场景/A\nB ”变“场景AB”。
    # 单纯的尾部空格/点则明确拒绝，避免 Windows 目录名被系统隐式折叠。
    if re.search(r"[\\/:*?\"<>|\r\n]", raw):
        raw = raw.strip()
    else:
        raw = raw.lstrip()
    if raw.endswith((" ", ".")):
        raise ValueError("名称不能以空格或点结尾")
    label = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", "", raw)[:100]
    if not label.strip() or label.endswith((" ", ".")):
        raise ValueError("名称无效")
    if _WINDOWS_RESERVED.match(label):
        raise ValueError("不能使用 Windows 保留名称")
    return label


class ExclusiveThreadingHTTPServer(ThreadingHTTPServer):
    """Windows 下独占监听端口，禁止 SO_REUSEADDR 造成多个看板静默双绑。"""

    # POSIX 保留快速重启能力；Windows 使用 SO_EXCLUSIVEADDRUSE 保证唯一监听者。
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(
                socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def open_browser_when_ready(port, path="/", timeout=5.0, opener=None):
    """后台等待本地 HTTP 服务实际响应后，再打开对应页面。"""
    import urllib.error
    import urllib.request
    import webbrowser

    page_url = f"http://127.0.0.1:{port}{path}"
    health_url = f"http://127.0.0.1:{port}/api/status"
    opener = opener or webbrowser.open

    def _wait_and_open():
        print("[+] 正在检查本地看板连接…", flush=True)
        local_http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        deadline = time.monotonic() + max(0.1, float(timeout))
        while time.monotonic() < deadline:
            try:
                with local_http.open(health_url, timeout=0.25) as response:
                    if response.status == 200:
                        break
            except (OSError, urllib.error.URLError):
                time.sleep(0.05)
        else:
            print(f"[!] 看板服务就绪检查超时，仍尝试打开: {page_url}", flush=True)
        try:
            print(f"[+] 请求默认浏览器打开：{page_url}", flush=True)
            if opener(page_url) is False:
                print(f"[!] 浏览器未确认打开看板，请手动访问：{page_url}", flush=True)
        except Exception as exc:
            print(f"[!] 无法自动打开浏览器: {exc}；请手动访问：{page_url}", flush=True)

    thread = threading.Thread(
        target=_wait_and_open, daemon=True, name="open-browser")
    thread.start()
    return thread

_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


def same_origin_ok(host_header, origin_header):
    """POST 端点同源校验（v61 安全加固，纯函数便于单测）。

    背景：看板只绑 127.0.0.1，但浏览器内任意网页都能用 no-cors 方式 POST
    /api/stop、/api/shutdown、/api/switch-target（后者会写本机 config.local.json），
    一场 1 小时采集可被静默炸掉；DNS rebinding 还能让"看起来同源"的请求
    打到本机服务。防护策略（本地工具，不做认证）：
      - Host 头必须是回环地址（含 IPv6 [::1]），否则拒绝；
      - 带 Origin 的请求（浏览器发起）其 host 也必须是回环；跨站 Origin 拒绝；
      - 无 Origin（curl / 脚本 / 同源表单导航等非浏览器调用）放行。
    """
    host_raw = (host_header or "").strip().lower()
    if host_raw.startswith("["):            # IPv6 形如 [::1]:8080
        host = host_raw.split("]")[0].lstrip("[")
    else:
        host = host_raw.split(":")[0]
    if host and host not in _LOOPBACK_HOSTS:
        return False
    origin = (origin_header or "").strip()
    if not origin:
        return True
    try:
        ohost = (urlparse(origin).hostname or "").lower()
    except Exception:
        return False
    return ohost in _LOOPBACK_HOSTS


def trim_report_cache(cache, points, max_entries, max_points):
    """按"份数 + 采样点总数"双预算淘汰最久未使用的报告缓存（v62，纯函数便于单测）。

    背景：_report_cache 每条是完整 rows 列表（每点一个 dict，1 万点约 10~30MB）。
    原策略只按"份数 ≤ max_entries"淘汰，长测后连续打开多份长报告会把内存推到
    GB 级。这里追加"缓存内采样点总数 ≤ max_points"预算：两者任一超限即从 LRU
    端（last=False）淘汰；**至少保留 1 份**——正在看的那份即使单份超预算也不淘汰
    自己（否则会陷入"打开→立刻被淘汰→再解析"的死循环）。

    cache 条目前三项为 (mtime_ns, size, rows)，安卓图表可附带共用采样点的投影。返回淘汰后的采样点总数。
    """
    def _pts(entry):
        try:
            return len(entry[2] or [])
        except Exception:
            return 0

    while cache and (len(cache) > max_entries or
                     (points > max_points and len(cache) > 1)):
        _, evicted = cache.popitem(last=False)
        points -= _pts(evicted)
    return points


class WebServer:
    def __init__(self, port=8080, output_dir="output", switch_cb=None,
                 process_pattern="", target_queries=None):
        self.port = port
        self.process_pattern = process_pattern
        self.output_dir = os.path.abspath(output_dir)
        self.frame_tails = FrameTails()
        self.android_network = AndroidNetworkTotals()
        self.latest = []            # 环形缓冲
        self._seq = 0               # 采样序号：SSE 用它作增量游标（替代 count）
        self._series_epoch = uuid.uuid4().hex
        self._series_revision = 0
        self._series_generation = 0
        self._series_window = None
        self.status = {"running": False, "device": "", "pid": None,
                       "run_id": "", "report_name": "", "started_at": None,
                       "target": None, "process_pattern": "",
                       "outdir": os.path.abspath(output_dir)}
        self.platform_apps = None
        self.preparation = None     # persistent pre-capture workspace (optional)
        self._preparation_page_seen = False
        self.device_context = None
        self._abort_device_tasks = lambda: None
        self.switch_cb = switch_cb  # 采集器注入的热切换回调 apply_target(package, pattern)
        self._stop_cb = None        # 采集器注入的停止采集回调（复用 Ctrl+C 停止路径）
        self._shutdown_cb = None    # 采集器注入的彻底退出回调（停止采集 + 结束进程）
        self._shutdown_requested = False
        self._lock = threading.Lock()
        self._httpd = None
        self._thread = None
        # /api/runs 行数缓存：{rel: (mtime_ns, size, n, has_meta, platform, report_format)}，历史文件不可变，
        # 只对 (mtime,size) 变化的文件重算行数（2026-08-21，output 27MB 不再每次全读）；
        # has_meta 记录首行是否 meta 行（v41 起），组响应时 points = n - has_meta
        self._runs_lines = {}
        # runs 行数缓存互斥锁（2026-08-24）：/api/runs 每 5s 轮询 + 并发打开报告时，
        # _runs_lines 的读改写若交叉可能触发 "dictionary changed size during iteration"，
        # 该异常若不兜底会让 handler 线程崩溃 → 连接被重置 → 前端 Failed to fetch
        self._runs_lock = threading.Lock()
        self._rename_lock = threading.Lock()
        self._downloads = PreparedDownloads()
        # /api/report 解析缓存：OrderedDict{name: (mtime_ns, size, rows)}，历史 jsonl 不可变。
        # 用 LRU 淘汰（2026-08-25）：旧实现超上限整体 clear()，报告数 >50 时命中率断崖式
        # 归零（每次清空后所有报告都要重新全文解析）；改为只淘汰最久未使用的那条
        self._report_cache = OrderedDict()
        # report 缓存条数上限：超过则按 LRU 逐条淘汰最久未使用项（语义不变，仍是防膨胀）
        self._report_cache_max = 50
        # v62：采样点总数预算（长测内存防护）——每份缓存是完整 rows（每点一个 dict，
        # 1 万点约 10~30MB），仅按"份数 ≤50"淘汰时，长测后连开多份长报告可把内存
        # 推到 GB 级。追加点数预算后，份数与点数任一超限即从 LRU 端淘汰（至少留 1 份）。
        self._report_cache_points = 0
        self._report_cache_points_max = 50000
        # report 缓存互斥锁（2026-08-24）：ThreadingHTTPServer 下 /api/report 并发
        # 时缓存的 get/set/clear 可能交叉——GIL 只保证单条字节码原子，读改写序列
        # 不加锁仍可能读到不一致状态；加锁同时让同一报告的并发请求串行命中缓存，
        # 避免重复全文解析
        self._report_lock = threading.Lock()
        # ---- 启动向导（2026-09-11）----
        # Candidate caching and device queries are owned by the injected strategy.
        self._target_queries = target_queries
        self._direct_targets = DirectApplicationTargets()
        self._target_generation = 0
        self._probe_lock = threading.Lock()
        # 用户"开始采集"请求：/api/start 写入，main.py 用 take_start_request() 轮询取走
        self._start_req = None
        self.annotations = AnnotationStore(self.output_dir)

    def attach_device_services(self, *, context, targets, applications, abort, process_pattern=""):
        """Bind an adapter-owned service bundle; the platform never constructs it."""
        with self._lock:
            with self._probe_lock:
                self._retire_device_services()
                self.device_context = context
                self._target_queries = targets
                self.platform_apps = applications
                self._abort_device_tasks = abort
                self.process_pattern = process_pattern
                self._target_generation += 1

    def detach_device_services(self):
        """Retire adapter work while retaining recorded data and history state."""
        with self._lock:
            with self._probe_lock:
                self._retire_device_services()

    def _retire_device_services(self):
        # Caller holds both state and probe locks.
        self._abort_device_tasks()
        if self._target_queries is not None:
            self._target_queries.invalidate()
        self._abort_device_tasks = lambda: None
        self._target_queries = None
        self.device_context = None
        self.platform_apps = None
        self.process_pattern = ''
        self._target_generation += 1
        self._start_req = None

    @property
    def target_queries(self):
        return self._target_queries if self._target_queries is not None else self._direct_targets

    # ---------------- 采集器调用 ----------------
    def add_sample(self, row):
        with self._lock:
            self._seq += 1
            row["_seq"] = self._seq
            self.latest.append(row)
            self.frame_tails.add(row.get("frame_intervals_ns"), row.get("target"))
            self.status["android_frame_tails"] = self.frame_tails.summary()
            self.android_network.add(row)
            self.status["android_network_totals"] = self.android_network.bytes.copy()
            # Android short-window counts are already disjoint report windows.
            # Keep their totals outside the bounded drawing ring.
            summary = row.get('fps_window_summary') or {}
            count, total = summary.get('jank_count'), summary.get('jank_total')
            if (type(count) in (int, float) and type(total) in (int, float)
                    and 0 <= count <= total and total > 0 and total < float('inf')):
                previous = self.status.get('android_session_jank') or {'count': 0, 'total': 0}
                self.status['android_session_jank'] = {
                    'count': previous['count'] + count, 'total': previous['total'] + total}
            if len(self.latest) > RING_SIZE:
                self.latest = self.latest[-RING_SIZE:]

    def set_status(self, *, _series_window=None, **kw):
        with self._lock:
            if kw.get('phase') == 'initializing':
                self.android_network = AndroidNetworkTotals()
                self.status.pop("android_network_totals", None)
            identity_changed = any(key in kw and kw[key] != self.status.get(key)
                                   for key in ('platform', 'capture_format', 'run_id', 'report_name'))
            if identity_changed or 'platform_series' in kw:
                self._series_revision += 1
                if identity_changed or _series_window is None:
                    self._series_generation = self._series_revision
                self._series_window = _series_window
            self.status.update(kw)

    def set_pending_target(self, package, process_pattern=""):
        """Update pending target and invalidate previous candidate selections."""
        pattern = process_pattern or ""
        with self._lock:
            with self._probe_lock:
                self.process_pattern = pattern
                self._target_generation += 1
                self.target_queries.invalidate()
            self.status.update(target=package, process_pattern=pattern)

    # ---------------- 启动向导（2026-09-11）----------------
    # 设计：探测只读、不写任何采集数据；用户在看板上选定进程后 /api/start 记录请求，
    # main.py 轮询 take_start_request() 取走后**才开始创建 jsonl 并采样**——避免"先采
    # 了错进程再切"造成脏数据（2026-09-11 真机事故：采到 appbrand0 而非游戏的 appbrand1）。
    def _target_snapshot(self):
        # Caller holds _lock; target changes use the same lock ordering.
        with self._probe_lock:
            return self._target_generation, (self.device_context, self.process_pattern, self.status.get("target"))

    def probe_candidates(self, force=False):
        with self._lock:
            generation, context = self._target_snapshot()
            strategy = self.target_queries
        result = strategy.probe(context, force=force)
        if result.get('direct') and isinstance(self.status.get('platform_capture_notice'),str):
            result = dict(result)
            result['presentation'] = {**result.get('presentation',{}), 'notice':self.status['platform_capture_notice']}
            plan=self.status.get('platform_default_capture_window') or {}
            result['capture_rounds'] = plan.get('rounds')
            result['capture_start_label'] = plan.get('start_label')
        with self._lock:
            if self._target_snapshot() != (generation, context):
                return {"ok": False, "error": "目标或设备已切换，请重新探测。", "candidates": []}
        return result

    def request_start(self, pid=None, selection_id=None, hosted_scene=None, capture_route=None, capture_profile=None, capture_options=None):
        """Resolve via the target policy, then atomically claim the workspace state."""
        with self._lock:
            if getattr(self, '_candidate_observing', False):
                return False, '正在读取候选CPU/内存，请等待完成。'
            if capture_profile is not None:
                profiles=self.status.get('platform_capture_profiles') or []
                if (self.status.get('capture_format') != 'perfcollect-platform-v1' or
                        self.status.get('platform_capture_profiles_platform') != self.status.get('platform') or
                        capture_profile not in {p['id'] for p in profiles} or
                        self.status.get('phase') != 'waiting' or capture_route is not None or
                        (selection_id is not None and not any(p.get('id')==capture_profile and p.get('process_selection') is True for p in profiles))):
                    return False, '当前准备状态不支持此采集方案。'
            if capture_options is not None:
                advertised=next((p for p in profiles if p['id']==capture_profile),{}) if capture_profile is not None else {}
                allowed={p['id'] for p in advertised.get('options',[])}
                if (capture_profile is None or not isinstance(capture_options,dict) or
                        set(capture_options)-allowed or any(type(v) is not bool for v in capture_options.values())):
                    return False, '当前采集方案不支持这些选项。'
                capture_options=dict(capture_options)
            if capture_route is not None and (capture_route != 'finite_stream_probe' or self.status.get('supports_stream_probe') is not True):
                return False, '当前后端不支持此逐样本验证入口。'
            if hosted_scene is not None:
                if (self.status.get('capture_format') != 'perfcollect-platform-v1' or
                        (self.status.get('supports_hosted_scene') is not True and not
                         (selection_id is not None and self.status.get('supports_selected_process_scene') is True))):
                    return False, '当前采集入口不支持宿主场景绑定。'
                if not isinstance(hosted_scene, str) or not hosted_scene.strip() or len(hosted_scene.encode('utf-8')) > 256 or any(ord(c) < 32 for c in hosted_scene):
                    return False, '请填写小程序场景备注（最多256字节，不含控制字符）。'
            if self.preparation and (self.status.get("phase") != "waiting" or self._start_req is not None):
                return False, "请完成设备和目标准备；采集中或保存时不能重复开始。"
            generation, context = self._target_snapshot()
            strategy = self.target_queries
        if selection_id is not None:
            selector = getattr(strategy, 'select_token', None)
            if selector is None:
                return False, '当前目标策略不支持候选选择标识。'
            selected, error = selector(context, selection_id)
        else:
            selected, error = strategy.select(context, pid)
        if error:
            return False, error
        if (hosted_scene is not None and self.status.get('supports_hosted_scene') is not True
                and selected.get('selected_process') is None):
            return False, '场景备注需要有效的候选进程选择。'
        with self._lock:
            current_generation, current_context = self._target_snapshot()
            if current_generation != generation or current_context != context:
                return False, "目标或设备已切换，请重新选择。"
            if self.preparation and (self.status.get("phase") != "waiting" or self._start_req is not None):
                return False, "已有开始请求，请稍候。"
            if getattr(self, '_candidate_observing', False):
                return False, '正在读取候选CPU/内存，请等待完成。'
            if self.preparation:
                self.status["phase"] = "starting"
                self.status.pop("start_validation_error", None)
            self._start_req = {**selected, "ts": time.time()}
            if capture_profile is not None:
                self._start_req['capture_profile'] = capture_profile
            if capture_options is not None:
                self._start_req['capture_options'] = capture_options
            if capture_route is not None:
                self._start_req['capture_route'] = capture_route
            if hosted_scene is not None:
                self._start_req['hosted_scene'] = hosted_scene
        return True, None

    def observe_candidate(self, selection_id):
        with self._lock:
            if self.status.get('phase') != 'waiting':
                return {'ok': False, 'error': '仅准备阶段可读取候选CPU/内存。'}
            generation, context = self._target_snapshot()
            strategy = self.target_queries
            if getattr(self, '_candidate_observing', False):
                return {'ok': False, 'error': '正在读取候选，请等待完成。'}
            self._candidate_observing = True
        try:
            observe = getattr(strategy, 'observe_token', None)
            if observe is None:
                return {'ok': False, 'error': '当前后端不支持候选观测。'}
            result = observe(context, selection_id)
            with self._lock:
                if self._target_snapshot() != (generation, context) or self.status.get('phase') != 'waiting':
                    return {'ok': False, 'error': '目标或设备已切换，本次观测不再显示。'}
            return result
        finally:
            with self._lock:
                self._candidate_observing = False

    def take_start_request(self):
        """取走"开始采集"请求（main.py 轮询用）；无请求返回 None。"""
        with self._lock:
            req, self._start_req = self._start_req, None
            return req

    def set_switch_callback(self, cb):
        """注入热切换回调（main.py 传入 apply_target）。"""
        with self._lock:
            self.switch_cb = cb

    def set_stop_callback(self, cb):
        """注入停止采集回调（main.py 传入，复用首次 Ctrl+C 的完整停止路径）。"""
        with self._lock:
            self._stop_cb = cb

    def set_shutdown_callback(self, cb):
        """注入彻底退出回调（停止采集 + 结束进程）。"""
        with self._lock:
            self._shutdown_cb = cb
            requested = self._shutdown_requested
        if requested and cb:
            cb()

    def request_shutdown(self):
        """Latch exit across preparation/capture callback replacement."""
        with self._lock:
            self._shutdown_requested = True
            cb = self._shutdown_cb
        if cb:
            cb()

    def abort_label_resolve(self):
        """请求中止后台 label 解析（停止采集时调用，避免解析线程空转）。"""
        self._abort_device_tasks()

    def clear_latest(self):
        """清空实时缓冲（切换被测目标后新目标从零开始显示）。"""
        with self._lock:
            self.latest = []
            self.status.pop('android_session_jank', None)
            self.android_network.previous = None
            self.frame_tails = FrameTails()
            self.status.pop('android_frame_tails', None)

    def list_device_apps(self, force=False):
        provider = self.platform_apps
        if provider is None:
            return {"ok": False, "apps": [], "error": "请先在页面连接手机并选择采集方式"}
        try:
            return provider(force)
        except Exception as exc:
            return {"ok": False, "apps": [], "error": str(exc)}

    # ---------------- HTTP 服务 ----------------
    def start(self):
        handler = self._make_handler()
        self._httpd = ExclusiveThreadingHTTPServer(("127.0.0.1", self.port), handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self._httpd.server_address[1]

    def stop(self):
        # 先原子地摘除当前实例，使重复 stop() 成为无害操作；
        # shutdown() 之后还必须 server_close() 才会真正释放监听 socket。
        with self._lock:
            httpd = self._httpd
            thread = self._thread
            downloads = self._downloads
            if httpd is not None:
                self._downloads = PreparedDownloads()
            self._httpd = None
            self._thread = None
        if httpd is None:
            return
        downloads.close()
        httpd.shutdown()
        httpd.server_close()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2)

    def _make_handler(self):
        server = self
        downloads = self._downloads

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):  # 静默访问日志
                pass

            def _send(self, code, body, ctype="application/json; charset=utf-8"):
                data = body if isinstance(body, bytes) else body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def _send_file(self, path, ctype):
                try:
                    with open(path, "rb") as f:
                        data = f.read()
                except OSError:
                    self._send(404, "not found", "text/plain; charset=utf-8")
                    return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                # 不缓存：HTML/JS/CSS 每次从本地读最新版本，避免浏览器用旧文件
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def _send_json_api(self, payload_fn):
                """JSON API 端点统一兜底（2026-08-24）。

                ThreadingHTTPServer 下 handler 线程内任何未捕获异常都会冒泡到
                socketserver，导致当前连接被直接重置——浏览器 fetch 收到的是
                `TypeError: Failed to fetch`，用户误以为数据损坏。这里把异常收敛为
                200 + {"error": ...}（与既有 /api 错误契约一致），保证线程不崩、
                前端能拿到可读错误。客户端主动断开（BrokenPipe/ConnectionReset）
                属正常，原样抛给上层默认处理。
                """
                try:
                    payload = payload_fn()
                    self._send(200, payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False))
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    raise
                except Exception as e:
                    try:
                        self._send(200, json.dumps(
                            {"error": f"internal error: {e}"}, ensure_ascii=False))
                    except Exception:
                        pass  # 响应头/正文可能已部分发出，无法补救，仅保证不崩线程

            def do_GET(self):
                parsed = urlparse(self.path)
                path = parsed.path

                if path == "/":
                    self._send_file(os.path.join(WEB_DIR, "index.html"), "text/html; charset=utf-8")
                elif path == "/report.html":
                    self._send_file(os.path.join(WEB_DIR, "report.html"), "text/html; charset=utf-8")
                elif path.startswith("/assets/"):
                    # 防路径穿越：只允许 assets 目录内的文件
                    name = os.path.basename(parsed.path)
                    fp = os.path.join(WEB_DIR, "assets", name)
                    ctype = "application/javascript; charset=utf-8" if name.endswith(".js") else \
                            "text/css; charset=utf-8" if name.endswith(".css") else \
                            "application/octet-stream"
                    self._send_file(fp, ctype)
                elif path == "/api/status":
                    query = parse_qs(parsed.query, keep_blank_values=True)
                    metric = query.get('live_metric')
                    with server._lock:
                        status = dict(server.status)
                        if (metric is None and status.get('report_name')
                                and status.get('capture_format') == 'perfcollect-platform-v1'
                                and isinstance(status.get('platform_series'), list)):
                            if 'series_since' in query and server._series_window is not None:
                                del status['platform_series']
                                status.update(server._series_window.response(
                                    server._series_generation, query['series_since'][0]))
                            elif 'series_cursor' in query:
                                cursor = f'{server._series_epoch}.{server._series_revision}'
                                status['platform_series_cursor'] = cursor
                                if query['series_cursor'] == [cursor]:
                                    del status['platform_series']
                    if metric is not None:
                        key = metric[0]
                        # Registered cross-platform cards now exceed 16 keys.
                        # Keep the response bounded without dropping later cards.
                        selected = list(dict.fromkeys(metric))[:64]
                        status['platform_series'] = [
                            {'time': p['time'], 'values': {k: p['values'].get(k) for k in selected
                                if p.get('observation_mode') != 'metric_update' or k in p['values']},
                             **{k:p[k] for k in ('observation_mode','observation_source','round_gap','fps_reason','interval_reason','instance') if k in p},
                             **({'weights':{k:v for k,v in p['weights'].items() if k in selected}} if 'weights' in p else {})}
                            for p in status.get('platform_series', [])]
                        status['platform_series_metric'] = key
                        status['platform_series_metrics'] = selected
                    self._send(200, json.dumps(status, ensure_ascii=False))
                elif path == "/api/target":
                    # 当前被测目标（供看板下拉回显）
                    with server._lock:
                        self._send(200, json.dumps({
                            "running": server.status.get("running", False),
                            "package": server.status.get("target"),
                            "process_pattern": server.status.get("process_pattern", ""),
                            "device": server.status.get("device", ""),
                        }, ensure_ascii=False))
                elif path == "/api/preparation":
                    payload = server.preparation.snapshot() if server.preparation else {"available": False}
                    self._send(200, json.dumps(payload, ensure_ascii=False))
                    with server._lock:
                        first_request = not server._preparation_page_seen
                        server._preparation_page_seen = True
                    if first_request:
                        print("[+] 准备页已连接工作台。", flush=True)
                elif path == "/api/device-apps":
                    # 列出手机已装第三方应用（测 APK 时下拉直接点选，无需敲命令）
                    # ?force=1 绕过 60s 包列表缓存强制重新扫描（刷新按钮用）
                    qs = parse_qs(parsed.query)
                    force = (qs.get("force") or [""])[0] == "1"
                    self._send(200, json.dumps(server.list_device_apps(force), ensure_ascii=False))
                elif path == "/api/latest":
                    with server._lock:
                        self._send(200, json.dumps(server.latest, ensure_ascii=False))
                elif path == "/favicon.ico":
                    # 浏览器自动请求网站图标：返回一个内联 SVG，避免 404 噪音
                    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                           '<rect width="32" height="32" rx="6" fill="#4fc3f7"/>'
                           '<text x="16" y="23" font-size="18" text-anchor="middle" '
                           'fill="#fff" font-family="Arial">P</text></svg>')
                    self._send(200, svg, "image/svg+xml")
                elif path == "/api/stream":
                    # SSE 实时推送：采集到新样本即推，毫秒级响应（二期增强 2026-08-14）
                    self._sse(server)
                elif path == "/api/candidates":
                    # 启动向导（2026-09-11）：列出候选进程 + 推荐（只读探测，不写采集数据）
                    qs = parse_qs(parsed.query)
                    force = (qs.get("force") or [""])[0] in ("1", "true")
                    self._send_json_api(lambda: server.probe_candidates(force=force))
                elif path == "/api/runs":
                    # 统一兜底：内部异常 → 200+{"error"}，不让线程崩溃重置连接
                    self._send_json_api(self._list_runs)
                elif path == "/api/report":
                    qs = parse_qs(parsed.query)
                    name = (qs.get("name") or [""])[0]
                    chart_view = qs.get('view') == ['charts']
                    if chart_view and qs.get('compact') == ['1']:
                        chart_view = 'compact'
                    self._send_json_api(lambda: self._load_report(name, chart_view=chart_view))
                elif path == "/api/report-evidence":
                    qs = parse_qs(parsed.query)
                    rows = self._load_report((qs.get('name') or [''])[0])
                    result = rows[0].get('evidence_status', {}) if isinstance(rows, list) and rows else rows
                    self._send(200, json.dumps(result, ensure_ascii=False))
                elif path in ("/api/platform-html", "/api/platform-csv"):
                    qs = parse_qs(parsed.query)
                    rows = self._load_report((qs.get('name') or [''])[0])
                    if not isinstance(rows, list):
                        self._send(400, json.dumps(rows, ensure_ascii=False))
                    else:
                        from platform_export import render_platform_html, render_platform_csv
                        try:
                            html = render_platform_csv(rows) if path.endswith('-csv') else render_platform_html(rows)
                        except ValueError as error:
                            self._send(400, json.dumps({'error': str(error)}, ensure_ascii=False))
                        else:
                            self._send(200, html, 'text/csv; charset=utf-8' if path.endswith('-csv') else 'text/html; charset=utf-8')
                elif path == "/api/sample-detail":
                    qs = parse_qs(parsed.query)
                    name = (qs.get("name") or [""])[0]
                    self._send_json_api(lambda: self._load_sample_detail(name))
                elif path == "/api/events":
                    # logcat 事件标注（模式1：与报告同目录的 perfcollect_xxx.events.jsonl）
                    qs = parse_qs(parsed.query)
                    name = (qs.get("name") or [""])[0]
                    self._send_json_api(lambda: self._load_events(name))
                elif path == "/api/annotations":
                    qs = parse_qs(parsed.query)
                    name = (qs.get("name") or [""])[0]
                    self._send_json_api(lambda: server.annotations.load(name))
                elif path == "/api/raw":
                    # UI优化 4.1：伺服 output 下采集结束时自动生成的自包含 HTML 报告
                    # （只读，防穿越校验与 _load_report 同口径），供列表"📄 打开报告"新窗口分享
                    qs = parse_qs(parsed.query)
                    name = (qs.get("name") or [""])[0]
                    self._send_raw(name)
                elif path == "/api/zip":
                    qs = parse_qs(parsed.query)
                    name = (qs.get("name") or [""])[0]
                    if "token" in qs:
                        self._send_prepared_zip(qs["token"][0])
                    else:
                        self._send_report_zip(name)
                else:
                    self._send(404, json.dumps({"error": "not found"}))

            def do_POST(self):
                """看板本机 POST 操作入口。

                /api/rename?name=xxx.jsonl&newname=场景备注
                    时间戳报告修改目录名；旧格式仍使用备注旁车。空名称还原目录。
                /api/open-folder?name=xxx.jsonl
                    打开报告所在目录，不修改报告文件。
                /api/switch-target?package=xx&process_pattern=yy
                    看板下拉切换被测应用：调用采集器 apply_target 热切换目标。
                """
                # v61（安全加固）：拒绝跨站 / 非回环 Host 的 POST——策略与理由见
                # same_origin_ok() 注释。get 类端点均为只读且受浏览器同源策略保护，
                # 仅对破坏性 POST 收紧。
                if not same_origin_ok(self.headers.get("Host"), self.headers.get("Origin")):
                    self._send(403, json.dumps(
                        {"error": "forbidden: cross-origin request rejected"},
                        ensure_ascii=False))
                    return
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                if parsed.path == "/api/platform":
                    ok, error = server.preparation.set_platform((qs.get("platform") or [""])[0]) if server.preparation else (False, "未启用工作台")
                    self._send(200, json.dumps({"ok": ok, "error": error}, ensure_ascii=False))
                elif parsed.path == "/api/prepare-device":
                    if server.preparation:
                        ok, error = server.preparation.choose(
                            (qs.get("serial") or [""])[0], (qs.get("wireless") or [""])[0] == "1",
                            (qs.get("identity") or [None])[0],
                            (qs.get("platform") or [None])[0])
                    else:
                        ok, error = False, "此入口没有启用设备准备，请使用普通采集入口。"
                    self._send(200, json.dumps({"ok": ok, "error": error}, ensure_ascii=False))
                elif parsed.path == "/api/candidate-observation":
                    result = server.observe_candidate((qs.get('selection_id') or [''])[0])
                    self._send(200, json.dumps(result, ensure_ascii=False))
                elif parsed.path == "/api/start":
                    # 启动向导（2026-09-11）：用户选定进程后请求开始采集；
                    # main.py 轮询 take_start_request() 取走 → 创建 jsonl 并启动采样。
                    qs2 = parse_qs(parsed.query, keep_blank_values=True)
                    try:
                        capture_options=json.loads(qs2['capture_options'][0]) if 'capture_options' in qs2 else None
                        options_invalid='capture_options' in qs2 and (len(qs2['capture_options'])!=1 or not isinstance(capture_options,dict))
                    except (ValueError,TypeError):
                        capture_options=None
                        options_invalid=True
                    if options_invalid:
                        ok, err = False, '采集选项格式无效。'
                    elif 'pid' in qs2 and 'selection_id' in qs2:
                        ok, err = False, '不能同时指定PID和候选选择标识。'
                    else:
                        ok, err = server.request_start((qs2.get("pid") or [""])[0],
                                                      (qs2.get('selection_id') or [None])[0],
                                                      (qs2.get('hosted_scene') or [None])[0],
                                                      (qs2.get('capture_route') or [None])[0],
                                                      (qs2.get('capture_profile') or [None])[0],capture_options)
                    self._send(200, json.dumps(
                        {"ok": ok, "error": None if ok else err,
                         "message": "已开始采集" if ok else None},
                        ensure_ascii=False))
                elif parsed.path == "/api/prepare-zip":
                    self._send_report_zip((qs.get("name") or [""])[0], prepare=True)
                elif parsed.path == "/api/report-favorite":
                    status, result = self._set_report_favorite()
                    self._send(status, json.dumps(result, ensure_ascii=False))
                elif parsed.path == "/api/delete-report":
                    name = (qs.get("name") or [""])[0]
                    with server._rename_lock:
                        status, result = self._delete_run(name)
                    self._send(status, json.dumps(result, ensure_ascii=False))
                elif parsed.path == "/api/rename":
                    name = (qs.get("name") or [""])[0]
                    newname = (qs.get("newname") or [""])[0]
                    status, result = self._rename_run(name, newname)
                    self._send(status, json.dumps(result, ensure_ascii=False))
                elif parsed.path == "/api/open-folder":
                    name = (qs.get("name") or [""])[0]
                    self._open_report_folder(name)
                elif parsed.path == "/api/annotations":
                    name = (qs.get("name") or [""])[0]
                    action = (qs.get("action") or ["create"])[0]
                    try:
                        if action == "pin":
                            item, items = server.annotations.pin(
                                name, (qs.get("at_ms") or [""])[0])
                            payload = {"ok": True, "annotation": item,
                                       "annotations": items}
                        elif action == "rename":
                            item, items = server.annotations.rename(
                                name, (qs.get("id") or [""])[0],
                                (qs.get("text") or [""])[0])
                            payload = {"ok": True, "annotation": item,
                                       "annotations": items}
                        elif action == "delete":
                            server.annotations.delete(
                                name, (qs.get("id") or [""])[0])
                            payload = {"ok": True}
                        else:
                            item = server.annotations.create(
                                name,
                                (qs.get("start_ms") or [""])[0],
                                (qs.get("end_ms") or [""])[0],
                                (qs.get("text") or [""])[0],
                                (qs.get("color") or [""])[0],
                            )
                            payload = {"ok": True, "annotation": item}
                    except Exception as e:
                        payload = {"ok": False, "error": str(e)}
                    self._send(200, json.dumps(payload, ensure_ascii=False))
                elif parsed.path == "/api/switch-target":
                    if server.preparation and server.status.get("phase") not in ("waiting", "running"):
                        self._send(200, json.dumps({"ok": False, "error": "请等待设备准备或报告保存完成。"}, ensure_ascii=False))
                        return
                    package = (qs.get("package") or [""])[0].strip()
                    pattern = (qs.get("process_pattern") or [""])[0].strip()
                    ok, msg = self._switch_target(package, pattern)
                    self._send(200, json.dumps({
                        "ok": ok, "message": msg if ok else None,
                        "error": msg if not ok else None,
                    }, ensure_ascii=False))
                elif parsed.path == "/api/stop":
                    # 看板"停止采集"按钮：复用首次 Ctrl+C 的完整停止路径
                    # （退采样循环 → 停 logcat → 生成 HTML 报告 → running=False）
                    cb = server._stop_cb
                    if cb:
                        try:
                            cb()
                            self._send(200, json.dumps(
                                {"ok": True, "message": "停止采集请求已发出"},
                                ensure_ascii=False))
                        except Exception as e:
                            self._send(200, json.dumps(
                                {"ok": False, "error": str(e)}, ensure_ascii=False))
                    else:
                        self._send(200, json.dumps(
                            {"ok": False, "error": "未运行采集器"},
                            ensure_ascii=False))
                elif parsed.path == "/api/shutdown":
                    # 看板彻底退出：停止采集 + 结束进程（停止流程走完后程序自然退出）
                    cb = server._shutdown_cb
                    if cb:
                        try:
                            server.request_shutdown()
                            self._send(200, json.dumps(
                                {"ok": True, "message": "程序即将退出"},
                                ensure_ascii=False))
                        except Exception as e:
                            self._send(200, json.dumps(
                                {"ok": False, "error": str(e)}, ensure_ascii=False))
                    else:
                        self._send(200, json.dumps(
                            {"ok": False, "error": "未运行采集器"},
                            ensure_ascii=False))
                else:
                    self._send(404, json.dumps({"error": "not found"}))

            def _sse(self, server):
                """SSE 流：增量推送新采样点；无新数据发 keepalive 心跳保持连接。"""
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()
                batch_mode = "batch=1" in self.path.split("?", 1)[-1].split("&")
                last_seq = -1
                try:
                    while True:
                        with server._lock:
                            latest = list(server.latest)
                        # 用 _seq 游标推增量：实时缓冲满 RING_SIZE 裁剪后 count 恒为 RING_SIZE，
                        # 按 count 判断会永久停发（2026-08-21 实时看板 299s 冻结修复）
                        new = [r for r in latest if r.get("_seq", 0) > last_seq]
                        if new:
                            max_seq = last_seq
                            if batch_mode:
                                payload = json.dumps({"rows": new}, ensure_ascii=False)
                                self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                                max_seq = max(row.get("_seq", 0) for row in new)
                            else:
                                for row in new:
                                    payload = json.dumps(row, ensure_ascii=False)
                                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                                    if row.get("_seq", 0) > max_seq:
                                        max_seq = row.get("_seq", 0)
                            last_seq = max_seq
                        else:
                            self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        time.sleep(0.5 if batch_mode else 0.2)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass  # 客户端断开，正常结束
                finally:
                    self.close_connection = True

            # ---------------- 内部 ----------------
            def _switch_target(self, package, pattern):
                """调用采集器注入的 apply_target 回调执行热切换。"""
                if not package:
                    return False, "包名为空"
                if not re.match(r"^[A-Za-z0-9._:]+$", package):
                    return False, "包名不合法（仅允许字母、数字、点、下划线、冒号）"
                if not server.switch_cb:
                    return False, "未运行采集器，无法切换目标（请用 PerfCollect.exe 启动后再切换）"
                with server._lock:
                    capabilities = server.status.get('target_capabilities')
                    phase = server.status.get('phase')
                if capabilities is not None:
                    if phase == 'running' and not capabilities.get('hot_switch', False):
                        return False, '当前平台不支持采集中切换目标，请先停止采集。'
                    if pattern and 'process' not in capabilities.get('target_modes', []):
                        return False, '当前平台不支持进程模式目标。'
                try:
                    ok, msg = server.switch_cb(package, pattern)
                    return ok, msg
                except Exception as e:
                    return False, f"切换失败: {e}"

            def _set_report_favorite(self):
                try:
                    length = int(self.headers.get("Content-Length", 0))
                    if not 0 < length <= 8192:
                        raise ValueError()
                    payload = json.loads(self.rfile.read(length))
                    if not isinstance(payload, dict):
                        raise ValueError()
                    name, favorite = payload.get("file"), payload.get("favorite")
                    if (not isinstance(name, str) or "\x00" in name or not name.endswith(".jsonl")
                            or _is_report_sidecar(name) or type(favorite) is not bool):
                        raise ValueError()
                except (ValueError, RecursionError):
                    return 400, {"ok": False, "error": "请选择报告并指定收藏状态"}
                with server._rename_lock:
                    code, resolved = self._report_path(name)
                    if code != 200:
                        return code, {"ok": False, "error": "报告路径无效或记录已不存在"}
                    report = Path(server.output_dir).resolve() / name
                    if report != Path(resolved) or not report.is_file():
                        return 400, {"ok": False, "error": "请选择历史报告"}
                    marker = Path(resolved + _FAVORITE_SUFFIX)
                    try:
                        if marker.is_symlink() or marker.is_dir():
                            return 409, {"ok": False, "error": "收藏标记路径无效"}
                        if favorite:
                            try:
                                marker.touch(exist_ok=False)
                            except FileExistsError:
                                pass  # Repeating the same selection is idempotent.
                        else:
                            marker.unlink(missing_ok=True)
                    except OSError:
                        return 409, {"ok": False, "error": "收藏状态保存失败，请检查目录权限"}
                return 200, {"ok": True, "favorite": favorite}

            def _delete_run(self, name):
                code, resolved = self._report_path(name)
                if code != 200:
                    return code, {"ok": False, "error": "报告路径无效或记录已不存在"}
                root = Path(server.output_dir).resolve()
                report = root / name
                if (report != Path(resolved) or report.suffix != ".jsonl"
                        or not report.is_file() or _is_report_sidecar(name)):
                    return 400, {"ok": False, "error": "请选择历史报告"}
                relative = report.relative_to(root).as_posix()
                stamp = report_run_id(relative)
                with server._lock:
                    state = server.status.copy()
                if ((state.get("running") or state.get("phase") == "saving")
                        and state.get("report_name", "") == relative
                        or stamp and is_run_active(root, stamp, report_partition(relative))):
                    return 409, {"ok": False, "error": "报告正在采集或保存"}
                folder = report.parent
                dedicated = (stamp and report.stem == "perfcollect_" + stamp
                             and (folder.name == stamp or folder.name.endswith("_" + stamp))
                             and (folder.parent == root or folder.parent.parent == root
                                  and folder.parent.name in ("android", "ios", "harmonyos")))
                try:
                    unique_session = dedicated and all(
                        p == report or _is_report_sidecar(p.name) for p in folder.glob("*.jsonl"))
                    artifacts = [report.with_suffix(s) for s in REPORT_ARTIFACT_SUFFIXES
                                 if s != ".jsonl"]
                    artifacts.append(report.with_suffix(".samples.jsonl.gz"))
                    artifacts.append(Path(str(report) + _FAVORITE_SUFFIX))
                    owned_dirs = []
                    if unique_session:
                        owned_dirs = [
                            p for p in folder.iterdir()
                            if p.name in (DETAILS_DIRECTORY, "ios-continuous", "ios-fps-native", "owned-raw")
                            or re.fullmatch(r"preparation-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", p.name)
                        ]
                    else:
                        artifacts.extend(folder / DETAILS_DIRECTORY / (report.stem + s)
                                         for s in DETAIL_SUFFIXES)
                    if any(p.resolve() != p for p in artifacts + owned_dirs):
                        return 400, {"ok": False, "error": "报告附属文件路径无效"}
                    # 主文件最后删除，附属文件被占用时记录仍可重新操作。
                    for directory in owned_dirs:
                        shutil.rmtree(directory)
                    for artifact in artifacts:
                        artifact.unlink(missing_ok=True)
                    report.unlink()
                    if unique_session and not any(folder.iterdir()):
                        folder.rmdir()
                except OSError:
                    return 409, {"ok": False, "error": "删除失败，请检查文件占用及目录权限"}
                return 200, {"ok": True}

            def _rename_run(self, name, newname):
                """有效时间戳报告移动目录；无时间戳的旧报告保留旁车改名。"""
                if (not name or not name.endswith(".jsonl")
                        or _is_report_sidecar(name) or len(name) > 1024):
                    return 400, {"ok": False, "error": "报告名称无效"}
                base = os.path.realpath(server.output_dir)
                fp = os.path.realpath(os.path.join(base, name))
                if not fp.startswith(base + os.sep):
                    return 400, {"ok": False, "error": "报告路径无效"}
                if not os.path.isfile(fp):
                    return 400, {"ok": False, "error": "报告文件不存在"}
                try:
                    remark = clean_run_label(newname)
                except ValueError as exc:
                    return 400, {"ok": False, "error": str(exc)}
                run_id = report_run_id(name)
                source_dir = os.path.dirname(fp)
                if not run_id or source_dir == base:
                    # 没有可恢复目录名的老文件（含 output 顶层散落文件）沿用旁车，
                    # 不迁移历史目录。空备注仅在用户主动提交时删除该份旁车。
                    try:
                        sidecar = fp + ".remark.txt"
                        if remark:
                            fd, temporary = tempfile.mkstemp(
                                prefix=".remark-", suffix=".tmp",
                                dir=os.path.dirname(sidecar))
                            try:
                                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                                    stream.write(remark)
                                os.replace(temporary, sidecar)
                            finally:
                                if os.path.exists(temporary):
                                    os.remove(temporary)
                        elif os.path.isfile(sidecar):
                            os.remove(sidecar)
                        return 200, {"ok": True, "error": None, "name": name, "remark": remark}
                    except OSError as exc:
                        return 500, {"ok": False, "error": f"改名失败: {exc}"}

                with server._rename_lock:
                    partition = report_partition(os.path.relpath(fp, base))
                    if is_run_active(base, run_id, partition):
                        return 409, {"ok": False, "error": "采集中，请停止后再改名"}
                    parent = os.path.realpath(os.path.dirname(source_dir))
                    if not parent.startswith(base + os.sep) and parent != base:
                        return 400, {"ok": False, "error": "报告目录路径无效"}
                    target_name = (remark + "_" if remark else "") + run_id
                    target_dir = os.path.join(parent, target_name)
                    if os.path.normcase(target_dir) != os.path.normcase(source_dir):
                        if os.path.lexists(target_dir):
                            if not remark:
                                return 409, {"ok": False, "error": "原始目录名已被占用"}
                            number = 2
                            while os.path.lexists(target_dir):
                                target_name = f"{remark}({number})_{run_id}"
                                target_dir = os.path.join(parent, target_name)
                                number += 1
                    else:
                        target_dir = source_dir
                    # 目录是唯一的事实来源。新报告不创建 remark.txt；旧旁车只在
                    # 用户显式取消改名后清除，防止旧备注在原始目录名下重新显示。
                    moved = target_dir != source_dir
                    try:
                        if moved:
                            os.rename(source_dir, target_dir)
                        if not remark:
                            sidecar = os.path.join(target_dir, os.path.basename(fp) + ".remark.txt")
                            if os.path.isfile(sidecar):
                                os.remove(sidecar)
                    except OSError as exc:
                        if moved and os.path.isdir(target_dir) and not os.path.exists(source_dir):
                            try:
                                os.rename(target_dir, source_dir)
                            except OSError:
                                pass
                        return 500, {"ok": False, "error": f"改名失败: {exc}"}
                    renamed = os.path.relpath(
                        os.path.join(target_dir, os.path.basename(fp)), base).replace("\\", "/")
                    shown = target_name[:-(len(run_id) + 1)] if target_name != run_id else ""
                    return 200, {"ok": True, "error": None, "name": renamed, "remark": shown}

            def _list_runs(self):
                """递归扫描 output 下所有 jsonl（含按时间命名的子文件夹），最新在前。

                行数按 (mtime_ns, size) 缓存（2026-08-21）：历史 jsonl 采集结束后不可变，
                只对变化的文件重算行数——此前每次请求全量 open 计数，output 积累
                37 文件 27MB 时 report.html 每 5s 轮询就要全读一遍 27MB。
                """
                base = os.path.realpath(server.output_dir)
                # 第一遍：收集文件集合与 stat（不读内容）
                files = []
                favorites = set()
                if os.path.isdir(base):
                    for root, directories, names in os.walk(base):
                        # Native segmented archives are sidecars, not reports;
                        # avoid walking thousands of raw files every history poll.
                        directories[:]=[name for name in directories if name not in ('ios-fps-native','ios-continuous','_preparation',DETAILS_DIRECTORY)]
                        for fn in names:
                            if fn.endswith(".jsonl" + _FAVORITE_SUFFIX):
                                primary = os.path.join(root, fn[:-len(_FAVORITE_SUFFIX)])
                                favorites.add(os.path.relpath(primary, base).replace("\\", "/"))
                                continue
                            # *.events.jsonl 是 logcat 事件旁车文件，不是独立
                            # 性能报告；列出它会让用户看到伪造的“2 个采样点”记录。
                            if (not fn.endswith(".jsonl")
                                    or _is_report_sidecar(os.path.join(root,fn))):
                                continue
                            fp = os.path.join(root, fn)
                            rel = os.path.relpath(fp, base).replace("\\", "/")
                            try:
                                st = os.stat(fp)
                            except Exception:
                                continue
                            files.append((rel, st.st_mtime_ns, st.st_size))
                # 清理已不存在文件的缓存 + 重算行数：全程持 _runs_lock（2026-08-24），
                # 并发 /api/runs 请求不再交叉修改 _runs_lines（此前读改写交叉可能触发
                # "dictionary changed size during iteration" → 线程崩溃 → 连接重置）
                with server._lock:
                    live = server.status
                    active_name = live.get("report_name") if live.get("running") or live.get("phase") == "saving" else None
                    live_name = live.get("report_name") if (live.get("running") and
                        live.get("capture_format") == "perfcollect-platform-v1") else None
                    live_points = live.get("platform_samples", 0)
                    live_platform = live.get("platform")
                with server._runs_lock:
                    alive = {rel for rel, _, _ in files}
                    for rel in [r for r in server._runs_lines if r not in alive]:
                        server._runs_lines.pop(rel, None)
                    # 只对 (mtime,size) 变化的文件重算行数；顺带读首行判断是否 meta 行
                    # （v41 起 jsonl 首行是 {"event":"meta","cores":N}，不参与采样点计数）
                    for rel, mtime_ns, size in files:
                        if rel == live_name:
                            continue
                        entry = server._runs_lines.get(rel)
                        if entry and len(entry) >= 4 and entry[0] == mtime_ns and entry[1] == size:
                            continue
                        fp = os.path.join(base, rel.replace("/", os.sep))
                        try:
                            n = 0
                            has_meta = False
                            platform = "unknown"
                            report_format = None
                            with open(fp, encoding="utf-8") as f:
                                first = f.readline()
                                if first:
                                    n = 1
                                    try:
                                        head = json.loads(first)
                                        has_meta = isinstance(head, dict) and head.get("event") == "meta"
                                        if has_meta:
                                            candidate = head.get("platform")
                                            if candidate in ("android", "ios", "harmonyos"):
                                                platform = candidate
                                            elif candidate is None and head.get("schema_version") == 3 and head.get("fps_window_mode") == "preserved" and head.get("metric_freshness_mode") == "sampled_at":
                                                platform = "android"
                                            report_format = head.get("format")
                                    except Exception:
                                        pass
                                if report_format == "perfcollect-platform-v1":
                                    from platform_capture import history_sample_count
                                    n = 1 + history_sample_count(fp, head.get("session_id"))
                                else:
                                    n += sum(1 for _ in f)
                        except Exception:
                            continue
                        server._runs_lines[rel] = (mtime_ns, size, n, has_meta, platform, report_format)
                    counts = {rel: server._runs_lines.get(rel) for rel, _, _ in files}
                    if live_name:
                        # An in-flight count can lag the latest fsync. Never reuse it as the final count.
                        counts[live_name] = (None, None, live_points, False, live_platform, "perfcollect-platform-v1")
                # 组响应（用锁外快照，remark 读取等文件 IO 不持锁）
                out = []
                for rel, mtime_ns, size in files:
                    entry = counts.get(rel)
                    if not entry:
                        continue
                    # 兼容旧缓存（3 元组）：无 meta 信息时按 0 处理
                    _, _, n = entry[0], entry[1], entry[2]
                    has_meta = entry[3] if len(entry) > 3 else False
                    points = n - (1 if has_meta else 0)
                    fp = os.path.join(base, rel.replace("/", os.sep))
                    run_id = report_run_id(rel)
                    directory = os.path.basename(os.path.dirname(fp))
                    remark = ""
                    rp = fp + ".remark.txt"
                    if os.path.isfile(rp):
                        try:
                            with open(rp, encoding="utf-8") as remark_file:
                                remark = remark_file.read().strip()
                        except Exception:
                            pass
                    if run_id and directory.endswith("_" + run_id):
                        remark = directory[:-(len(run_id) + 1)]
                    out.append({
                        "name": rel,
                        "favorite": rel in favorites,
                        "is_recording": rel == active_name,
                        "platform": entry[4] if len(entry) > 4 else "unknown",
                        "format": entry[5] if len(entry) > 5 else None,
                        "size_kb": round(size / 1024, 1),
                        "points": points,
                        "mtime": (datetime.strptime(run_id, "%Y%m%d_%H%M%S")
                                  .strftime("%Y-%m-%d %H:%M:%S")) if run_id else "时间未知",
                        "run_id": run_id,
                        "timestamp_unknown": run_id is None,
                        "remark": remark,
                    })
                out.sort(key=lambda x: (x["run_id"] is not None, x["run_id"] or "", x["name"]),
                         reverse=True)
                return out

            def _load_events(self, name):
                """读与报告同目录的 <name>.events.jsonl（logcat 事件标注）。"""
                if (not name or not name.endswith(".jsonl")
                        or _is_report_sidecar(name)):
                    return []
                code, report = self._report_path(name)
                if code != 200:
                    return []
                events = []
                try:
                    fp = report_detail_path(report, ".events.jsonl")
                    with open(fp, encoding="utf-8") as f:
                        for line in f:
                            line = line.strip()
                            if line:
                                try:
                                    events.append(json.loads(line))
                                except Exception:
                                    pass
                except FileNotFoundError:
                    return []
                except Exception:
                    return []
                return events

            def _load_sample_detail(self, name):
                if not name.endswith(".jsonl") or _is_report_sidecar(name):
                    return {"error": "bad report name"}
                code, report = self._report_path(name)
                if code != 200 or not os.path.isfile(report):
                    return {"error": "report unavailable or invalid path"}
                try:
                    sample = existing_sample_detail(report)
                except ValueError:
                    return {"error": "invalid sample path"}
                if not os.path.exists(sample):
                    return {"available": False}
                if not os.path.isfile(sample):
                    return {"error": "invalid sample path"}
                return load_diagnostics(report, sample)

            def _report_path(self, name):
                """将用户给定的相对路径限制在 output 内，不接受穿越或绝对路径。"""
                if (not name or len(name) > 1024 or os.path.isabs(name)
                        or any(part in ("", ".", "..") for part in
                               name.replace("\\", "/").split("/"))
                        or ":" in name):
                    return 400, None
                base = os.path.realpath(server.output_dir)
                path = os.path.realpath(os.path.join(base, name))
                if not path.startswith(base + os.sep):
                    return 400, None
                if not os.path.exists(path):
                    return 404, None
                return 200, path

            def _open_report_folder(self, name):
                code, path = self._report_path(name)
                if code != 200:
                    self._send(code, json.dumps(
                        {"ok": False, "error": "报告路径无效" if code == 400 else "报告不存在"},
                        ensure_ascii=False))
                    return
                folder = path if os.path.isdir(path) else os.path.dirname(path)
                if not os.path.isdir(folder):
                    self._send(404, json.dumps(
                        {"ok": False, "error": "报告目录不存在"}, ensure_ascii=False))
                    return
                try:
                    open_report_folder(folder)
                    primary = Path(path).with_suffix('.jsonl') if Path(path).suffix in ('.jsonl', '.html') else None
                    run_id = report_run_id(name)
                    active = run_id and is_run_active(server.output_dir, run_id, report_partition(name))
                    if (not active and primary and primary.is_file() and primary.resolve() == primary
                            and not _is_report_sidecar(name)):
                        from platform_export import ensure_report_exports
                        try:
                            ensure_report_exports(primary)
                        except (OSError, ValueError) as exc:
                            self._send(500, json.dumps({"ok": False, "error": f"目录已打开，报告导出失败：{exc}"}, ensure_ascii=False))
                            return
                except (OSError, subprocess.SubprocessError) as exc:
                    self._send(500, json.dumps(
                        {"ok": False, "error": f"无法打开报告目录: {exc}"}, ensure_ascii=False))
                    return
                self._send(200, '{"ok":true}')

            def _send_prepared_zip(self, token):
                entry = downloads.take(token)
                if entry is None:
                    self._send(410, json.dumps({"error": "下载已开始或已过期，请重新点击下载"}, ensure_ascii=False))
                    return
                stream, filename = entry
                with stream:
                    self._transfer_zip(stream, filename)

            def _transfer_zip(self, stream, filename):
                size = stream.seek(0, os.SEEK_END)
                stream.seek(0)
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(size))
                    self.send_header("Content-Disposition",
                                     "attachment; filename=\"report.zip\"; "
                                     "filename*=UTF-8''" + quote(filename, safe=""))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    shutil.copyfileobj(stream, self.wfile, length=256 * 1024)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass

            def _send_report_zip(self, name, prepare=False):
                if not name.endswith((".jsonl", ".html")) or _is_report_sidecar(name):
                    self._send(400, json.dumps({"error": "报告名称无效"}, ensure_ascii=False))
                    return
                code, path = self._report_path(name)
                if code != 200:
                    self._send(code, json.dumps({"error": "报告路径无效" if code == 400 else "报告不存在"},
                                                ensure_ascii=False))
                    return
                primary = Path(path).with_suffix(".jsonl")
                if primary.is_symlink() or not primary.is_file():
                    self._send(404, json.dumps({"error": "报告原始数据不存在"}, ensure_ascii=False))
                    return
                try:
                    if prepare:
                        token = downloads.prepare(primary, build_report_zip)
                        self._send(200, json.dumps({"ok": True, "token": token}))
                    else:
                        with tempfile.TemporaryFile(mode="w+b") as stream:
                            build_report_zip(primary, stream)
                            self._transfer_zip(stream, primary.parent.name + ".zip")
                except DownloadBusy as exc:
                    self._send(409, json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                except Exception as exc:
                    self._send(500, json.dumps({"ok": False, "error": f"报告打包失败: {exc}"}, ensure_ascii=False))

            def _send_raw(self, name):
                """UI优化 4.1：伺服 output 下的自包含 HTML 报告（只读）。

                采集结束自动生成 output/<run_dir>/perfcollect_<run_id>.html，用户要在
                看板内一键打开/分享。防穿越校验与 _load_report 同口径：
                规范化后必须仍在 output 目录内；只放行 .html。
                """
                if not name or not name.endswith(".html") or len(name) > 1024:
                    self._send(400, json.dumps({"error": "bad name"}, ensure_ascii=False))
                    return
                base = os.path.realpath(server.output_dir)
                fp = os.path.realpath(os.path.join(base, name))
                if not fp.startswith(base + os.sep):
                    self._send(400, json.dumps({"error": "bad path"}, ensure_ascii=False))
                    return
                # 旧 HTML 原文件不动，仅在看板响应中补信息与按钮；新版报告已自带
                # 同样组件，增强器会原样返回，避免重复。解码失败则保留旧版原样行为。
                try:
                    with open(fp, encoding="utf-8") as stream:
                        html_text = stream.read()
                    html_text = enhance_served_report(
                        html_text, os.path.splitext(fp)[0] + ".jsonl", fp)
                except UnicodeError:
                    self._send_file(fp, "text/html; charset=utf-8")
                    return
                except OSError:
                    self._send(404, "not found", "text/plain; charset=utf-8")
                    return
                self._send(200, html_text, "text/html; charset=utf-8")

            def _load_report(self, name, chart_view=False):
                # 允许子目录路径，但做防穿越校验：规范化后必须仍在 output 目录内
                if (not name or not name.endswith(".jsonl")
                        or _is_report_sidecar(name)):
                    return {"error": "bad name"}
                # name 来自 URL query（parse_qs 已解码）：超长/畸形值直接拒绝，
                # 避免 join/realpath 对极端输入做无意义处理
                if len(name) > 1024:
                    return {"error": "bad name"}
                base = os.path.realpath(server.output_dir)
                fp = os.path.realpath(os.path.join(base, name))
                if not fp.startswith(base + os.sep):
                    return {"error": "bad path"}
                try:
                    st = os.stat(fp)
                except Exception:
                    return {"error": "no such file"}
                if chart_view:
                    # Plotting does not wait for multi-file physical evidence verification.
                    try:
                        from platform_capture import read_report_rows
                        from history_chart_cache import MIN_REPORT, lookup, publish, report_key
                        key = None
                        if chart_view == 'compact' and st.st_size >= MIN_REPORT:
                            with open(fp, 'rb') as stream:
                                first = stream.readline(8 * 1024 * 1024 + 2)
                            meta = json.loads(first)
                            from builtin_platforms import legacy_chart_is_self_contained
                            if legacy_chart_is_self_contained(meta):
                                return self._load_cached_rows(name, fp, st, android_chart=True)
                            if meta.get('platform') in ('ios', 'harmonyos') and meta.get('format') == 'perfcollect-platform-v1':
                                key = report_key(fp)
                                cached = lookup(key)
                                if cached is not None:
                                    return cached
                                if meta['platform'] == 'harmonyos':
                                    from platform_capture import read_events
                                    from platform_export import harmony_history_body
                                    from report_zip import remember_history_evidence
                                    from history_chart_cache import projection_digest, publish_body
                                    digest = projection_digest()
                                    events = remember_history_evidence(read_events(fp, digest=digest), key, digest)
                                    body, complete = harmony_history_body(events)
                                    if digest.digest() == key:
                                        return publish_body(key, body, complete)
                                    return read_report_rows(fp, verify_evidence=False, chart_view=chart_view)
                        rows = read_report_rows(fp, verify_evidence=False, chart_view=chart_view)
                        if key is not None and report_key(fp) == key:
                            return publish(key, rows)
                        return android_network_chart_rows(rows)
                    except Exception as error:
                        return {"error": str(error)}
                return self._load_cached_rows(name, fp, st)

            def _load_cached_rows(self, name, fp, st, *, android_chart=False):
                # 按 (mtime_ns, size) 缓存解析结果（2026-08-21）：历史 jsonl 不可变，
                # 反复点开同一报告不再全文读 + JSON 解析（1MB jsonl ~50ms → 0）。
                # 缓存读写在 _report_lock 内（2026-08-24）：ThreadingHTTPServer 并发时
                # 避免 get/set/clear 交叉；同一报告的并发请求串行命中缓存不重复解析。
                # 淘汰策略为 LRU（2026-08-25）：命中 move_to_end 提升为最近使用，超限
                # 只 popitem(last=False) 淘汰最久未使用项——旧的整体 clear() 在报告数
                # 超过上限时会让命中率断崖归零（常看的几份报告每次都被连坐清掉）。
                def response_rows(entry):
                    if not android_chart:
                        return entry[2]
                    if len(entry) == 3:
                        entry += (android_network_chart_rows(entry[2]),)
                        server._report_cache[name] = entry
                    return entry[3]

                with server._report_lock:
                    entry = server._report_cache.get(name)
                    if entry and entry[0] == st.st_mtime_ns and entry[1] == st.st_size:
                        server._report_cache.move_to_end(name)
                        return response_rows(entry)
                    try:
                        from platform_capture import read_report_rows
                        rows = read_report_rows(fp)
                    except Exception as e:
                        return {"error": str(e)}
                    # Large diagnostic evidence is read on demand, not retained
                    # in the row-count-based cache alongside ordinary reports.
                    if rows and rows[0].get('event_capacity_profile'):
                        return rows
                    # 覆盖旧条目（jsonl 被追加写后 mtime/size 变化会走到这里）：先扣旧点数，
                    # 否则同一点数被重复计入预算，会过早淘汰其他条目
                    old_entry = server._report_cache.pop(name, None)
                    if old_entry is not None:
                        server._report_cache_points -= len(old_entry[2] or [])
                    entry = (st.st_mtime_ns, st.st_size, rows)
                    server._report_cache[name] = entry
                    server._report_cache.move_to_end(name)   # 覆盖旧条目时也要提到队尾
                    server._report_cache_points += len(rows)
                    server._report_cache_points = trim_report_cache(
                        server._report_cache, server._report_cache_points,
                        server._report_cache_max, server._report_cache_points_max)
                    return response_rows(entry)

        return Handler
