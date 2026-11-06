"""Explicit native PID probe/capture; plan-only unless execute AND authorized."""
import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import signal
import sys
import threading
import uuid

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.hdc import build_pid_stream_command
from perfcollectharmony.stream_capture import StreamRequest


def main(argv=None):
    parser=argparse.ArgumentParser(description='原生SP精确PID有限增量探针/采集；默认只显示计划')
    parser.add_argument('mode',choices=('probe','capture'))
    parser.add_argument('--device',required=True);parser.add_argument('--package',required=True)
    parser.add_argument('--pid',type=int,required=True);parser.add_argument('--process-name')
    parser.add_argument('--rounds',type=int,default=30);parser.add_argument('--hdc')
    parser.add_argument('--connection-generation',required=True,help='caller connection token; replace after reset/reconnect')
    parser.add_argument('--out',type=Path,required=True);parser.add_argument('--readiness',type=Path)
    parser.add_argument('--execute',action='store_true');parser.add_argument('--authorized',action='store_true')
    parser.add_argument('--allow-unverified-remote-stop',action='store_true')
    args=parser.parse_args(argv)
    request=StreamRequest(str(uuid.uuid4()),args.device,args.package,args.pid,
        rounds=args.rounds,process_name=args.process_name,connection_generation=args.connection_generation)
    request.validate()
    if not args.execute:
        print(json.dumps({'execution':'plan_only','readiness':'probe_required','mode':args.mode,
            'command':build_pid_stream_command(request.pid,5 if args.mode=='probe' else request.rounds),
            'requested_window_rounds':request.rounds,'device_commands_executed':False},ensure_ascii=False))
        return 0
    if not args.authorized or not args.hdc: parser.error('--execute requires --authorized and explicit --hdc')
    output=args.out.resolve()
    if not output.is_relative_to(ROOT/'docs-local') or output==ROOT/'docs-local':
        raise ValueError('new output under this checkout docs-local required')
    readiness=json.loads(args.readiness.read_text(encoding='utf-8')) if args.readiness else None
    if args.mode=='capture' and readiness is None: parser.error('capture requires --readiness from current successful probe')
    output.mkdir(parents=True,exist_ok=False)
    def save(name,data):
        with (output/name).open('x',encoding='utf-8') as stream:json.dump(data,stream,ensure_ascii=False,indent=2)
    stop=threading.Event();old_signal=signal.signal(signal.SIGINT,lambda *_:stop.set())
    try:
        adapter=HarmonyAdapter.bounded(args.hdc)
        apps=adapter.apps(args.device,stop_event=stop,include_labels=False);save('apps.json',apps)
        if apps.get('status')!='complete': raise RuntimeError('fresh apps failed; no SP launch')
        ps=apps['evidence']['processes']['stdout']
        if any('SP_daemon' in line.split()[7:] or (len(line.split())>=8 and line.split()[7].endswith('/SP_daemon')) for line in ps.splitlines()):
            raise RuntimeError('existing SP_daemon observed; do not compete with Testing or another owner')
        help_response=adapter.client.shell(args.device,'SP_daemon --help',timeout_s=10)
        save('help.json',asdict(help_response));save('request.json',asdict(request))
        with (output/'events.jsonl').open('x',encoding='utf-8') as stream:
            def emit(event):
                stream.write(json.dumps(event,ensure_ascii=False,allow_nan=False,separators=(',',':'))+'\n')
                stream.flush();os.fsync(stream.fileno());return {'durable':True}
            if args.mode=='probe':
                state=adapter.probe_stream(request,emit,stop,apps_response=apps,help_response=help_response,authorized=True)
                save('readiness.json',state);print(json.dumps(state,ensure_ascii=False))
                return 0 if state['status']=='ready_for_finite_stream' else 2
            result=adapter.collect_stream(request,emit,stop,apps_response=apps,help_response=help_response,
                readiness=readiness,allow_unverified_remote_stop=args.allow_unverified_remote_stop)
            save('result.json',asdict(result));print(json.dumps(asdict(result),ensure_ascii=False))
            return 0 if result.status=='complete' else 2
    finally:
        signal.signal(signal.SIGINT,old_signal)


if __name__=='__main__':raise SystemExit(main())
