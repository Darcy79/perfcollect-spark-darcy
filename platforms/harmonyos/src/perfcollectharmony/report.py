"""Offline Harmony capture report, independent of Android metric definitions."""

from __future__ import annotations

from html import escape
import json
import csv
import os
import tempfile
import math
from pathlib import Path
from statistics import median
from typing import Any


# Display only fields whose unit and meaning are recorded in M1. In particular,
# network deltas have an unverified unit and are not presented as a rate.
PANELS = (
    ("fps", "FPS", "fps"),
    ("refreshrate", "屏幕刷新率", "Hz"),
    ("cpu_process_pct", "进程 CPU", "%"),
    ("cpu_total_pct", "整机 CPU", "%"),
    ("mem_pss_kb", "进程 PSS", "kB"),
    ("therm_soc_c", "SoC 温度（原值）", "C"),
)

VIEW_META_KEYS = ('captured_at', 'package', 'pid', 'device', 'rounds',
                  'capture_mode', 'session_end', 'report_result', 'contract_version',
                  'provenance', 'metric_contract', 'timing_contract', 'target_identity', 'identity_limits')


class ReportError(ValueError):
    """The input is not a usable PerfCollectHarmony capture."""


def report_state(capture: Path) -> dict[str, Any]:
    """Report artifact outcome is independent from capture completion."""
    if capture.with_suffix('.html').is_file():
        return {'status': 'complete', 'reason': None}
    error = capture.with_name('report_error.json')
    if error.is_file() and not error.is_symlink():
        try:
            row = json.loads(error.read_text(encoding='utf-8'))
            if isinstance(row, dict) and row.get('status') == 'failed' and isinstance(row.get('reason'), str):
                return row
        except (OSError, ValueError):
            return {'status': 'unknown', 'reason': '报告错误记录不可读取'}
    return {'status': 'missing', 'reason': None}


def load_capture(path: Path, *, compact: bool = False, offset: int = 0, limit: int | None = None, _on_sample=None, _on_sample_position=None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Read M1 JSONL without treating sample events as control events."""
    meta: dict[str, Any] | None = None
    samples: list[dict[str, Any]] = []
    end: dict[str, Any] | None = None
    count = 0
    first_ts = previous_ts = None
    with path.open("rb") as handle:
        position = 0
        for line_number, raw_line in enumerate(handle, 1):
            line_position = position
            position += len(raw_line)
            try:
                line = raw_line.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ReportError(f"第 {line_number} 行不是有效 UTF-8") from exc
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ReportError(f"第 {line_number} 行不是有效 JSON") from exc
            if not isinstance(row, dict):
                raise ReportError(f"第 {line_number} 行不是对象")
            if row.get("event") == "meta":
                if meta is not None or count or row.get("schema_version") != 1:
                    raise ReportError("需要首行且仅一行 schema_version=1 的 meta")
                meta = ({key: value for key, value in row.items() if key != 'raw_stdout'}
                        if compact else row)
            elif row.get("event") == "sample":
                if meta is None or end is not None:
                    raise ReportError("sample 之前缺少 meta")
                if not isinstance(row.get("metrics"), dict):
                    raise ReportError(f"第 {line_number} 行缺少 metrics")
                ts = row.get('ts')
                if type(ts) is not int or ts <= 0 or (previous_ts is not None and ts <= previous_ts):
                    raise ReportError('sample 时间戳缺失或未严格递增')
                if row.get('round') != count:
                    raise ReportError('sample 轮次缺失或不连续')
                if first_ts is None:
                    first_ts = ts
                previous_ts = ts
                count += 1
                if _on_sample_position is not None:
                    _on_sample_position(row, line_position)
                if _on_sample is not None:
                    project_sample(row, first_ts)
                    _on_sample(row)
                    continue
                if count <= offset or (limit is not None and len(samples) >= limit):
                    # Validate omitted metrics too, so paging never hides malformed data.
                    project_sample(row, first_ts)
                    continue
                if compact:
                    # Validate/display only the six report fields; raw evidence stays on disk.
                    row = {'round': row.get('round'), 'ts': row.get('ts'),
                           'metrics': {key: row['metrics'][key] for key, _, _ in PANELS
                                       if key in row['metrics']}}
                samples.append(row)
            elif row.get("event") == "raw_chunk":
                if meta is None or end is not None:
                    raise ReportError("raw_chunk 不在采集会话内")
            elif row.get("event") == "end":
                if meta is None or end is not None:
                    raise ReportError("end 不在采集会话内或重复")
                end = row
            else:
                raise ReportError(f"第 {line_number} 行的 event 类型未知")
    if meta is None or not count:
        raise ReportError('采集文件缺少 meta 或 sample')
    if meta.get('rounds') is not None and count != meta.get('rounds'):
        raise ReportError(f"采样点数量不符：声明 {meta.get('rounds')}，实际 {count}")
    if end is not None and end.get('sample_count') != count:
        raise ReportError('end 的 sample_count 与实际样本数不符')
    if limit is not None:
        meta = {**meta, '_first_ts': first_ts, '_total_count': count}
    if meta.get("capture_mode") == "session":
        meta = {**meta, "session_end": end, "report_result": report_state(path)}
    return meta, samples


def project_sample(sample: dict[str, Any], first_ts: int) -> dict[str, Any]:
    """Shared live/history projection with original units and missing reasons."""
    metrics = sample["metrics"]
    selected = {}
    for key, _, unit in PANELS:
        item = metrics.get(key)
        if not isinstance(item, dict):
            item = {"value": None, "reason_code": "missing_field"}
        value = item.get("value")
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
            raise ReportError(f"{key} 不是有效数字或 null")
        if value is not None and item.get("unit") != unit:
            raise ReportError(f"{key} 单位与报告口径不符：{item.get('unit')}")
        selected[key] = {
            "value": value,
            "unit": item.get("unit", unit),
            "source": item.get("source", "unknown"),
            "source_version": item.get("source_version", "unknown"),
            "scope": item.get("scope", "unknown"),
            "reason_code": item.get("reason_code"),
            **{field: item.get(field) for field in ('source_version_reason', 'scope_status',
               'scope_reason', 'normalization', 'normalization_reason', 'reliability', 'reliability_reason')},
        }
    return {"round": sample["round"], "t_ms": sample["ts"] - first_ts,
            "metrics": selected}


def build_view_model(meta: dict[str, Any], samples: list[dict[str, Any]]) -> dict[str, Any]:
    """Keep per-point provenance and missing reasons; do not convert units."""
    first_ts = samples[0]["ts"]
    points = [project_sample(sample, first_ts) for sample in samples]
    return {"meta": {key: meta.get(key) for key in VIEW_META_KEYS},
            "points": points}


def load_view_model(path: Path) -> dict[str, Any]:
    """Load report fields only, reusing the sample list for projected points."""
    meta, points = load_capture(path, compact=True)
    first_ts = points[0]['ts']
    for index, sample in enumerate(points):
        points[index] = project_sample(sample, first_ts)
    return {'meta': {key: meta.get(key) for key in VIEW_META_KEYS}, 'points': points}


def load_view_page(path: Path, *, offset: int = 0, limit: int = 500) -> dict[str, Any]:
    """Scan/validate the whole capture while retaining only one display page."""
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError('offset 必须非负，limit 必须为 1–1000')
    meta, samples = load_capture(path, compact=True, offset=offset, limit=limit)
    points = [project_sample(sample, meta['_first_ts']) for sample in samples]
    total = meta['_total_count']
    return {'meta': {key: meta.get(key) for key in VIEW_META_KEYS},
            'points': points, 'page': {'offset': offset, 'limit': limit, 'total': total,
                                     'has_next': offset + len(points) < total}}


def timing_summary(points: list[dict[str, Any]]) -> dict[str, Any]:
    intervals = [b['t_ms'] - a['t_ms'] for a, b in zip(points, points[1:])]
    threshold = median(intervals) * 2 if intervals else 0
    return {'threshold_ms': threshold, 'gap_count': sum(d > threshold for d in intervals),
            'max_interval_ms': max(intervals) if intervals else None}


def _chart(points: list[dict[str, Any]], key: str, unit: str) -> str:
    width, height = 900, 220
    left, right, top, bottom = 60, 18, 18, 32
    plot_w, plot_h = width - left - right, height - top - bottom
    values = []
    for point in points:
        value = point["metrics"][key]["value"]
        if type(value) in (int, float):
            values.append(value)
    if not values:
        return '<div class="empty">无有效数据；缺数原因见下方表格。</div>'
    low, high = min(values), max(values)
    if low == high:
        low -= max(1, abs(low) * .05)
        high += max(1, abs(high) * .05)
    max_t = points[-1]["t_ms"] or 1
    x = lambda t: left + plot_w * t / max_t
    y = lambda v: top + plot_h * (high - v) / (high - low)
    segments: list[list[str]] = []
    segment: list[str] = []
    previous = None
    threshold = timing_summary(points)['threshold_ms']
    for point in points:
        value = point["metrics"][key]["value"]
        if previous is not None and point['t_ms'] - previous > threshold and segment:
            segments.append(segment)
            segment = []
        previous = point['t_ms']
        if type(value) in (int, float):
            segment.append(f"{x(point['t_ms']):.1f},{y(value):.1f}")
        elif segment:
            segments.append(segment)
            segment = []
    if segment:
        segments.append(segment)
    lines = "".join(
        f'<polyline points="{" ".join(part)}" fill="none" stroke="#4cc9f0" '
        'stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>'
        for part in segments
    )
    dots = "".join(
        f'<circle cx="{pair.split(",")[0]}" cy="{pair.split(",")[1]}" r="3" fill="#4cc9f0"/>'
        for part in segments for pair in part
    )
    return (f'<svg viewBox="0 0 {width} {height}" role="img" '
            f'aria-label="{escape(key)} 曲线" preserveAspectRatio="none">'
            f'<line x1="{left}" y1="{top}" x2="{left}" y2="{height-bottom}" class="axis"/>'
            f'<line x1="{left}" y1="{height-bottom}" x2="{width-right}" y2="{height-bottom}" class="axis"/>'
            f'<text x="4" y="{top+5}" class="tick">{high:.2f} {escape(unit)}</text>'
            f'<text x="4" y="{height-bottom}" class="tick">{low:.2f}</text>'
            f'<text x="{width-right-90}" y="{height-5}" class="tick">{max_t/1000:.1f} s</text>'
            f'{lines}{dots}</svg>')


def render_html(model: dict[str, Any]) -> str:
    """Render a self-contained, script-free historical report."""
    meta, points = model["meta"], model["points"]
    device = meta.get("device") or {}
    if not isinstance(device, dict):
        device = {}
    heading = " · ".join(str(value) for value in
                         (meta.get("package"), device.get("model"), device.get("os")) if value)
    session_end = meta.get("session_end")
    if meta.get("capture_mode") == "session" and not isinstance(session_end, dict):
        completion = '<div class="warning">会话缺少结束记录；报告仅包含已落盘的采样点。</div>'
    elif isinstance(session_end, dict) and session_end.get("status") != "complete":
        completion = ('<div class="warning">采集未正常完成：' +
                      escape(str(session_end.get("reason") or "unknown")) +
                      '。报告仅包含已落盘的采样点。</div>')
    else:
        completion = ""
    timing = timing_summary(points)
    timing_text = (f"采样间隙 {timing['gap_count']} 处 · 最大间隔 "
                   f"{timing['max_interval_ms']/1000:.2f} 秒；超过典型间隔两倍时曲线断开。"
                   if timing['max_interval_ms'] is not None else "仅一个采样点，无法计算间隔。")
    cards = []
    missing_rows = []
    for key, label, unit in PANELS:
        items = [point["metrics"][key] for point in points]
        valid = [item for item in items if type(item["value"]) in (int, float)]
        provenance = ", ".join(sorted({
            f"{item['source']} · {item['scope']} · v{item['source_version']}"
            for item in items
        }))
        cards.append(
            f'<section class="card"><h2>{escape(label)} <small>({escape(unit)})</small></h2>'
            f'<p class="meta">{escape(provenance)} · 有效 {len(valid)}/{len(items)}</p>'
            f'{_chart(points, key, unit)}</section>'
        )
        for point, item in zip(points, items):
            if item["value"] is None:
                missing_rows.append(
                    f'<tr><td>{point["round"]}</td><td>{point["t_ms"]/1000:.3f}</td>'
                    f'<td>{escape(label)}</td><td>{escape(str(item["reason_code"] or "unknown"))}</td></tr>'
                )
    missing = ("<table><thead><tr><th>轮次</th><th>时间 (s)</th><th>指标</th>"
               "<th>缺数原因</th></tr></thead><tbody>" + "".join(missing_rows) + "</tbody></table>") \
        if missing_rows else "<p>所展示的指标没有缺数点。</p>"
    return f'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PerfCollectHarmony · 历史报告</title>
<style>
:root{{color-scheme:dark;font-family:system-ui,"Microsoft YaHei",sans-serif;background:#101821;color:#e8f0f7}}
body{{margin:0}}header,main,footer{{max-width:1100px;margin:auto;padding:20px}}
header{{border-bottom:1px solid #304253}}h1{{margin:0 0 8px}}.meta,small,footer{{color:#a9bed0}}
.notice{{padding:12px 16px;background:#243747;border-left:3px solid #4cc9f0;border-radius:6px}}
.warning{{padding:12px 16px;margin-bottom:12px;background:#4a2b2b;border-left:3px solid #f07777;border-radius:6px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(450px,1fr));gap:16px;margin-top:20px}}
.card{{background:#1a2936;border:1px solid #304253;border-radius:8px;padding:16px;min-width:0}}
.card h2{{margin:0;font-size:18px}}.card svg{{display:block;width:100%;height:220px}}
.axis{{stroke:#6f8598;stroke-width:1}}.tick{{fill:#a9bed0;font-size:12px}}
.empty{{padding:60px 10px;text-align:center;color:#a9bed0}}
table{{border-collapse:collapse;width:100%}}th,td{{padding:8px;text-align:left;border-bottom:1px solid #304253}}
@media(max-width:520px){{.grid{{grid-template-columns:1fr}}}}
</style></head><body>
<header><h1>PerfCollectHarmony · 历史报告</h1><div>{escape(heading)}</div>
<p class="meta">{len(points)} 个采样点 · {escape(str(meta.get("captured_at") or ""))} · PID {escape(str(meta.get("pid") or "unknown"))}</p></header>
<main>{completion}<p>{timing_text}</p><div class="notice">数据来自 SP_daemon；曲线保留 Harmony 原始单位和范围，不套用 Android FPS/Jank 定义。
CPU 百分比分母尚未确认；传包名不能单独证明帧源或网络归属。网络字段单位尚未证实，因此不绘制网络速率；SoC 温度仅展示原值，未作独立传感器校验。</div>
<div class="grid">{"".join(cards)}</div><section class="card" style="margin-top:20px"><h2>缺数明细</h2>{missing}</section></main>
<footer>本地离线报告 · 不包含原始 stdout；完整原始证据留在 capture.jsonl。</footer>
</body></html>'''


def export_html(input_path: Path, output_path: Path | None = None) -> Path:
    """Write beside the capture by default, without replacing an existing report."""
    output_path = output_path or input_path.with_suffix(".html")
    html = render_html(load_view_model(input_path))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(html)
    return output_path


CSV_COLUMNS = ('capture_status', 'capture_reason', 'round', 'ts_ms', 'elapsed_ms',
               'package', 'pid', 'metric', 'value', 'unit', 'source', 'scope',
               'source_version', 'reason_code', 'raw')


def _csv_cell(value):
    if value is None:
        return ''
    if isinstance(value, list):
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    if isinstance(value, str) and (value[:1] in ('\t', '\r', '\n') or value.lstrip().startswith(('=', '+', '-', '@'))):
        return "'" + value
    return value


def export_csv(input_path: Path, output_path: Path | None = None) -> Path:
    """Stream all mapped metrics; publish a complete CSV without replacing files."""
    output_path = output_path or input_path.with_suffix('.csv')
    before = input_path.stat()
    meta, _ = load_capture(input_path, compact=True, limit=0)
    end = meta.get('session_end') or {}
    status = end.get('status') or ('incomplete' if meta.get('capture_mode') == 'session' else 'complete')
    reason = end.get('reason') or ('missing_end' if status == 'incomplete' else '')
    output_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8-sig', newline='',
                                         dir=output_path.parent, prefix='.csv-', suffix='.tmp', delete=False) as handle:
            temp_path = Path(handle.name)
            writer = csv.writer(handle)
            writer.writerow(CSV_COLUMNS)
            def emit(row):
                proc = row.get('proc') or {}
                items = row['metrics']
                required = {key for key, _, _ in PANELS}
                for key in sorted(set(items) | required):
                    item = items.get(key)
                    if item is None:
                        item = {'value': None, 'reason_code': 'missing_field'}
                    if not isinstance(item, dict):
                        raise ReportError(f'{key} 指标不是对象')
                    value = item.get('value')
                    numbers = value if isinstance(value, list) else [value]
                    if value is not None and any(type(n) not in (int, float) or not math.isfinite(n) for n in numbers):
                        raise ReportError(f'{key} 不是有效数字、数组或 null')
                    cells = (status, reason, row['round'], row['ts'], row['ts'] - meta['_first_ts'],
                             proc.get('name') or meta.get('package'), proc.get('pid', meta.get('pid')),
                             key, value, item.get('unit', 'unknown'), item.get('source', 'unknown'),
                             item.get('scope', 'unknown'), item.get('source_version', 'unknown'),
                             item.get('reason_code'), item.get('raw'))
                    writer.writerow([_csv_cell(cell) for cell in cells])
            load_capture(input_path, compact=True, _on_sample=emit)
            handle.flush()
            os.fsync(handle.fileno())
        after = input_path.stat()
        if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
            raise ReportError('导出期间采集文件发生变化，请在采集结束后重试')
        # Hard-link publication fails if destination exists; never overwrite user data.
        os.link(temp_path, output_path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return output_path
