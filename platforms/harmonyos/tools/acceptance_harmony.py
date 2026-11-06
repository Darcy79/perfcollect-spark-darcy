"""Generate the matrix, run an explicitly prepared batch test, or review evidence."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import threading
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'src'))
from perfcollectharmony.acceptance import test_plan, evaluate_capture, evaluate_matrix
from perfcollectharmony.controller import CaptureController
from perfcollectharmony.hdc import HdcClient, find_hdc
from perfcollectharmony.session import run_session
from perfcollectharmony.web import make_server


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x',encoding='utf-8') as handle:
        json.dump(value,handle,ensure_ascii=False,indent=2)


def run_prepared(args):
    """No app lifecycle/device mutations. Existing directories are rejected."""
    from perfcollectharmony.sampling import build_command
    build_command(args.package,10)
    args.output.mkdir(parents=True,exist_ok=False)
    write_json(args.output/'test-plan.json',test_plan())
    write_json(args.output/'run-request.json',{'package':args.package,'connect_key':args.connect_key,
        'scenario':args.scenario,'duration_s':args.duration,'prepared_at':datetime.now(timezone.utc).isoformat(),
        'mode':'batch','independent_presentation_measurement':'not_collected'})
    with (args.output/'publication-observations.jsonl').open('x',encoding='utf-8') as publication:
        def runner(package,duration,rounds,key,hdc,stop):
            client=HdcClient(find_hdc(args.hdc));target=client.select_target(key)
            def progress(count,path,sample):
                controller._set_progress(count,path,sample)
                if sample is not None:
                    publication.write(json.dumps({'round':sample['round'],'sample_ts_ms':sample['ts'],
                        'host_received_monotonic_ns':sample['timing']['received_host_monotonic_ns'],
                        'host_published_monotonic_ns':sample['timing']['published_host_monotonic_ns'],
                        'not_a_browser_render_observation':True})+'\n');publication.flush()
            return run_session(client,target.connect_key,package,args.output/'captures',duration_s=0,
                chunk_rounds=rounds,stop_event=stop,on_progress=progress)
        controller=CaptureController(args.output/'captures',runner=runner)
        server=make_server(controller,args.output/'captures',port=0)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        base=f'http://127.0.0.1:{server.server_port}'
        def request(path,body=None):
            req=urllib.request.Request(base+path,data=None if body is None else json.dumps(body).encode(),headers={'Content-Type':'application/json'})
            with urllib.request.urlopen(req,timeout=30) as response:return json.load(response)
        started=time.monotonic();first_seen=stop_at=completed=None
        try:
            request('/api/start',{'package':args.package,'duration':0,'chunk_rounds':10,
                                 'connect_key':args.connect_key})
            with (args.output/'http-observations.jsonl').open('x',encoding='utf-8') as log:
                while time.monotonic()-started < args.duration+240:
                    at=time.monotonic();status=request('/api/status');runs=request('/api/runs');live=request('/api/latest')
                    log.write(json.dumps({'host_monotonic':at,'status':status,'runs':runs,
                        'live_count':len(live['points']),'host_cpu_seconds':time.process_time()})+'\n');log.flush()
                    if status['sample_count'] and first_seen is None:first_seen=at
                    if status['phase'] in ('complete','failed'):
                        completed=time.monotonic();break
                    if first_seen is not None and at-first_seen>=args.duration and stop_at is None:
                        stop_at=time.monotonic();request('/api/stop',{})
                    time.sleep(.1 if stop_at is not None else 2)
                else:
                    raise TimeoutError('acceptance watchdog expired; remote cleanup is unverified')
            write_json(args.output/'run-result.json',{'status':status,'wall_seconds':completed-started,
                'observed_stop_seconds':completed-stop_at if stop_at is not None else None,
                'stop_poll_seconds':.1,'remote_cleanup':'unverified','browser_presentation':'unverified'})
            if status.get('run_id'):
                path=args.output/'captures'/status['run_id']/'capture.jsonl'
                write_json(args.output/'quantitative-review.json',evaluate_capture(path))
            return 0 if status['phase']=='complete' else 2
        finally:
            controller.stop()
            deadline=time.monotonic()+90
            closed=controller.wait(1)
            while not closed and time.monotonic()<deadline:
                closed=controller.wait(1)
            server.shutdown();server.server_close();thread.join(5)
            if not closed:
                print('[ERROR] local worker still alive; remote task cleanup is unknown',file=sys.stderr)


def main(argv=None):
    parser=argparse.ArgumentParser(description='准入计划/显式准备的真机批次验收/只读证据复评')
    subs=parser.add_subparsers(dest='command',required=True)
    plan=subs.add_parser('plan');plan.add_argument('--out',type=Path,required=True)
    review=subs.add_parser('review');review.add_argument('--capture',type=Path,action='append',required=True)
    review.add_argument('--observations',type=Path);review.add_argument('--out',type=Path,required=True)
    run=subs.add_parser('run');run.add_argument('--package',required=True);run.add_argument('--connect-key',required=True)
    run.add_argument('--scenario',required=True);run.add_argument('--output',type=Path,required=True)
    run.add_argument('--duration',type=int,default=1800);run.add_argument('--hdc')
    run.add_argument('--device-ready',action='store_true',help='确认当前设备/应用/场景已准备且授权本次有限采集')
    args=parser.parse_args(argv)
    if args.command=='run' and (not args.device_ready or not 1<=args.duration<=7200):
        parser.error('run requires --device-ready and duration 1..7200; no device command executed')
    if args.command=='review' and args.observations and len(args.capture)!=1:
        parser.error('observations must be associated with exactly one capture')
    try:
        if args.command=='plan':write_json(args.out,test_plan())
        elif args.command=='review':
            observations=json.loads(args.observations.read_text(encoding='utf-8')) if args.observations else None
            results=[evaluate_capture(path,observations) for path in args.capture]
            write_json(args.out,{'runs':results,'matrix':evaluate_matrix(results),'admission':'not_established'})
        else:return run_prepared(args)
    except KeyboardInterrupt:
        print('[ERROR] interrupted; inspect artifacts and independently confirm remote cleanup',file=sys.stderr)
        return 130
    except (OSError,ValueError,RuntimeError) as exc:
        print(f'[ERROR] {exc}',file=sys.stderr);return 2
    return 0


if __name__=='__main__':raise SystemExit(main())
