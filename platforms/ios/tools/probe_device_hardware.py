"""One explicit, read-only hardware/system metadata probe with a parent deadline."""
import argparse
import asyncio
import contextlib
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))

async def read_owned(info,guard,*,timeout=4,queries=None):
    from perfcollectios.app_sync_diagnostic import encode_sdk,json_bytes
    if type(timeout) not in (int,float) or not 0<timeout<=4:
        raise ValueError('Read timeout must be within four seconds')
    if queries is None:queries=[]
    for selector,method in (('systemInformation',info.system_information),('hardwareInformation',info.hardware_information)):
        start=time.perf_counter_ns()
        async with asyncio.timeout(timeout):value=await guard(method())
        if type(value) is not dict:raise ValueError('Metadata reply must be a mapping')
        raw=encode_sdk(value)
        json_bytes(raw,256*1024)
        keys=sorted(key for key in value if type(key) is str and len(key)<=128)[:128]
        queries.append({'selector':selector,'elapsed_ns':time.perf_counter_ns()-start,
            'raw_sdk_decoded':raw,'field_names':keys,
            'memory_candidate_fields':[key for key in keys if any(part in key.lower() for part in ('mem','ram','page','phys'))]})
    return queries

async def execute(request):
    from perfcollectios.dvt_api import PmdDvtSDK
    from perfcollectios.rsd_route import version_route,validate_rsd
    from perfcollectios.app_sync_diagnostic import json_bytes
    sdk=PmdDvtSDK()
    resources=[]
    result={'format':'ios-device-hardware-probe-v1','status':'failed','queries':[],
        'ram_total_bytes':None,'ram_unit_status':'unverified','cleanup':[]}
    async def call(coro):
        async with asyncio.timeout(4):return await sdk.budget.guard(coro)
    try:
        async with asyncio.timeout(20):
            client=await call(sdk.connect(serial=request['device_id'],connection_type='USB',autopair=False,pair_timeout=0))
            resources.append(('lockdown',client.close))
            if client.udid!=request['device_id'] or client.paired is not True:
                raise ValueError('Selected trusted USB identity required')
            if getattr(getattr(client.service,'mux_device',None),'connection_type',None)!='USB':
                raise ValueError('Selected transport must be USB')
            if await call(client.get_developer_mode_status()) is not True:raise ValueError('Developer mode required')
            provider=client
            if version_route(client.all_values,'auto')['route']=='windows_usb_rsd_coredevice':
                owner=sdk.rsd_owner(client)
                resources.append(('rsd',owner.aclose))
                provider=await call(owner.aopen())
                validate_rsd(provider,request['device_id'],client.all_values)
            dvt=sdk.dvt(provider)
            resources.append(('dvt',dvt.close))
            await call(dvt.connect())
            info=sdk.device_info(dvt)
            resources.append(('deviceinfo',info.close))
            await call(info.connect())
            await read_owned(info,sdk.budget.guard,queries=result['queries'])
            result['status']='completed'
    except Exception as exc:result['error_type']=type(exc).__name__
    finally:
        for name,close in reversed(resources):
            try:
                async with asyncio.timeout(2):await close()
                result['cleanup'].append({'resource':name,'status':'closed'})
            except Exception as exc:
                result['cleanup'].append({'resource':name,'status':'failed','error_type':type(exc).__name__})
                result['status']='failed'
    path=Path(request['output'])/'raw-hardware.json'
    raw=json_bytes(result,600*1024)
    with path.open('xb') as stream:stream.write(raw)
    return {'format':result['format'],'status':result['status'],'ram_total_bytes':None,'ram_unit_status':'unverified',
        'queries':[{key:value for key,value in row.items() if key!='raw_sdk_decoded'} for row in result['queries']],
        'error_type':result.get('error_type'),'raw_sha256':hashlib.sha256(raw).hexdigest()}

def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute',action='store_true')
    parser.add_argument('--device-id')
    parser.add_argument('--output')
    parser.add_argument('--worker',help=argparse.SUPPRESS)
    args=parser.parse_args(argv)
    if args.worker:
        if not args.execute:parser.error('worker requires explicit --execute')
        request=json.loads(Path(args.worker).read_bytes())
        with contextlib.redirect_stdout(sys.stderr):result=asyncio.run(execute(request))
        print(json.dumps(result,ensure_ascii=True))
        return 0 if result['status']=='completed' else 2
    if not args.execute:
        print(json.dumps({'execute':False,'device_calls':0,'queries':['systemInformation','hardwareInformation'],
            'per_query_timeout_s':4,'work_timeout_s':20,'parent_timeout_s':30,'ram_unit_status':'unverified'}))
        return 0
    if not args.device_id or not args.output:parser.error('--device-id and a fresh --output directory are required')
    root=Path(args.output).resolve()
    root.mkdir(parents=True,exist_ok=False)
    request=root/'request.json'
    request.write_text(json.dumps({'device_id':args.device_id,'output':str(root)}),encoding='utf-8')
    try:
        # Child owns USB/RSD/DVT; the parent owns its hard lifetime.
        process=subprocess.run([sys.executable,str(Path(__file__).resolve()),'--execute','--worker',str(request)],
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=30)
        result=json.loads(process.stdout)
    except subprocess.TimeoutExpired:
        result={'status':'parent_timeout','ram_total_bytes':None,'ram_unit_status':'unverified',
            'cleanup':'child killed and reaped; remote cleanup unknown'}
    except (ValueError,OSError):result={'status':'worker_failed','ram_total_bytes':None,'ram_unit_status':'unverified'}
    print(json.dumps(result,ensure_ascii=True,indent=2))
    return 0 if result.get('status')=='completed' else 2

if __name__=='__main__':raise SystemExit(main())
