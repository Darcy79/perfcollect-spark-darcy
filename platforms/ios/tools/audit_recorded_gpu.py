"""Audit already-saved Graphics counters; read-only, without SDK/device operations."""
import hashlib
import json
from pathlib import Path
import sys
from audit_saved_sysmon_lifecycle import decoded
from perfcollectios.graphics_gpu import utilization_metrics,APPLE_DEFINITION,APPLE_PERCENT
from perfcollectios.graphics_source import graphics_observation,GPU_FIELDS
from perfcollectios.stream_archive import verify_stream_archive

def main():
    root=(Path(__file__).resolve().parents[3]/'collector/output/ios')
    captures=[]
    for stamp in ('20261027_160041','20261027_161643'):
        directory=root/stamp
        before={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in directory.iterdir() if p.is_file()}
        manifest=json.loads(next(directory.glob('*.evidence.json')).read_text(encoding='utf-8'))
        checked=verify_stream_archive(directory,manifest['session_id'],references=manifest['references'])
        records=[json.loads(line) for line in (directory/checked['files'][0]['file']).read_bytes().splitlines()]
        events=[record for record in records if record['kind']=='graphics_raw_event']
        examples=[]; fields={field:{'values':[],'python_types':[],'missing':0} for field,_,_ in GPU_FIELDS}
        for event in events:
            raw=decoded(event['value']['raw_event'])
            observation=graphics_observation(raw,event['seq'],event['value']['host_observed_monotonic_ns'],{'sidecar_seq':event['seq']},warmup=False)
            interpretation=utilization_metrics(observation['metrics'],synthetic=False,source_version='pymobiledevice3/11.32.0')
            examples.append({'sidecar_seq':event['seq'],'metrics':interpretation})
            for field,_,_ in GPU_FIELDS:
                fields[field]['values'].append(raw.get(field)); fields[field]['python_types'].append(type(raw.get(field)).__name__)
                fields[field]['missing']+=field not in raw
        for field,data in fields.items():
            numeric=[v for v in data['values'] if type(v) in (int,float)]
            data.update(minimum=min(numeric),maximum=max(numeric),zeros=numeric.count(0),nulls=data['values'].count(None))
        assert before=={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in directory.iterdir() if p.is_file()}
        captures.append({'directory':str(directory),'source_sha256':before,'archive':checked,'fields':fields,'interpretation_replay':examples})
    result={'device_commands':False,'source_files_unchanged':True,'sources':[APPLE_DEFINITION,APPLE_PERCENT],
        'conclusion':'Opt-in Apple-named percentage utilization, unchanged native scale, device/engine scope, source_defined_unverified. Historical definition mapped to observed exact names; current iOS26 driver window/calibration not established.',
        'observed_limitations':'20 events have no zero/null/missing GPU fields and no native time fields; these behaviors are covered only by synthetic tests, not real samples.',
        'captures':captures}
    destination=Path('docs-local/ios-gpu-source-review-20261027.json')
    with destination.open('x',encoding='utf-8') as output: json.dump(result,output,ensure_ascii=False,indent=2)
    print(json.dumps({'captures':len(captures),'events':sum(len(c['interpretation_replay']) for c in captures),'new_device_commands':False}))

if __name__=='__main__': main()
