# -*- coding: utf-8 -*-
"""Android旧格式报告产物生成；不作为跨平台默认导出器。"""

import os

from export_report import export_csv_atomic, export_html, load_rows
from perfcollect.reports.report_outputs import ArtifactResult, ReportExportResult
from .android_frame_history import restore_android_frame_intervals as restore_android_frame_intervals


def export_android_outputs(jsonl_path, generate_csv=True, emit=print):
    """生成 CSV 与 HTML；单个产物失败不影响另一产物和采集退出。"""
    stem = os.path.splitext(jsonl_path)[0]
    csv_path = stem + ".csv"
    html_path = stem + ".html"
    csv_failed = False
    csv_artifact = ArtifactResult("csv", "skipped", reason="disabled")
    html_artifact = ArtifactResult("html", "skipped", reason="empty_input")
    try:
        rows = load_rows(jsonl_path)
    except Exception as exc:
        if generate_csv:
            emit(f"[!] CSV 未生成: 无法读取采集数据: {exc}")
        emit(f"[!] HTML 报告生成失败（不影响数据）: {exc}")
        return ReportExportResult((
            ArtifactResult("csv", "failed", reason=str(exc)) if generate_csv else csv_artifact,
            ArtifactResult("html", "failed", reason=str(exc))))

    if generate_csv:
        try:
            count = export_csv_atomic(rows, csv_path)
            emit(f"[+] 已生成 CSV: {csv_path}（{count} 个采样点）")
            csv_artifact = ArtifactResult("csv", "generated", path=csv_path)
        except Exception as exc:
            csv_failed = True
            csv_artifact = ArtifactResult("csv", "failed", reason=str(exc))
            emit(f"[!] CSV 未生成: {exc}")

    if rows:
        try:
            export_html(rows, html_path, csv_failed=csv_failed)
            emit(f"[+] 已生成 HTML 报告: {html_path}（双击打开即可查看）")
            html_artifact = ArtifactResult("html", "generated", path=html_path)
        except Exception as exc:
            html_artifact = ArtifactResult("html", "failed", reason=str(exc))
            emit(f"[!] HTML 报告生成失败（不影响数据）: {exc}")
    return ReportExportResult((csv_artifact, html_artifact))

def finalize_capture_outputs(jsonl_path, generate_csv=True, emit=print):
    """Compatibility for existing Android callers; not platform auto-detection."""
    result = export_android_outputs(jsonl_path, generate_csv=generate_csv, emit=emit)
    artifacts = {item.kind: item for item in result.artifacts}
    return {"csv": artifacts["csv"].path, "html": artifacts["html"].path,
            "csv_failed": artifacts["csv"].status == "failed"}
