"""Explicit N60 probe CLI. Default invocation never accesses a device."""
import argparse
import json
import os
from pathlib import Path
import sys
import threading
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from perfcollectharmony.adapter import HarmonyAdapter
from perfcollectharmony.hdc import CommandResult,spooled_runner
from perfcollectharmony.owned_probe import execute_owned_probe
from perfcollectharmony.stream_capture import StreamRequest


def synthetic_child(nonce,marker,scenario):
    """Local protocol simulator; its frames are NOT device ownership evidence."""
    identity='101 1:500 202 101:600'
    channel=sys.stdout if scenario=='merged' else sys.stderr
    print(f'PCH1 {nonce} READY {identity}',file=channel,flush=True)
    if scenario=='mismatch':print(f'PCH1 {nonce} READY 101 1:500 203 101:601',file=sys.stderr,flush=True)
    for i in range(60):
        if scenario=='source_failure' and i==22:raise SystemExit(7)
        if scenario=='idle_timeout' and i==22:time.sleep(30)
        if scenario=='disconnect' and i==22:
            print('[Fail] synthetic device disconnected',file=sys.stderr,flush=True)
            raise SystemExit(8)
        if Path(marker).exists():
            print(f'PCH1 {nonce} STOP_ACCEPTED {identity}',file=channel,flush=True)
            print(f'PCH1 {nonce} EXIT {identity} 143',file=channel,flush=True)
            return
        row={'timestamp':str(1000+i*1000),'ProcId':'123','ProcAppName':'org.example.probe',
            'ProcCpuUsage':'12.5','pss':'100000','TotalcpuUsage':'25','memTotal':'8000000','gpuPss':'10000'}
        if scenario=='optional_metrics':
            row.update(nativeHeapPss='4200',arktsHeapPss='800')
            if i!=1:
                row.update(fps='59',fpsJitters='16666666;;100000000;;300000000',refreshrate='120',
                    soc_thermal='40',networkUp='210',networkDown='918',gpu='41',gpuLoad='32.5',gpuFrequency='1000')
            else:
                row.update(fps='NA',gpuFrequency='NA')
        if scenario=='missing_values' and i==3:row.update(ProcCpuUsage='NA',pss='NA')
        if scenario=='target_changed' and i==22:row['ProcId']='456'
        if scenario=='target_exited' and i==22:
            row.update(ProcId='NA',ProcAppName='NA',ProcCpuUsage='NA',pss='NA')
        print(''.join(f'order:{n} {k}={v}\n' for n,(k,v) in enumerate(row.items())),end='',flush=True)
        time.sleep(.015)
    print('command exec finished!',flush=True)
    if scenario=='linger_after_finish':time.sleep(.2)
    print(f'PCH1 {nonce} EXIT {identity} 0',file=channel,flush=True)


def synthetic_inputs():
    request=StreamRequest('synthetic-owned-n60','SYNTHETIC','org.example.probe',123,rounds=60,
        timeout_s=15,idle_timeout_s=5,connection_generation='synthetic-only')
    ps=CommandResult(('synthetic','ps'),0,'u0 123 1 0 0 0 0 org.example.probe','',
        received_host_monotonic_ns=time.monotonic_ns())
    apps={'status':'complete','connect_key':'SYNTHETIC','apps':[{'package':request.package,'pids':[123]}],
        'evidence':{'processes':__import__('dataclasses').asdict(ps)}}
    help_response=CommandResult(('synthetic','help'),0,'-N times\n-PID process\n-c cpu\n-r memory\n','')
    return request,apps,help_response


def synthetic_transport(marker,scenario='normal',actions=None):
    def run(client,request,nonce,path,*,on_owner,**kwargs):
        def stop(_):
            owner=on_owner()
            if owner is None:raise ValueError('stop refused: missing/changed owned identity')
            if actions is not None:actions.append(owner)
            if scenario=='control_failure':raise OSError('synthetic control channel failed')
            Path(marker).write_text('stop synthetic child',encoding='utf-8')
        return spooled_runner((sys.executable,str(Path(__file__).resolve()),'--synthetic-child',nonce,
            str(marker),scenario),request.timeout_s,path,on_stop=stop,stop_grace_s=2,**kwargs)
    return run


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--offline-demo',action='store_true')
    mode.add_argument('--execute-owned-n60-probe',action='store_true')
    parser.add_argument('--output',type=Path,required=True,help='new exclusive experiment directory')
    parser.add_argument('--hdc');parser.add_argument('--request-json',type=Path)
    parser.add_argument('--stop-after',type=int,default=35)
    parser.add_argument('--offline-scenario',choices=('normal','mismatch','merged'),default='normal')
    args=parser.parse_args(argv)
    if args.execute_owned_n60_probe and (not args.hdc or not args.request_json):
        parser.error('device experiment requires --hdc and --request-json')
    args.output.mkdir(parents=True,exist_ok=False)
    if args.offline_demo:
        request,apps,help_response=synthetic_inputs();client=None
        transport=synthetic_transport(args.output/'synthetic-stop',args.offline_scenario)
    else:
        request=StreamRequest(**json.loads(args.request_json.read_text(encoding='utf-8')))
        request.validate()
        if request.rounds!=60:parser.error('only explicit N60 accepted')
        adapter=HarmonyAdapter.bounded(args.hdc);client=adapter.client
        client.select_target(request.connect_key)
        apps=adapter.apps(request.connect_key)
        help_response=client.shell(request.connect_key,'SP_daemon --help',timeout_s=10)
        transport=None
    stop=threading.Event()
    # Dedicated JSONL protocol: fsync before returning the synchronous ACK.
    with (args.output/'events.jsonl').open('x',encoding='utf-8') as target:
        def emit(event):
            target.write(json.dumps(event,ensure_ascii=False)+'\n');target.flush();os.fsync(target.fileno())
            return {'durable':True}
        result=execute_owned_probe(client,request,args.output/'raw',emit,apps_response=apps,
            help_response=help_response,authorized=True,stop_event=stop,stop_after=args.stop_after,transport=transport)
    result['evidence_origin']='local_synthetic' if args.offline_demo else 'device_probe'
    (args.output/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({'status':result['status'],'sample_count':result['sample_count'],
        'remote_cleanup':result['remote_cleanup'],'evidence_origin':result['evidence_origin']},ensure_ascii=False))
    return 0 if result['status'] in ('stopped','complete') else 2


if __name__=='__main__':
    if len(sys.argv)>1 and sys.argv[1]=='--synthetic-child':synthetic_child(*sys.argv[2:])
    else:raise SystemExit(main())
