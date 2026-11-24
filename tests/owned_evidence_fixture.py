"""Small synthetic owned-spool bundle; never uses a device backend."""
import copy
import hashlib
import json
from pathlib import Path
from platform_capture import read_events, FORMAT


def write_owned_report(root, segment_count=1):
    root=Path(root);root.mkdir(parents=True,exist_ok=True)
    folder=root/'owned-raw';folder.mkdir()
    raw=b'synthetic raw stdout\n'
    digest=hashlib.sha256(raw).hexdigest()
    with (folder/'segments.jsonl').open('w',encoding='utf-8') as index:
        for i in range(segment_count):
            segment={'segment_id':i,'offset':i*len(raw),'bytes':len(raw),'sha256':digest,
                     'stream':'stdout','received_host_monotonic_ns':100+i}
            index.write(json.dumps(segment)+'\n')
    size=len(raw)*segment_count
    manifest={'format':'harmony-raw-spool-v1','physical_raw_bytes':size,'indexed_raw_bytes':size,
              'outcome':{'raw_complete':True}}
    (folder/'raw.bin').write_bytes(raw*segment_count)
    (folder/'manifest.json').write_text(json.dumps(manifest),encoding='utf-8')
    archive={'format':'harmony-owned-spool-archive-v1','directory':'owned-raw','session_id':'owned-test',
             'source_directory':'Z:/unavailable/original/location','raw_complete':True,
             'physical_raw_bytes':size,'indexed_raw_bytes':size,'files':[]}
    for name in ('raw.bin','segments.jsonl','manifest.json'):
        data=(folder/name).read_bytes()
        archive['files'].append({'file':'owned-raw/'+name,'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest()})
    fixture=list(read_events(Path(__file__).parent/'fixtures/harmony_adapter_synthetic.jsonl'))
    info=copy.deepcopy(next(e for e in fixture if e['event']=='session_info'))
    point=copy.deepcopy(next(e for e in fixture if e['event']=='sample_batch'))
    end=copy.deepcopy(next(e for e in fixture if e['event']=='session_end'))
    info['payload']['capture_mode']='controlled_app_owned_n60'
    ref={'format':'harmony-owned-spool-ref-v1','directory':'owned-raw','raw_file':'owned-raw/raw.bin',
         'index_file':'owned-raw/segments.jsonl','through_segment':segment}
    point['payload']['samples']=point['payload']['samples'][:1]
    point['payload']['raw_evidence']={'text':json.dumps({'owned_spool_ref':ref}),'owned_spool_ref':ref}
    end['payload'].update(sample_count=1,batch_count=1,spool_archive=archive)
    rows=[{'event':'meta','format':FORMAT,'session_id':'owned-test','platform':'harmonyos','execution':'synthetic'}]
    for seq,e in enumerate((info,point,end)):
        e['session_id']='owned-test';e['event_seq']=seq;rows.append(e)
    report=root/'capture.jsonl'
    report.write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in rows),encoding='utf-8')
    return report,rows
