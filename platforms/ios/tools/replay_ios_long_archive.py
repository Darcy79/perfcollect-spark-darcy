"""Offline, bounded re-derivation of one confirmed continuous Activity archive."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))


def replay(source,output):
    from perfcollectios.activity_long_capture import LongOutput,PROFILE
    source=source.resolve()
    manifest=json.loads((source/'manifest.json').read_bytes())
    confirmed=manifest['durability'];points=[]
    output.mkdir(exist_ok=False)
    sink=LongOutput(output,manifest['target_pid'],lambda p:points.append(p['value']) or True)
    offset=sequence=0
    try:
        with (source/'payloads.bin').open('rb') as raw,(source/'payloads.jsonl').open('rb') as index:
            while index.tell()<confirmed['confirmed_index_bytes']:
                line=index.readline(64*1024+1)
                if len(line)>64*1024 or not line.endswith(b'\n') or index.tell()>confirmed['confirmed_index_bytes']:
                    raise ValueError('Index confirmation/record bound')
                row=json.loads(line);sequence+=1
                if row['seq']!=sequence:raise ValueError('Non-continuous source sequence')
                if row['kind']=='data':
                    ref=row['raw_ref']
                    if ref['file']!='payloads.bin' or ref['offset']!=offset or not 0<ref['length']<=PROFILE['message_bytes']:
                        raise ValueError('Invalid DATA reference')
                    payload=raw.read(ref['length']);offset+=len(payload)
                    if len(payload)!=ref['length'] or hashlib.sha256(payload).hexdigest()!=ref['sha256']:
                        raise ValueError('DATA hash/range mismatch')
                elif row['kind']=='plist':payload=row['decoded_payload']
                else:raise ValueError('Unknown message kind')
                sink.consume(sequence,row['kind'],payload,0)
        if offset!=confirmed['confirmed_DATA_bytes'] or sequence!=confirmed['confirmed_source_messages']:
            raise ValueError('Confirmed prefix mismatch')
        sink.finish();state=sink.snapshot()
        for key in ('confirmed_native_event_rows','confirmed_windows','argument_matches','argument_mismatches'):
            if state[key]!=confirmed[key]:raise ValueError('Re-derivation mismatch: '+key)
        with (source/'frame-windows.jsonl').open('rb') as saved:
            expected_values=[]
            for line in saved:
                if len(line)>64*1024:raise ValueError('Window record bound')
                point=json.loads(line)
                if point['selected_for_display']:expected_values.append(point['value'])
        if points!=expected_values:raise ValueError('Re-derived metric values differ')
        if sink.expected or sink.orphans:raise ValueError('Incomplete parameter joins')
        report={'device_operations':False,'continuous_C_replay':True,'source':str(source),
            'source_manifest_sha256':hashlib.sha256((source/'manifest.json').read_bytes()).hexdigest(),
            'durability':state,'values':points}
        (output/'replay-receipt.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
        return {'status':'verified','DATA_bytes':offset,'messages':sequence,'windows':len(points),'protocol_resets':state['protocol_resets']}
    finally:sink.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path);parser.add_argument('--output',type=Path)
    args=parser.parse_args()
    if args.source is None:print(json.dumps({'device_operations':False,'requires':'--source archive --output fresh-directory'}))
    elif args.output is None:parser.error('--output required')
    else:print(json.dumps(replay(args.source,args.output)))
