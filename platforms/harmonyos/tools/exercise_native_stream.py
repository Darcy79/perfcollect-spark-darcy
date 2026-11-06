"""Offline native producers -> actual stream API -> read-only public receiver."""
from dataclasses import asdict, replace
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import threading

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'));sys.path.insert(0,str(ROOT/'tests'))
from test_native_stream_capture import prepared, NativeProducer, setup_ready, PACKAGE
from perfcollectharmony.hdc import bounded_runner
from perfcollectharmony.stream_capture import StreamRequest
from perfcollectharmony.adapter import HarmonyAdapter
from build_reliability_fixtures import sample_expectations


def run(public_source,output):
    output=Path(output).resolve(); source=Path(public_source).resolve()
    if not output.is_relative_to(ROOT/'docs-local') or output.is_relative_to(source):
        raise ValueError('new own docs-local output required; public source read-only')
    path=source/'collector/platform_capture.py'; before=hashlib.sha256(path.read_bytes()).hexdigest()
    old_bytecode=sys.dont_write_bytecode;sys.dont_write_bytecode=True
    try:
        spec=importlib.util.spec_from_file_location('readonly_native_stream_receiver',path)
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    finally:sys.dont_write_bytecode=old_bytecode
    output.mkdir(parents=True,exist_ok=False);cases=[]
    for scenario in ('normal','first_pid','later_pid','clock','malformed','partial','timeout','cancel','sink_failure','local_pipe'):
        adapter,request,apps,help_response,ready=setup_ready()
        request=replace(request,session_id='native-'+scenario);stop=threading.Event();events=[];raised=None
        producer=NativeProducer(scenario,one_chunk=scenario in ('later_pid','clock','malformed'))
        if scenario=='local_pipe':
            def producer(argv,timeout,budget,**kwargs):
                count=int(argv[-1].split()[2])
                code=("import os,time,sys; n=int(sys.argv[1]); "
                    "exec(\"for i in range(n):\\n s=f'order:0 timestamp={1000+i*1000}\\\\norder:1 ProcId=123\\\\norder:2 ProcAppName="+PACKAGE+
                    "\\\\norder:3 ProcCpuUsage=12.5\\\\norder:4 pss=100000\\\\n'; os.write(1,s.encode()); time.sleep(0.2)\"); "
                    "os.write(1,b'command exec finished!\\n')")
                result=bounded_runner((sys.executable,'-c',code,str(count)),timeout,budget,**kwargs)
                return replace(result,argv=tuple(argv))
            # This probe uses the same real local native stdout producer, not Testing and not simulated arrival times.
            probe_request=replace(request,session_id='probe-'+request.session_id)
            probe_receiver=module.BatchReceiver(output/'local_pipe.probe.history.jsonl',probe_request.session_id,'harmonyos',execution='synthetic')
            try:
                ready=adapter.probe_stream(probe_request,probe_receiver.emit,stop,apps_response=apps,help_response=help_response,
                    authorized=True,runner=producer)
            finally:probe_receiver.close()
            if ready['status']!='ready_for_finite_stream':raise ValueError('local native probe failed')
        receiver=module.BatchReceiver(output/(scenario+'.history.jsonl'),request.session_id,'harmonyos',execution='synthetic')
        def emit(event):
            event['execution']='synthetic_native_stream'
            if scenario=='sink_failure' and event['event']=='sample_batch':raise OSError('synthetic receiver unavailable')
            ack=receiver.emit(event);events.append(event)
            if scenario=='cancel' and event['event']=='sample_batch':stop.set()
            return ack
        try:
            try:
                result=adapter.collect_stream(request,emit,stop,apps_response=apps,help_response=help_response,
                    readiness=ready,allow_unverified_remote_stop=True,runner=producer)
            except OSError as exc: raised=type(exc).__name__;result=None
        finally:receiver.close()
        saved=list(module.read_events(output/(scenario+'.history.jsonl')))[1:]
        if saved!=json.loads(json.dumps(events)):raise ValueError('durable events changed')
        expected=sample_expectations(events)
        expected.update({'case':scenario,'raised':raised,'result':asdict(result) if result else None,
            'history_events_equal':True,'readiness':ready,'execution':'synthetic_native_stream'})
        with (output/(scenario+'.events.jsonl')).open('x',encoding='utf-8') as stream:
            for event in events:stream.write(json.dumps(event,ensure_ascii=False)+'\n')
        with (output/(scenario+'.expected.json')).open('x',encoding='utf-8') as stream:json.dump(expected,stream,indent=2)
        cases.append(expected)
    if hashlib.sha256(path.read_bytes()).hexdigest()!=before:raise ValueError('public source changed during audit')
    manifest={'cases':cases,'public_receiver_sha256':before,'device_commands_executed':False,'execution':'synthetic_native_stream',
        'source_sha256':{name:hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in (
            'src/perfcollectharmony/stream_capture.py','src/perfcollectharmony/incremental.py',
            'src/perfcollectharmony/hdc.py','src/perfcollectharmony/adapter.py','tools/exercise_native_stream.py')}}
    with (output/'manifest.json').open('x',encoding='utf-8') as stream:json.dump(manifest,stream,indent=2)
    print('[PASS]',len(cases),'native API/public receiver cases;',sum(c['sample_count'] for c in cases),'durable samples')
    return manifest


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='原生SP格式fake producer→真实增量API→公共接收器，只读导入公共源码')
    parser.add_argument('--public-source',type=Path,required=True);parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args();run(args.public_source,args.out)
