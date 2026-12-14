# -*- coding: utf-8 -*-
"""JSONL 采集数据导出工具。

用法（在 collector 目录下）：
  # 导出自包含 HTML 报告（ECharts 内联，双击即看，可任意拷贝）
  uv run --no-project python export_report.py --input output/xxx.jsonl --format html

  # 导出 CSV（Excel 可直接打开）
  uv run --no-project python export_report.py --input output/xxx.jsonl --format csv

  # 导出 Excel .xlsx（需要 openpyxl，uv 零安装：--with）
  uv run --with openpyxl python export_report.py --input output/xxx.jsonl --format xlsx

  # 指定输出路径
  ... --out 自定义路径.html/csv/xlsx
"""

import argparse
import csv
import json
import os
import sys
import tempfile
import re
from datetime import datetime
from html import escape

from perfcollect.workbench.dashboard_assets import dashboard_asset, dashboard_script
from perfcollect.storage.capture_storage import report_detail_path
from perfcollect.metrics.network_traffic import android_network_totals
from perfcollect.metrics.data_health import scan_rows, health_summary
from perfcollect.reports.report_view import report_display_name
from perfcollect.history.timeline_annotations import AnnotationStore

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(SCRIPT_DIR, "..", "web")
ASSETS_DIR = os.path.join(WEB_DIR, "assets")

# 指标列（CSV/XLSX 通用，扁平化）
COLUMNS = [
    ("t_ms", "相对时间ms"), ("fps", "FPS"), ("jank_rate", "Jank率"),
    ("frame_p50_ms", "帧时间P50ms"), ("frame_p95_ms", "帧时间P95ms"),
    ("frame_max_ms", "帧时间Maxms"), ("refresh_hz", "刷新率Hz"),
    ("jank_rate_window", "短窗合并Jank率"),
    ("frame_p95_window_peak_ms", "短窗P95峰值ms"),
    ("frame_max_window_peak_ms", "短窗Max峰值ms"),
    ("fps_window_count", "FPS短窗数"), ("fps_windows_dropped", "FPS短窗丢弃数"),
    ("fps_source", "FPS通道"),
    ("cpu_total_pct", "CPU整机%"), ("cpu_proc_pct", "CPU进程%"),
    ("pss_mb", "PSS内存MB"), ("rss_mb", "RSS内存MB"),
    ("rx_kbps", "下行KB/s"), ("tx_kbps", "上行KB/s"),
    ("temp_c", "电池温度C"),
    # v79：每个指标的真实采样时刻/年龄/序号/复用标记，便于外部分析去重。
    *[(f"{metric}_{field}", f"{metric.upper()} {label}")
      for metric in ("fps", "cpu", "mem", "net", "therm")
      for field, label in (("sampled_at_ms", "采样时刻ms"), ("age_ms", "数据年龄ms"),
                           ("seq", "采样序号"), ("is_reused", "是否复用"))],
    # v61：FPS 采集质量标记（fps.py v59 起落盘）——长测导出分析时，出现"已钳制/
    # 低置信"的点说明主段帧数过少或算出值超物理上限，应剔除或降权后再统计。
    # 追加在末尾，不改动原有列序（按列名取值/按表头读取的下游不受影响）。
    ("fps_clamped", "FPS已钳制"), ("fps_warn", "FPS低置信"),
    ("gpu_load_pct", "整机GPU负载%"),
    ("gpu_sampled_at_ms", "GPU 采样时刻ms"), ("gpu_age_ms", "GPU 数据年龄ms"),
    ("gpu_seq", "GPU 采样序号"), ("gpu_is_reused", "GPU 是否复用"),
]


def script_safe_json(obj, ensure_ascii=True):
    """json.dumps + 把 `</` 转义为 `<\\/`（2026-09-11）。

    导出报告把数据/事件 JSON 内联进 HTML 的 <script> 标签：logcat 捞到的
    console 文本、备注、应用名等若含 "</script>"，会截断/注入报告结构
    （数据来自被测应用，不可控）。`\\/` 是 JSON 合法转义（解析回 "/"），
    json.loads 与 JS JSON.parse 均无损。
    """
    return json.dumps(obj, ensure_ascii=ensure_ascii).replace("</", "<\\/")


def load_rows(path):
    from platform_capture import read_report_rows
    return read_report_rows(path)


def extract_cores(rows, default=None):
    """从 meta 行（{"event":"meta","cores":N}）读核数；无则返回 default。"""
    for r in rows or []:
        if isinstance(r, dict) and r.get("event") == "meta" and r.get("cores"):
            try:
                v = int(r["cores"])
                if 1 <= v <= 256:
                    return v
            except (TypeError, ValueError):
                pass
    return default


def data_rows(rows):
    """过滤 event 行（meta / target_switch），只保留真正的采样点。

    event 行没有 t_ms / 指标字段，若当采样点导出会产生空行，且 x 轴类目被塞进 NaN。
    核数单独经 extract_cores 读取，不在此处丢失。
    """
    return [r for r in (rows or []) if isinstance(r, dict) and not r.get("event")]


def fps_source(f):
    """判定该采样点的 FPS 采集通道："sf" / "gfxinfo" / ""（无数据或错误）。

    两通道 Jank/帧时间口径不同（sf 按帧间隔 >2×实际呈现节奏×1.1，
    新帧不足时回退 2×刷新周期；gfxinfo 用系统 Janky 计数），
    同一次采集中途可能切换 → 导出必须能区分，否则整段数据被当成同一口径解读。
    gfxinfo 结果自带 source 字段；SF 通道结果没有（不改 jsonl schema，此处按
    "有层名 + 带 refresh_hz 键" 反推），错误样本（no_layer/read_fail）留空。
    """
    if not f:
        return ""
    src = f.get("source")
    if src:
        return str(src)
    return "sf" if f.get("layer") and "refresh_hz" in f else ""


def flatten(row):
    """将嵌套 jsonl 扁平化为指标字典。"""
    out = {"t_ms": row.get("t_ms")}
    f = row.get("fps") or {}
    out.update({k: f.get(k) for k in ("fps", "jank_rate", "frame_p50_ms", "frame_p95_ms",
                                      "frame_max_ms", "refresh_hz")})
    fs = row.get("fps_window_summary") or {}
    out["jank_rate_window"] = fs.get("jank_rate")
    out["frame_p95_window_peak_ms"] = fs.get("frame_p95_peak_ms")
    out["frame_max_window_peak_ms"] = fs.get("frame_max_peak_ms")
    out["fps_window_count"] = fs.get("window_count")
    out["fps_windows_dropped"] = row.get("fps_windows_dropped")
    out["fps_source"] = fps_source(f)
    # v61：FPS 采集质量标记透出（钳制="是"；低置信沿用 fps_warn 原值如 low_frames）——
    # 无标记留空，便于在 Excel 里筛选"哪些点不可信"。
    out["fps_clamped"] = "是" if f.get("fps_clamped") else ""
    out["fps_warn"] = str(f.get("fps_warn") or "")
    c = row.get("cpu") or {}
    out.update({"cpu_total_pct": c.get("cpu_total_pct"), "cpu_proc_pct": c.get("cpu_proc_pct")})
    m = row.get("mem") or {}
    out["pss_mb"] = round(m["pss_kb"] / 1024, 2) if m.get("pss_kb") is not None else None
    out["rss_mb"] = round(m["vmrss_kb"] / 1024, 2) if m.get("vmrss_kb") is not None else None
    n = row.get("net") or {}
    out.update({"rx_kbps": n.get("rx_kbps"), "tx_kbps": n.get("tx_kbps")})
    gpu = row.get("gpu") or {}
    out["gpu_load_pct"] = gpu.get("load_pct")
    t = row.get("therm") or {}
    out["temp_c"] = t.get("temp_c")
    metric_meta = row.get("metric_meta") or {}
    for metric in ("fps", "cpu", "mem", "net", "therm", "gpu"):
        meta = metric_meta.get(metric) or {}
        for field in ("sampled_at_ms", "age_ms", "seq", "is_reused"):
            out[f"{metric}_{field}"] = meta.get(field)
    return out


def export_csv(rows, out_path):
    rows = data_rows(rows)   # 过滤 meta/target_switch 事件行，避免空行
    flat = [flatten(r) for r in rows]
    with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow([label for _, label in COLUMNS])
        for r in flat:
            w.writerow([r.get(k, "") for k, _ in COLUMNS])
    return len(flat)


def export_csv_atomic(rows, out_path):
    """复用 CSV 列口径，在完整写出后才替换正式文件。"""
    directory = os.path.dirname(os.path.abspath(out_path))
    fd, temporary = tempfile.mkstemp(prefix=".perfcollect-csv-", suffix=".tmp", dir=directory)
    os.close(fd)
    try:
        count = export_csv(rows, temporary)
        os.replace(temporary, out_path)
        return count
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


def report_context(rows, out_path):
    """只从已有 meta/采样点生成简短信息，不重复内联完整 JSONL。"""
    meta = next((row for row in rows
                 if isinstance(row, dict) and row.get("event") == "meta"), {})
    device = meta.get("device") if isinstance(meta.get("device"), dict) else {}
    connection = device.get("connection") if isinstance(device.get("connection"), dict) else {}
    samples = data_rows(rows)
    times = [row.get("t_ms") for row in samples
             if isinstance(row.get("t_ms"), (int, float))]
    duration = f"{(max(times) - min(times)) / 1000:.1f} 秒" if times else "—"
    model = device.get("market_name") or device.get("model") or "—"
    process = meta.get("proc_name") or next(
        (row.get("target") for row in samples if row.get("target")), "—")
    generic_network_scope = () if connection.get("network_note") else (("网络口径", "整机流量（除lo）"),)
    return (
        ("生成时目录", os.path.basename(os.path.dirname(os.path.abspath(out_path))) or "—"),
        ("报告生成", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        ("机型", model),
        ("系统", device.get("system_version") or "—"),
        ("连接", connection.get("label") or "—"),
        *generic_network_scope,
        ("被测", process),
        ("采样点", str(len(samples))),
        ("时长", duration),
        ("CPU", str(meta.get("cores")) if meta.get("cores") else "—"),
    )


def export_xlsx(rows, out_path):
    try:
        from openpyxl import Workbook
    except ImportError:
        print("[!] 需要 openpyxl。请用以下命令运行（uv 零安装）：")
        print('    uv run --with openpyxl python export_report.py --input ... --format xlsx')
        sys.exit(1)
    rows = data_rows(rows)
    flat = [flatten(r) for r in rows]
    wb = Workbook()
    ws = wb.active
    ws.title = "perfcollect"
    ws.append([label for _, label in COLUMNS])
    for r in flat:
        ws.append([r.get(k, "") for k, _ in COLUMNS])
    wb.save(out_path)
    return len(flat)


def export_html(rows, out_path, events=None, annotations=None, csv_failed=False):
    """自包含 HTML：内联 echarts + app.js + 样式 + 数据（+ 可选 logcat 事件标注）。"""
    def read(p):
        with open(p, encoding="utf-8") as f:
            return f.read()

    context = report_context(rows, out_path)
    context_html = "".join(
        '<span class="report-context-item"><em>' + escape(label) + '：</em>' +
        escape(str(value)) + '</span>' for label, value in context)
    cores = extract_cores(rows)      # 从 meta 行读核数（供 CPU 图"进程占整机%"）
    target_switched = any(isinstance(row, dict) and row.get("event") == "target_switch" for row in rows)
    traffic = android_network_totals(rows)
    rows = data_rows(rows)           # 过滤 meta/target_switch 事件行
    # 数据健全性自检（2026-08-27）：扫描整份数据，异常注入报告顶部提示条
    health_issues = scan_rows(rows)
    health_text = health_summary(health_issues)
    health_banner = ""
    csv_banner = (
        '<div class="health-banner" style="margin:10px 0;padding:8px 12px;'
        'border:1px solid #ffab40;border-radius:6px;color:#ffab40;">'
        '⚠ CSV 未生成；原始 JSONL 数据仍可使用。</div>'
    ) if csv_failed else ""
    if health_issues:
        n_issues = len(health_issues)
        # 分级着色：high（疑似采错进程）红色，其余黄色
        has_high = any(it.get("level") == "high" for it in health_issues)
        color = "#ef5350" if has_high else "#ffab40"
        health_banner = (
            '<div class="health-banner" style="'
            'display:flex;flex-wrap:wrap;gap:4px 12px;align-items:center;'
            'margin:10px 0;padding:8px 12px;border-radius:6px;'
            f'background:rgba(239,83,80,.12);border:1px solid {color};color:#e3f2fd;'
            'font-size:12px;line-height:1.5;">'
            f'<strong style="color:{color};">⚠️ 数据健全性提示：{n_issues} 项</strong>'
            f'<span>{health_text}</span>'
            '<span style="opacity:.6;">（自动检测，仅供参考——单点高不等于全程异常）</span>'
            '</div>'
        )
    echarts = read(dashboard_asset(ASSETS_DIR, "echarts.min.js"))
    appjs = re.sub(r'</script', r'<\\/script', dashboard_script(ASSETS_DIR), flags=re.I)
    actionsjs = read(dashboard_asset(ASSETS_DIR, "report_actions.js"))
    motionjs = read(dashboard_asset(ASSETS_DIR, "report_page_motion.js"))
    style = read(dashboard_asset(ASSETS_DIR, "style.css"))
    motionstyle = read(dashboard_asset(ASSETS_DIR, "report_page_motion.css"))
    data = script_safe_json(rows, ensure_ascii=False)
    # 自动探测同目录事件文件 <name>.events.jsonl（logcat 标注层）
    if events is None:
        events = []
        try:
            # 用 removesuffix 语义拼接：out_path 中若含其他 ".html" 段（如目录名）
            # replace(".html", ...) 会错替换，只剥末尾 5 字符（2026-08-21 修复）
            ev_path = report_detail_path(out_path, ".events.jsonl")
            with open(ev_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            events.append(json.loads(line))
                        except Exception:
                            pass
        except Exception:
            pass
    events_json = script_safe_json(events, ensure_ascii=False)
    if annotations is None:
        annotations = AnnotationStore.load_path(
            AnnotationStore.sidecar_path(out_path))
    annotations_json = script_safe_json(annotations, ensure_ascii=False)
    cores_json = script_safe_json(cores)   # None → "null"，JS 侧 falsy

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>perfcollect·{escape(report_display_name(out_path))}</title>
<style>{style}</style>
<style>{motionstyle}</style>
</head>
<body>
<header>
  <h1>性能采集报告</h1>
  <div id="status-bar"><span id="report-meta">{os.path.basename(out_path)} · {len(rows)} 个采样点 · 本地生成</span></div>
  <div class="report-context">{context_html}</div>
  <div class="report-action-bar">
    <button type="button" id="open-report-folder" title="在本机文件管理器中打开报告目录">📂 打开所在文件夹</button>
    <button type="button" id="download-report-zip" title="下载该报告的全部产物">⬇ 下载 ZIP</button>
    <span id="report-action-message" aria-live="polite"></span>
  </div>
</header>
<main>
  <div class="summary" id="report-summary"></div>
  <div id="report-label-timeline" class="label-timeline report-label-compact" style="display:none"></div>
  <div class="completeness" id="report-completeness" style="display:none"></div>
  <div class="platform-chart-help" id="android-metric-help"></div>
  {health_banner}
  {csv_banner}
  <section class="chart-card"><div class="chart-head"><h2>帧率与卡顿</h2><div id="stat-fps" class="stat-line"></div></div><div id="chart-fps" class="chart"></div></section>
  <section class="chart-card"><div class="chart-head"><h2>帧时间 (ms)</h2><div id="stat-frametime" class="stat-line"></div></div><div id="chart-frametime" class="chart"></div></section>
  <section class="chart-card"><div class="chart-head"><h2>CPU 占用</h2><div id="stat-cpu" class="stat-line"></div></div><div id="chart-cpu" class="chart"></div></section>
  <section class="chart-card"><div class="chart-head"><h2>内存 (PSS/RSS)</h2><div id="stat-mem" class="stat-line"></div></div><div id="chart-mem" class="chart"></div></section>
  <section class="chart-card"><div class="chart-head"><div class="network-heading"><h2>网络流量</h2><div id="net-totals" class="network-totals"><span></span><span></span></div></div><div id="stat-net" class="stat-line"></div></div><div id="chart-net" class="chart"></div></section>
  <section class="chart-card"><div class="chart-head"><h2>整机 GPU</h2></div><div id="chart-gpu" class="chart"></div></section>
  <section class="chart-card"><div class="chart-head"><h2>电池温度</h2><div id="stat-temp" class="stat-line"></div></div><div id="chart-temp" class="chart"></div></section>
</main>
<footer><span>自研 PerfCollect · 数据仅存本地，不传云端</span></footer>
<script>{echarts}</script>
<script>{appjs}</script>
<script data-report-actions="zip-token-v1">{actionsjs}</script>
<script>
(function () {{
  var charts = {{ fps: null, frametime: null, cpu: null, mem: null, net: null, gpu: null, temp: null }};
  Object.keys(charts).forEach(function(key) {{
    charts[key] = window.PerfCharts.makeChart('chart-' + key, 'report');
  }});
  window.PerfCharts.enableLink('report');
  var ROWS = {data};
  var CORES = {cores_json};
  window.PerfMetricHelp.mount(document.getElementById('android-metric-help'),'android','offline');
  if (CORES) window.PerfCharts.setCores(CORES);
  window.PerfCharts.renderAll(charts, ROWS, {{ zoom: true }});
  var stats = window.PerfCharts.computeStats(ROWS, {script_safe_json(target_switched)});
  window.PerfCharts.updateStats(charts, ROWS, {{networkTotals:{script_safe_json(traffic)}}});
  window.PerfCharts.renderSummary('report-summary', stats);
  var COMP = window.PerfCharts.computeCompleteness(ROWS);
  window.PerfCharts.renderCompleteness('report-completeness', COMP);
  window.PerfCharts.markCompleteness(charts, ROWS, COMP, 'fps');
  window.PerfCharts.initSortable('main');
  window.PerfCharts.setPinData(ROWS);
  window.PerfCharts.enableClickPin('main');
  window.PerfCharts.createTimeSliders(charts, ROWS);
  var EVENTS = {events_json};
  if (EVENTS && EVENTS.length) window.PerfCharts.renderEvents(charts, ROWS, EVENTS);
  var ANNOTATIONS = {annotations_json};
  window.PerfCharts.renderLabelTimeline('report-label-timeline', ROWS, ANNOTATIONS,
                                        {{alignChartId: 'chart-fps'}});
}})();
</script>
<script>
(function () {{
  var name = window.PerfReportActions.reportNameFromLocation(window.location);
  var message = document.getElementById('report-action-message');
  function notify(text) {{ message.textContent = text; }}
  document.getElementById('open-report-folder').addEventListener('click', function () {{
    window.PerfReportActions.run('folder', name, notify);
  }});
  window.PerfReportActions.bindZip(document.getElementById('download-report-zip'), name, notify);
}})();
</script>
<script>{motionjs}</script>
</body>
</html>
"""
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    return len(rows)


def main():
    ap = argparse.ArgumentParser(description="PerfCollect-CN JSONL 导出工具")
    ap.add_argument("--input", required=True, help="输入 jsonl 路径")
    ap.add_argument("--format", choices=["html", "csv", "xlsx"], default="html")
    ap.add_argument("--out", default="", help="输出路径（默认与输入同名，扩展名按格式）")
    args = ap.parse_args()

    if not os.path.isfile(args.input):
        print(f"[!] 输入文件不存在: {args.input}")
        sys.exit(1)

    rows = load_rows(args.input)
    if not rows:
        print("[!] 数据为空")
        sys.exit(1)

    out = args.out or os.path.splitext(args.input)[0] + "." + args.format
    if args.format == "csv":
        n = export_csv(rows, out)
    elif args.format == "xlsx":
        n = export_xlsx(rows, out)
    else:
        # 事件文件跟随输入 jsonl 所在目录（<name>.events.jsonl），与输出路径无关
        events = []
        ev_path = report_detail_path(args.input, ".events.jsonl")
        if os.path.isfile(ev_path):
            try:
                with open(ev_path, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            try:
                                events.append(json.loads(line))
                            except Exception:
                                pass
            except Exception:
                pass
        annotations = AnnotationStore.load_path(
            AnnotationStore.sidecar_path(args.input))
        n = export_html(rows, out, events, annotations)
    print(f"[+] 已导出 {n} 个采样点 -> {os.path.abspath(out)}")
    if args.format == "html":
        print("[+] 双击该 HTML 即可在浏览器查看（自包含，可任意拷贝分享）")


if __name__ == "__main__":
    main()
