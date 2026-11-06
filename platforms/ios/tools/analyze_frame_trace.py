"""Read-only offline analyzer for the frozen frame-trace-probe-v1 handoff."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import tracemalloc
import types

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from perfcollectios.frame_trace_attribution import FrameAttributor, SyntheticRuleMetrics
from perfcollectios.frame_trace_decode import (
    DecodeLimits, KdebugV2Decoder, OnlineCandidateSummary, TraceDecodeError, extract_timebase,
)
from perfcollectios.frame_trace_messages import CoreProfileV2Stream, MessageLimits, STACKSHOT
from perfcollectios.frame_trace_identity import target_stackshot_identity
from perfcollectios.frame_trace_domains import DomainPolicy
from perfcollectios.frame_trace_coverage import prepare_format_coverage,embedded_source_ref,CoverageContractError

SCHEMA = "perfcollectios-frame-trace-probe-v1"
REQUIRED = ("trace-codes.json", "time-config.json", "process-map.json", "trace.bin", "chunks.jsonl")
MAPPING_BYTES = 4 * 1024**2
CHUNK_LINE_BYTES = 64 * 1024
MAX_CHUNKS = 4096
MAX_OUTPUT_BYTES = 32 * 1024**2
V3_READER_PATH=ROOT/'src/perfcollectios/frame_trace_v3_metadata.py'
V3_READER_SHA256='491b22bf9ed7c18a1c517bca972d2e5aa3d89bab671bf9450d565e96e0024310'
V3_INPUT_BYTES=128*1024
V3_TOTAL_OUTPUT_BYTES=4*1024**2


def _analyze_embedded_metadata(directory,chunks,descriptors):
    """Approved offline reader only; source/chunk/blob checked, no import cache reuse."""
    wall=time.perf_counter_ns();cpu=time.process_time_ns();results=[];used=0
    if not isinstance(descriptors,list) or len(descriptors)>32:
        raise TraceDecodeError('budget_exceeded','Embedded metadata descriptor count exceeds 32')
    integrity={'expected_sha256':V3_READER_SHA256,'actual_sha256':None,'status':'not_needed'}
    reader=None;load_error=None;registered=None;previous=None
    if any(item.get('format')=='v3' for item in descriptors):
        try:
            with V3_READER_PATH.open('rb') as source:code=source.read(256*1024+1)
            actual=hashlib.sha256(code).hexdigest();integrity.update(actual_sha256=actual,status='matched')
            if len(code)>256*1024 or actual!=V3_READER_SHA256:
                integrity['status']='mismatch'
                raise ValueError('V3 reader source differs from explicitly approved SHA256; not executed')
            # Compile the verified bytes themselves, rather than trusting an old
            # sys.modules entry or timestamp/size-based bytecode cache.
            registered='perfcollectios._approved_frame_v3_metadata';previous=sys.modules.get(registered)
            reader=types.ModuleType(registered);reader.__file__=str(V3_READER_PATH);reader.__package__='perfcollectios'
            sys.modules[registered]=reader
            exec(compile(code,str(V3_READER_PATH),'exec',dont_inherit=True),reader.__dict__)
        except Exception as exc:
            load_error={'code':'unsupported','reason':str(exc)[:512]};reader=None
            if integrity['status']=='matched':integrity['status']='load_failed'
            elif integrity['status']=='not_needed':integrity['status']='unavailable'
    try:
        with (directory/'trace.bin').open('rb') as raw:
            for descriptor in descriptors:
                ref=embedded_source_ref(descriptor)
                result={'schema':'perfcollectios-frame-v3-metadata-v1','status':'unsupported','scope':'observed_metadata_layout_only',
                        'generic_v3_event_support':False,'raw_ref':ref,'event_payloads_present':None}
                try:
                    if descriptor.get('format')!='v3':raise TraceDecodeError('unsupported','Unknown embedded format')
                    if load_error:raise TraceDecodeError(load_error['code'],load_error['reason'])
                    if ref['length']>V3_INPUT_BYTES:raise TraceDecodeError('budget_exceeded','Nested metadata input budget exceeded')
                    if ref['chunk_seq']>=len(chunks):raise TraceDecodeError('integrity_error','Embedded chunk index is missing')
                    chunk=chunks[ref['chunk_seq']]
                    if ref['chunk_sha256']!=chunk['sha256'] or ref['offset']<chunk['offset'] \
                            or ref['offset']+ref['length']>chunk['offset']+chunk['length']:
                        raise TraceDecodeError('integrity_error','Embedded range/hash does not belong to the indexed chunk')
                    raw.seek(chunk['offset']);digest=hashlib.sha256();remaining=chunk['length']
                    while remaining:
                        block=raw.read(min(65536,remaining))
                        if not block:raise TraceDecodeError('integrity_error','Parent chunk truncated after preflight')
                        digest.update(block);remaining-=len(block)
                    if digest.hexdigest()!=chunk['sha256']:raise TraceDecodeError('integrity_error','Parent chunk changed after preflight')
                    raw.seek(ref['offset']);blob=raw.read(ref['length'])
                    if len(blob)!=ref['length'] or hashlib.sha256(blob).hexdigest()!=ref['sha256']:
                        raise TraceDecodeError('integrity_error','Nested metadata payload length/hash mismatch')
                    try:result=reader.parse_v3_metadata(blob,raw_ref=ref)
                    except reader.V3MetadataError as exc:
                        result=exc.as_dict();result.update(raw_ref=ref,event_payloads_present=None)
                    encoded=json.dumps(result,separators=(',',':'),allow_nan=False).encode('utf-8')
                    if used+len(encoded)>max(0,V3_TOTAL_OUTPUT_BYTES-2048*len(descriptors)):
                        raise TraceDecodeError('budget_exceeded','Aggregate nested metadata output budget exceeded')
                    used+=len(encoded)
                except Exception as exc:
                    code=getattr(exc,'code','malformed')
                    result={'schema':'perfcollectios-frame-v3-metadata-v1','scope':'observed_metadata_layout_only',
                        'status':'malformed' if code=='integrity_error' else code,'failure_code':code,'error_type':type(exc).__name__,
                        'error':str(exc)[:512],'raw_ref':ref,'generic_v3_event_support':False,
                        'complete_for_observed_layout':False,'event_payloads_present':None}
                results.append({'source_ref':ref,'reader_source_sha256':integrity['actual_sha256'],'result':result})
    finally:
        if registered is not None:
            if previous is None:sys.modules.pop(registered,None)
            else:sys.modules[registered]=previous
    return {'schema':'frame-trace-embedded-metadata-v1','reader_integrity':integrity,'results':results,
            'generic_v3_event_support':False,'app_metrics_eligible':False,
            'host_cost':{'wall_time_ns':time.perf_counter_ns()-wall,'cpu_time_ns':time.process_time_ns()-cpu,
                'scope':'Host approved-source load, parent chunk/payload recheck and bounded metadata parse/serialization; not device cost or RSS',
                'peak_memory_measured':False}}


def _json(path):
    if path.stat().st_size > MAPPING_BYTES:
        raise TraceDecodeError("budget_exceeded", "Mapping artifact exceeds byte budget",
                               {"file": path.name, "limit": MAPPING_BYTES})
    try:
        value = json.loads(path.read_text(encoding="utf-8"),
                           parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise TraceDecodeError("integrity_error", "Invalid JSON mapping artifact",
                               {"file": path.name, "error_type": type(exc).__name__}) from exc
    stack, nodes = [(value, 0)], 0
    while stack:
        item, depth = stack.pop()
        nodes += 1
        if nodes > 100000 or depth > 24:
            raise TraceDecodeError("budget_exceeded", "Mapping node/depth budget exceeded",
                                   {"file": path.name})
        if isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
    return value


def _sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _verify_files(directory, manifest):
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
        raise TraceDecodeError("unsupported", "Input is not frame-trace-probe-v1")
    rows = manifest.get("files")
    if not isinstance(rows, list) or len(rows)>32:
        raise TraceDecodeError("integrity_error", "manifest.files must be a list")
    expected = {}
    for row in rows:
        if not isinstance(row, dict) or type(row.get("file")) is not str \
                or Path(row["file"]).name != row["file"] or row["file"] in expected:
            raise TraceDecodeError("integrity_error", "Invalid or duplicate manifest file reference")
        expected[row["file"]] = row
    for name in REQUIRED:
        if name not in expected or not (directory / name).is_file():
            raise TraceDecodeError("integrity_error", "Required input or manifest hash missing", {"file": name})
    verified = {}
    for name, row in expected.items():
        path = directory / name
        if not path.is_file() or type(row.get("bytes")) is not int \
                or type(row.get("sha256")) is not str:
            raise TraceDecodeError("integrity_error", "Invalid manifest size/hash", {"file": name})
        size = path.stat().st_size
        maximum = 64*1024**2 if name=='trace.bin' else MAPPING_BYTES
        if size>maximum:
            raise TraceDecodeError('budget_exceeded','Input artifact byte budget exceeded',{'file':name,'limit':maximum})
        digest = _sha256(path)
        if size != row["bytes"] or digest != row["sha256"]:
            raise TraceDecodeError("integrity_error", "Input size or SHA256 differs from manifest",
                                   {"file": name, "manifest_bytes": row["bytes"], "actual_bytes": size,
                                    "manifest_sha256": row["sha256"], "actual_sha256": digest})
        verified[name] = {"bytes": size, "sha256": digest}
    return verified


def _chunks(path):
    result = []
    offset = 0
    with path.open("rb") as stream:
        for seq in range(MAX_CHUNKS+1):
            line=stream.readline(CHUNK_LINE_BYTES+1)
            if not line: break
            if len(line) > CHUNK_LINE_BYTES or seq >= MAX_CHUNKS:
                raise TraceDecodeError("budget_exceeded", "Chunk record count/line budget exceeded")
            try:
                row = json.loads(line)
            except (ValueError, UnicodeError) as exc:
                raise TraceDecodeError("integrity_error", "Invalid chunks.jsonl record", {"seq": seq}) from exc
            if not isinstance(row, dict) or type(row.get('seq')) is not int or row.get("seq") != seq \
                    or type(row.get('offset')) is not int or row.get("offset") != offset \
                    or type(row.get("length")) is not int or not 0<=row["length"]<=8*1024**2 \
                    or type(row.get("sha256")) is not str \
                    or type(row.get("host_received_monotonic_ns")) is not int:
                raise TraceDecodeError("integrity_error", "Chunk gap, overlap, reorder, or malformed reference",
                                       {"seq": seq, "expected_offset": offset, "actual": row})
            result.append(row)
            offset += row["length"]
    return result


def _verify_chunk_bytes(directory, chunks):
    total = 0
    with (directory / "trace.bin").open("rb") as stream:
        for row in chunks:
            raw = stream.read(row["length"])
            if len(raw) != row["length"] or hashlib.sha256(raw).hexdigest() != row["sha256"]:
                raise TraceDecodeError("integrity_error", "Chunk length/hash differs from trace.bin",
                                       {"seq": row["seq"], "offset": row["offset"]})
            total += len(raw)
        tail = stream.read(1)
        if tail:
            raise TraceDecodeError("integrity_error", "trace.bin has an unindexed tail or chunk hole",
                                   {"indexed_bytes": total})
    return total


def analyze_trace(input_directory, output_directory, *, limits=None):
    directory, output = Path(input_directory), Path(output_directory)
    if output.exists():
        raise FileExistsError("Output directory must not already exist: " + str(output))
    if output.resolve() == directory.resolve() or directory.resolve() in output.resolve().parents:
        raise ValueError("Output directory must be outside the read-only input directory")
    limits = limits or DecodeLimits()
    manifest_sha256=_sha256(directory/'manifest.json')
    manifest = _json(directory / "manifest.json")
    verified = _verify_files(directory, manifest)
    chunks = _chunks(directory / "chunks.jsonl")
    indexed_bytes = _verify_chunk_bytes(directory, chunks)
    if indexed_bytes != verified["trace.bin"]["bytes"]:
        raise TraceDecodeError("integrity_error", "Chunk bytes do not cover trace.bin")
    codes = _json(directory / "trace-codes.json")
    time_config = _json(directory / "time-config.json")
    process_map = _json(directory / "process-map.json")
    if codes.get("schema") != "frame-trace-codes-v1" \
            or time_config.get("schema") != "frame-trace-time-config-v1" \
            or process_map.get("schema") != "frame-trace-process-map-v1":
        raise TraceDecodeError("unsupported", "Sidecar schema version mismatch")
    wall_started, cpu_started = time.perf_counter_ns(), time.process_time_ns()
    decoder = KdebugV2Decoder(trace_codes=codes, time_config=time_config, limits=limits)
    candidates = OnlineCandidateSummary(limits, timebase=extract_timebase(time_config))
    complete = manifest.get("complete") is True and manifest.get("truncated") is not True
    host_regressions = sum(later["host_received_monotonic_ns"] < earlier["host_received_monotonic_ns"]
                           for earlier, later in zip(chunks, chunks[1:]))
    attributor = FrameAttributor(process_map, manifest.get("target") or {},
                                 event_loss=manifest.get("event_loss"), input_complete=complete,
                                 quality_inputs={"non_monotonic_host_arrival": host_regressions},
                                 source_domains=DomainPolicy(codes.get('source_domain_description') if manifest.get('execution')=='synthetic' else None,
                                                            execution=manifest.get('execution','device_capture')),
                                 execution=manifest.get('execution','device_capture'))
    rules = codes.get("synthetic_verified_rules", []) if manifest.get("execution") == "synthetic" else []
    synthetic = SyntheticRuleMetrics(rules, extract_timebase(time_config),
                                     execution=manifest.get("execution")) if rules else None
    output.mkdir(parents=True,exist_ok=False)
    owns_tracing=not tracemalloc.is_tracing()
    if owns_tracing: tracemalloc.start()
    ledger_bytes=0
    error=None
    report=None
    message_log=(output/'messages.jsonl').open('xb')
    mapping_log=(output/'logical-map.jsonl').open('xb')
    def ledger(stream,row):
        nonlocal ledger_bytes
        raw=(json.dumps(row,ensure_ascii=False,allow_nan=False,separators=(',',':'))+'\n').encode('utf-8')
        ledger_bytes+=len(raw)
        if ledger_bytes>MAX_OUTPUT_BYTES:
            raise TraceDecodeError('budget_exceeded','Reassembly diagnostic ledger byte budget exceeded')
        stream.write(raw);stream.flush();os.fsync(stream.fileno())
    reassembly=CoreProfileV2Stream(decoder=decoder,on_message=lambda row:ledger(message_log,row),
                                    on_mapping=lambda row:ledger(mapping_log,row))
    identity=[]
    try:
        with (directory / "trace.bin").open("rb") as stream:
            for row in chunks:
                raw = stream.read(row["length"])
                if raw.startswith(STACKSHOT) and type((manifest.get('target') or {}).get('pid')) is int:
                    if len(identity)>=8:raise TraceDecodeError('budget_exceeded','Derived identity snapshot limit exceeded')
                    identity.append(target_stackshot_identity(raw,row,target_pid=manifest['target']['pid']))
                for event in reassembly.iter_message(raw,row):
                    attributor.evaluate(event)
                    candidates.observe(event)
                    if synthetic:
                        synthetic.observe(event)
        terminal = reassembly.finish()
        report = {"schema": "frame-trace-analysis-v1", "analysis_status":
                  "parsed_incomplete_input" if not complete else "parsed_not_frame_validated",
                  "execution": manifest.get("execution"), "source_version": manifest.get("source_version"),
                  "device_commands": False, "network_calls": False, "input_files_unchanged": True,
                  "input": {"directory": str(directory.resolve()), "files": verified,
                            "chunks": len(chunks), "indexed_trace_bytes": indexed_bytes,
                            "manifest_complete": complete},
                  "target": manifest.get("target"), "decoder": terminal,
                  "reassembly": reassembly.summary(),
                  "candidate_summary": candidates.finish(),
                  "attribution": attributor.finish(decoder=terminal),
                  "synthetic_event_metrics": synthetic.finish() if synthetic else [],
                  "conclusion": "Incremental parser and conservative attribution evaluator only; not a validated App frame source.",
                  "real_device_status": "not_tested"}
        if reassembly.summary()['unsupported_embedded_streams']:
            report['analysis_status']='partial_unsupported'
            report['attribution']['blocking_reasons'].append('embedded_trace_stream_unsupported')
    except TraceDecodeError as exc:
        error=exc
        offset=exc.evidence.get('raw_offset');length=exc.evidence.get('trailing_bytes')
        if type(offset) is int and type(length) is int and length:
            exc.evidence['physical_fragments']=reassembly.raw_fragments(offset,length)
        report={'schema':'frame-trace-analysis-v1','analysis_status':'error','error':exc.as_dict(),
                'device_commands':False,'network_calls':False,'input_files_unchanged':True,
                'input':{'directory':str(directory.resolve()),'files':verified,'chunks':len(chunks),'manifest_complete':complete},
                'decoder':{'decoded_events':decoder.decoded_events,'status':'failed'},
                'reassembly':reassembly.summary(),'candidate_summary':candidates.finish(),
                'attribution':attributor.finish(),'real_device_status':'not_tested',
                'conclusion':'Unsupported/error evidence retained; no App FPS/Jank is proven'}
        report['attribution']['blocking_reasons'].append('message_or_decode_failure')
    finally:
        message_log.close();mapping_log.close()
        current, peak = tracemalloc.get_traced_memory()
        costs = {
            "wall_time_ns": time.perf_counter_ns() - wall_started,
            "cpu_time_ns": time.process_time_ns() - cpu_started,
            "python_allocated_current_bytes": current, "python_allocated_peak_bytes": peak,
            "peak_memory_method": "stdlib tracemalloc during decode/aggregate/reassembly incl input message reads; excludes preflight metadata/integrity, initial evaluator state construction and final report serialization; not RSS or phone cost",
            "tracing_owned_by_analyzer": owns_tracing,
            "cpu_method": "time.process_time_ns on the host analysis process"}
        if owns_tracing: tracemalloc.stop()
    report['host_analysis_cost']=costs
    report['host_analysis_cost']['v3_metadata_cost_scope']='Excluded here; separately measured under embedded_metadata.host_cost'
    report['format_coverage']={'complete':reassembly.summary()['format_coverage_complete'],
        'primary_v2_status':report['decoder'].get('status'),'unsupported_embedded_streams':reassembly.summary()['unsupported_embedded_streams']}
    descriptors=reassembly.summary()['unsupported_embedded_streams']
    try:
        metadata=_analyze_embedded_metadata(directory,chunks,descriptors)
        capture=manifest.get('status')
        report['format_coverage_v2']=prepare_format_coverage(
            {'status':report['decoder'].get('status','failed'),'decoded_events':decoder.decoded_events},descriptors,
            capture_status=capture if capture in ('complete','failed','cancelled') else 'unknown',
            metadata_results=metadata['results'],reviewed_reader_sha256=V3_READER_SHA256,
            integration_stage='integrated_offline_main_analyzer')
        report['embedded_metadata']=metadata
    except (CoverageContractError,TraceDecodeError,OSError,ValueError) as exc:
        report['embedded_metadata']={'schema':'frame-trace-embedded-metadata-v1','status':'error',
            'error':{'code':getattr(exc,'code','malformed'),'reason':str(exc)[:512]},'app_metrics_eligible':False}
        report['format_coverage_v2']={'schema':'perfcollectios-frame-format-coverage-v1',
            'integration_stage':'integrated_offline_main_analyzer','coverage_status':'partial_unsupported',
            'event_payloads_present':None,'generic_v3_event_support':False,'app_metrics_eligible':False}
    report['derived_identity_observations']=identity
    report['source_capture_status']=manifest.get('status')
    report['source_capture_first_error']=manifest.get('first_error')
    report['real_device_status']='offline_analysis_of_existing_device_capture' if manifest.get('execution')=='device_capture' else 'not_tested'
    report['derived_ledgers']={name:{'bytes':(output/name).stat().st_size,'sha256':_sha256(output/name)}
                               for name in ('messages.jsonl','logical-map.jsonl')}
    changed=[];recheck_started=time.perf_counter_ns()
    for name,expected in verified.items():
        path=directory/name
        try:
            if path.stat().st_size!=expected['bytes'] or _sha256(path)!=expected['sha256']:changed.append(name)
        except OSError:changed.append(name)
    try:
        if _sha256(directory/'manifest.json')!=manifest_sha256:changed.append('manifest.json')
    except OSError:changed.append('manifest.json')
    report['input_integrity_recheck']={'files_verified':len(verified)+1,'changed_files':changed,
        'wall_time_ns':time.perf_counter_ns()-recheck_started,'scope':'Final host source rehash, excluded from decode/V3 cost measurements'}
    if changed:
        error=TraceDecodeError('integrity_error','Input files changed after preflight',{'files':changed})
        report.update(analysis_status='error',input_files_unchanged=False,error=error.as_dict())
        report['format_coverage_v2']['coverage_status']='partial_unsupported'
        report['format_coverage_v2']['source_input_integrity_verified']=False
        for row in report['format_coverage_v2'].get('embedded_streams',[]):
            row.update(metadata_status='source_changed_after_analysis',complete_for_observed_metadata_layout=False,event_payloads_present=None)
    else:report['format_coverage_v2']['source_input_integrity_verified']=True
    encoded = (json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")
    if len(encoded) > MAX_OUTPUT_BYTES:
        error=error or TraceDecodeError('budget_exceeded','Analysis output exceeds byte budget',
                                      {'bytes':len(encoded),'limit':MAX_OUTPUT_BYTES})
        report={'schema':'frame-trace-analysis-v1','analysis_status':'error','error':error.as_dict(),
                'device_commands':False,'input_files_unchanged':report['input_files_unchanged'],
                'input_integrity_recheck':report['input_integrity_recheck'],
                'decoder':{'decoded_events':decoder.decoded_events},
                'derived_ledgers':report['derived_ledgers'],'derived_summary_omitted':'Output byte quota exceeded',
                'attribution':{'app_metrics_eligible':False,'app_fps':{'status':'not_proven','value':None}}}
        encoded=(json.dumps(report,ensure_ascii=False,allow_nan=False,indent=2)+'\n').encode('utf-8')
        if len(encoded)>MAX_OUTPUT_BYTES:
            raise error
    with (output / "analysis.json").open("xb") as stream:
        stream.write(encoded)
        stream.flush();os.fsync(stream.fileno())
    if error is not None: raise error
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Existing frame-trace-probe-v1 directory")
    parser.add_argument("output", type=Path, help="New output directory (must not exist)")
    args = parser.parse_args(argv)
    try:
        report = analyze_trace(args.input, args.output)
    except (TraceDecodeError, OSError, ValueError) as exc:
        error = exc.as_dict() if isinstance(exc, TraceDecodeError) else {
            "code": "integrity_error", "message": str(exc), "evidence": {}}
        print(json.dumps({"status": "error", "error": error}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps({"status": report["analysis_status"], "events": report["decoder"]["decoded_events"],
                      "app_metrics_eligible": False, "device_commands": False}, ensure_ascii=False))
    return 2 if report['analysis_status']=='partial_unsupported' else 0


if __name__ == "__main__":
    raise SystemExit(main())
