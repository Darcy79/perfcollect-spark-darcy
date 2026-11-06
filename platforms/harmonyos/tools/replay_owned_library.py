"""Offline only: actual public receiver + owned library + local synthetic pipe.

No device discovery, process inventory or HDC execution; public source is read
only and never imported into production Harmony modules.
"""
from dataclasses import asdict
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import sys
import threading

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'));sys.path.insert(0,str(ROOT))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.raw_spool import verify_owned_spool_archive
from tools.probe_owned_n60 import synthetic_inputs,synthetic_transport


def load_public_receiver(public_root):
    path=Path(public_root)/'collector/platform_capture.py'
    digest=hashlib.sha256(path.read_bytes()).hexdigest()
    spec=importlib.util.spec_from_file_location('owned_offline_public_receiver',path)
    module=importlib.util.module_from_spec(spec)
    previous=sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode=True;spec.loader.exec_module(module)
    finally:sys.dont_write_bytecode=previous
    return module,path,digest


def replay_cases(public_root,output):
    receiver_module,source_path,source_before=load_public_receiver(public_root)
    output=Path(output);output.mkdir(parents=True,exist_ok=False)
    summaries=[]
    for case,scenario,stop_count in (('stop35','normal',35),('natural60','normal',None),
                                      ('source_failure','source_failure',None),('identity_changed','mismatch',35)):
        directory=output/case;directory.mkdir()
        request,apps,help_response=synthetic_inputs()
        adapter=HarmonyAdapter.bounded('synthetic-no-device-executable')
        preparation=adapter.prepare_app_owned(apps,case,request.connect_key,request.package,
            selected_pid=request.pid,help_response=help_response,connection_generation=request.connection_generation,
            timeout_s=request.timeout_s,idle_timeout_s=request.idle_timeout_s)
        report=directory/'report.jsonl';stop=threading.Event();actions=[];transport_calls=0;first_running=None
        receiver=receiver_module.BatchReceiver(report,case,'harmonyos',execution='local_synthetic_owned_library')
        transport=synthetic_transport(directory/'stop.marker',scenario,actions)
        def counted_transport(*args,**kwargs):
            nonlocal transport_calls
            transport_calls+=1;return transport(*args,**kwargs)
        def emit(event):
            nonlocal first_running
            ack=receiver.emit(event)
            if event['event']=='sample_batch':
                if first_running is None:first_running=event['payload']['round_observation']['local_process_running_at_read']
                if stop_count==receiver.count:stop.set()
            return ack
        try:
            result=adapter.collect_app_owned(preparation,emit,stop,spool_directory=directory/'owned-raw',
                apps_response=apps,help_response=help_response,authorized=True,allow_unverified_remote_stop=True,
                transport=counted_transport)
        finally:receiver.close()
        events=list(receiver_module.read_events(report));terminal=events[-1]['payload']
        samples=[s for event in events if event.get('event')=='sample_batch' for s in event['payload']['samples']]
        if not (len(samples)==result.sample_count==terminal['sample_count']):raise AssertionError('ACK/history count mismatch')
        if transport_calls!=1 or first_running is not True:raise AssertionError('single live transport delivery failed')
        if case=='stop35' and (result.status!='cancelled' or result.sample_count!=35 or len(actions)!=1):
            raise AssertionError('Event did not drive owned stop35')
        if case=='natural60' and (result.status!='complete' or result.sample_count!=60 or actions):
            raise AssertionError('finite source end mismatch')
        if case=='source_failure' and (result.status!='failed' or not 0<result.sample_count<30):
            raise AssertionError('source failure lost confirmed prefix')
        if case=='identity_changed' and (result.status!='failed' or result.sample_count!=35 or actions):
            raise AssertionError('identity mismatch signaled or lost confirmed prefix')
        archive=terminal['spool_archive'];verify_owned_spool_archive(directory/'owned-raw',archive,case)
        # Simulate portable history/export: relocate report and all three raw
        # files, then verify using only saved metadata, no adapter/device calls.
        history=directory/'history';history.mkdir()
        shutil.copyfile(report,history/'report.jsonl')
        shutil.copytree(directory/'owned-raw',history/'owned-raw')
        saved=list(receiver_module.read_events(history/'report.jsonl'))
        verify_owned_spool_archive(history/'owned-raw',saved[-1]['payload']['spool_archive'],case)
        summary={'case':case,**asdict(result),'transport_calls':transport_calls,'owned_stop_actions':len(actions),
            'first_point_while_local_process_running':first_running,'history_sample_count':len(samples),
            'remote_cleanup':terminal['remote_cleanup'],'device_qualification':terminal['device_qualification'],
            'archive_files':archive['files'],'history_relocated_verified':True,'evidence_origin':'local_synthetic'}
        (directory/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
        summaries.append(summary)
    if hashlib.sha256(source_path.read_bytes()).hexdigest()!=source_before:raise AssertionError('public receiver source changed')
    manifest={'public_source':str(source_path),'public_source_sha256':source_before,'public_source_unchanged':True,
        'evidence_origin':'local_synthetic','cases':summaries}
    (output/'summary.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
    return manifest


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--public-root',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args(argv)
    manifest=replay_cases(args.public_root,args.output)
    print(json.dumps([{k:c[k] for k in ('case','status','sample_count','owned_stop_actions','history_relocated_verified')}
                      for c in manifest['cases']],ensure_ascii=False))
    return 0


if __name__=='__main__':raise SystemExit(main())
