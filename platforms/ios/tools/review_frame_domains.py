"""Offline bounded domain/lifecycle/argument audit of existing v1 evidence."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import tracemalloc
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'src')]
from tools.analyze_frame_trace import _json,_verify_files,_chunks,_verify_chunk_bytes
from perfcollectios.frame_trace_decode import KdebugV2Decoder,TraceDecodeError
from perfcollectios.frame_trace_messages import CoreProfileV2Stream
from perfcollectios.frame_trace_attribution import FrameAttributor
from perfcollectios.frame_trace_domains import DomainPolicy,DomainAudit,DomainError,physical_ref,RULE_SOURCES

OUTPUT_BYTES=16*1024**2

def sha(path):
    digest=hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda:stream.read(65536),b''):digest.update(block)
    return digest.hexdigest()


def review(input_directory,output_directory,*,cpu_description=None,capture_scope=None,anchors=(3398,),trace_memory=False):
    source=Path(input_directory).resolve();output=Path(output_directory).resolve()
    if output.exists() or output==source or source in output.parents:
        raise ValueError('Output must be a new directory outside source evidence')
    if tracemalloc.is_tracing():raise ValueError('Use a separate process; ambient tracing changes the ordinary-run measurement')
    import importlib.metadata
    distribution=importlib.metadata.distribution('pykdebugparser')
    if distribution.version!='1.10.0':raise DomainError('unsupported','Local lifecycle research source version differs')
    for path,expected in RULE_SOURCES.items():
        file=Path(distribution.locate_file('pykdebugparser/'+path))
        if file.stat().st_size>1024**2 or sha(file)!=expected:
            raise DomainError('unsupported','Local lifecycle research source digest differs')
    manifest=_json(source/'manifest.json');verified=_verify_files(source,manifest)
    chunks=_chunks(source/'chunks.jsonl');indexed=_verify_chunk_bytes(source,chunks)
    before={p.name:sha(p) for p in source.iterdir() if p.is_file()}
    execution=manifest.get('execution','device_capture')
    policy=DomainPolicy(cpu_description,execution=execution,capture_scope=capture_scope)
    if cpu_description:
        with (source/'trace.bin').open('rb') as stream:
            for value in cpu_description.get('evidence',[]):
                ref=physical_ref(value)
                if ref['offset']+ref['length']>indexed or ref['length']>128*1024:
                    raise DomainError('integrity_error','CPU evidence range outside input or read budget')
                stream.seek(ref['offset']);data=stream.read(ref['length'])
                if hashlib.sha256(data).hexdigest()!=ref['sha256']:
                    raise DomainError('integrity_error','CPU description raw reference hash mismatch')
    codes=_json(source/'trace-codes.json');clock=_json(source/'time-config.json');process_map=_json(source/'process-map.json')
    if codes.get('schema')!='frame-trace-codes-v1' or clock.get('schema')!='frame-trace-time-config-v1' \
            or process_map.get('schema')!='frame-trace-process-map-v1':raise DomainError('unsupported','Sidecar schemas differ')
    output.mkdir(parents=True,exist_ok=False)
    ledger_bytes=0;error=None;report=None
    wall=time.perf_counter_ns();cpu=time.process_time_ns()
    if trace_memory:tracemalloc.start()
    with (output/'relations.jsonl').open('xb') as ledger:
        def emit(row):
            nonlocal ledger_bytes
            raw=(json.dumps(row,separators=(',',':'),allow_nan=False)+'\n').encode()
            if ledger_bytes+len(raw)>OUTPUT_BYTES:raise DomainError('budget_exceeded','Derived ledger byte budget exceeded')
            ledger.write(raw);ledger_bytes+=len(raw)
        audit=DomainAudit(policy,target_pid=manifest.get('target',{}).get('pid'),anchor_values=anchors,
            event_loss=manifest.get('event_loss'),input_complete=manifest.get('complete') is True,on_ledger=emit)
        decoder=KdebugV2Decoder(trace_codes=codes,time_config=clock)
        messages=CoreProfileV2Stream(decoder=decoder)
        attributor=FrameAttributor(process_map,manifest.get('target',{}),event_loss=manifest.get('event_loss'),
            input_complete=manifest.get('complete') is True,source_domains=policy,execution=execution)
        candidate_categories={};candidate_count=0
        try:
            with (source/'trace.bin').open('rb') as stream:
                for ref in chunks:
                    block=stream.read(ref['length'])
                    for event in messages.iter_message(block,ref):
                        attribution=attributor.evaluate(event);audit.observe(event)
                        if event['eventid']==0x31800318:
                            candidate_count+=1;category=attribution['category']
                            candidate_categories[category]=candidate_categories.get(category,0)+1
            terminal=messages.finish()
            report=audit.finish()
            report.update(status='reviewed_not_frame_validated',decoder=terminal,reassembly=messages.summary(),
                attribution=attributor.finish(),candidate_attribution_counts=candidate_categories,
                candidate_attribution_total=candidate_count)
        except (DomainError,TraceDecodeError,ValueError,OSError) as exc:
            error=exc;report={'schema':'perfcollectios-frame-domains-v1','status':'error',
                'error':{'code':getattr(exc,'code','integrity_error'),'reason':str(exc)},
                'partial_evidence':audit.finish(),'app_metrics_eligible':False}
        finally:
            ledger.flush();os.fsync(ledger.fileno())
            allocated=tracemalloc.get_traced_memory() if trace_memory else (None,None)
            if trace_memory:tracemalloc.stop()
    after={p.name:sha(p) for p in source.iterdir() if p.is_file()}
    unchanged=before==after
    report.update(device_commands=False,network_calls=False,production_code_modified=False,
        input={'directory':str(source),'file_sha256':before,'manifest_files_verified':len(verified),
               'chunks_verified':len(chunks),'indexed_bytes':indexed,'files_unchanged':unchanged},
        source_capture_status=manifest.get('status'),source_capture_first_error=manifest.get('first_error'),
        format_coverage={'generic_v3_supported':False,'historical_reports_modified':False,
            'status':'partial_unsupported' if messages.summary()['unsupported_embedded_streams'] else 'primary_v2_only'},
        host_cost={'wall_ns':time.perf_counter_ns()-wall,'cpu_ns':time.process_time_ns()-cpu,
            'tracemalloc_enabled':trace_memory,'python_current_bytes':allocated[0],'python_peak_bytes':allocated[1],
            'scope':'Host construction/decode/aggregate/derived ledger writes and final input rehash; excludes initial input preflight, SDK/connection/device cost and final JSON serialization',
            'memory_scope':'Python allocations during construction/decode/audit/core report/ledger writes; excludes imports/preflight/final input rehash/outer receipt assembly/JSON serialization; not RSS; separate invocation from ordinary run'},
        ledger={'file':'relations.jsonl','bytes':ledger_bytes,'sha256':sha(output/'relations.jsonl')})
    if not unchanged:
        error=DomainError('integrity_error','Source files changed during review')
        report.update(status='error',error={'code':error.code,'reason':str(error)})
    encoded=(json.dumps(report,indent=2,allow_nan=False)+'\n').encode()
    if len(encoded)>OUTPUT_BYTES:
        error=DomainError('budget_exceeded','Summary output byte budget exceeded')
        report={'schema':'perfcollectios-frame-domains-v1','status':'error','error':{'code':error.code,'reason':str(error)},
                'device_commands':False,'app_metrics_eligible':False,'input_files_unchanged':unchanged}
        encoded=(json.dumps(report,indent=2)+'\n').encode()
    with (output/'review.json').open('xb') as stream:stream.write(encoded);stream.flush();os.fsync(stream.fileno())
    if error:raise error
    return report


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input',type=Path);parser.add_argument('output',type=Path)
    parser.add_argument('--cpu-description',type=Path);parser.add_argument('--capture-scope',type=Path)
    parser.add_argument('--anchor',type=int,action='append');parser.add_argument('--tracemalloc',action='store_true')
    args=parser.parse_args(argv)
    try:
        result=review(args.input,args.output,cpu_description=_json(args.cpu_description) if args.cpu_description else None,
            capture_scope=_json(args.capture_scope) if args.capture_scope else None,
            anchors=tuple(args.anchor) if args.anchor else (3398,),trace_memory=args.tracemalloc)
    except (DomainError,TraceDecodeError,OSError,ValueError) as exc:
        print(json.dumps({'status':'error','code':getattr(exc,'code','integrity_error'),'reason':str(exc)}),file=sys.stderr);return 2
    print(json.dumps({'status':result['status'],'events':result['events'],'candidate':result['candidate_attribution_counts'],
        'app_metrics_eligible':False,'device_commands':False}))
    return 0

if __name__=='__main__':raise SystemExit(main())
