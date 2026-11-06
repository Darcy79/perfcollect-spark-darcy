"""Legacy disk/report wrapper over the storage-independent capture core."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import time
import uuid

from .core import CaptureRequest, CaptureHooks, collect_core, read_chunk, parse_complete_chunk
from .data_health import summarize_capture
from .diagnostics import save_first_response, classify_attempt
from .jsonl_writer import SessionJsonlWriter
from .report import export_html
from .sampling import SamplingError, read_device_info

# Kept as wrapper injection points for existing callers and regression tests.
_read_chunk = read_chunk
_parse_complete_chunk = parse_complete_chunk


@dataclass(frozen=True)
class SessionResult:
    capture: Path
    report: Path | None
    sample_count: int
    status: str
    reason: str
    report_error: str | None = None


def run_session(client, connect_key, package, output: Path, *, duration_s=30, chunk_rounds=10,
                stop_event=None, clock=time.monotonic, run_id=None, on_progress=None,
                diagnostics: Path | None = None) -> SessionResult:
    if not 1 <= chunk_rounds <= 10:
        raise ValueError('chunk_rounds 必须在 1 到 10 之间')
    writer = None
    meta = None
    attempt = None
    def consume(event):
        nonlocal writer, meta, attempt
        row = event.payload
        if event.kind == 'diagnostic':
            if row['stage'] == 'first_response':
                attempt = save_first_response(output, package=package, key=connect_key,
                    command=row['command'], result=row['result'], provenance=row['provenance'], directory=diagnostics)
            elif row['stage'] == 'attempt_outcome':
                try:
                    classify_attempt(attempt, row['status'], row['reason'])
                except OSError as record_exc:
                    if row['status'] == 'failed':
                        raise SamplingError(f"{row['reason']}；诊断原文：{attempt}；失败原因写入失败：{record_exc}") from record_exc
                    raise
            elif row['stage'] == 'batch_response':
                result = row['result']
                writer.write({'event':'raw_chunk','chunk':row['chunk'],'command':row['command'],
                    'requested_rounds':row['rounds'],'returncode':result.returncode,'timed_out':result.timed_out,
                    'stdout':result.stdout,'stderr':result.stderr,
                    'started_host_monotonic_ns':result.started_host_monotonic_ns,
                    'received_host_monotonic_ns':result.received_host_monotonic_ns,
                    'received_host_utc':result.received_host_utc,'target_identity_observation':row['identity']})
        elif event.kind == 'session_info':
            meta = row['meta']
            writer = SessionJsonlWriter(output, run_id=run_id)
            writer.__enter__()
            writer.write(meta)
            if on_progress is not None:
                on_progress(0, writer.path, None)
        elif event.kind == 'sample_batch':
            for sample in row['samples']:
                writer.write(sample)
                if on_progress is not None:
                    sample['timing']['published_host_monotonic_ns'] = time.monotonic_ns()
                    on_progress(sample['round']+1, writer.path, sample)
        elif event.kind == 'session_end' and writer is not None:
            result = row['result']
            writer.write({'event':'end','sample_count':result.sample_count,'status':result.status,
                'reason':result.reason,'data_health':summarize_capture(writer.path,meta),'ended_at':row['ended_at']})
    request = CaptureRequest(run_id or uuid.uuid4().hex, connect_key, package, duration_s, chunk_rounds)
    try:
        result = collect_core(client, request, consume, stop_event, clock=clock,
            hooks=CaptureHooks(read_device=read_device_info, read_chunk=_read_chunk, parse=_parse_complete_chunk))
    finally:
        if writer is not None:
            writer.__exit__(None, None, None)
    if writer is None:
        suffix = f'；首批诊断：{attempt}' if attempt is not None else ''
        raise SamplingError(result.reason + suffix)
    report = None
    report_error = None
    if result.sample_count:
        try:
            report = export_html(writer.path)
        except (OSError, ValueError) as exc:
            report_error = f'报告生成失败：{exc}'
            try:
                with writer.path.with_name('report_error.json').open('x',encoding='utf-8') as handle:
                    json.dump({'status':'failed','reason':report_error},handle,ensure_ascii=False)
            except OSError as record_exc:
                report_error += f'；报告错误记录无法保存：{record_exc}'
    return SessionResult(writer.path,report,result.sample_count,result.status,result.reason,report_error)
