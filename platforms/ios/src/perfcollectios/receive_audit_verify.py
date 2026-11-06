"""Independent bounded reader: journal → original archive, reconstruct DATA DTX.

Decoded notifications have a separate hash domain; their original NS archive is
not reconstructed from decoded JSON. Never infers gaps from DTX identifiers.
"""
import hashlib
import json
from pathlib import Path
from .receive_audit import LIMITS


def sha(value):return hashlib.sha256(value).hexdigest()


def bounded_json(path,limit):
    if path.stat().st_size>limit:raise ValueError('JSON size bound')
    return json.loads(path.read_bytes())


def verify_receive_archive(audit_directory,source_directory):
    root=Path(audit_directory);source=Path(source_directory)
    summary=bounded_json(root/'receive-summary.json',LIMITS['summary_bytes'])
    manifest=bounded_json(source/'manifest.json',256*1024)
    durability=manifest.get('durability',manifest.get('durability_as_of_timeout',{}))
    limit=summary['journal']['confirmed_bytes']
    if not 0<=limit<=LIMITS['bytes']:raise ValueError('Journal byte bound')
    fragments={};links={};pending={};n=archives=DATA_bytes=reconstructed=0
    canonical_notifications=0;last_source_seq=0;layers={};active_header=None
    with (root/'receive-events.jsonl').open('rb') as journal,(source/'payloads.jsonl').open('rb') as index,(source/'payloads.bin').open('rb') as raw:
        while journal.tell()<limit:
            line=journal.readline(LIMITS['record_bytes']+1)
            if len(line)>LIMITS['record_bytes'] or not line.endswith(b'\n') or journal.tell()>limit:raise ValueError('Journal confirmed record range')
            row=json.loads(line);n+=1
            if row['n']!=n:raise ValueError('Audit record sequence missing/duplicated/reordered')
            event=row['event'];token=row.get('message')
            layers[event]=layers.get(event,0)+1
            if row.get('layer_seq')!=layers[event] or len(layers)>64:raise ValueError('Layer-local audit sequence missing/duplicated/reordered')
            if event=='fragment_header_read':
                if active_header is not None:raise ValueError('Previous fragment read unfinished')
                active_header=row
            elif event=='fragment_ready':
                if active_header is None or active_header['header_read']!=row['header_read']:raise ValueError('Fragment header→body link missing')
                if sha(bytes.fromhex(row['wire_header_hex'])[:32])!=active_header['minimum_header_sha256']:raise ValueError('Fragment minimum header SHA mismatch')
                active_header=None
                f=row['fragment']
                if f in fragments:raise ValueError('Duplicate local fragment token')
                fragments[f]=row
                if len(fragments)>LIMITS['fragment_groups']*LIMITS['fragments_per_message']+2:raise ValueError('Verifier fragment metadata residency')
            elif event=='reassembly_link':
                f=fragments.pop(row['fragment'],None)
                if f is None or f['fragment_body_sha256']!=row['sha256'] or f['actual_body_bytes']!=row['length']:
                    raise ValueError('Fragment→reassembly hash/length link mismatch')
                group=links.setdefault(token,[]);group.append((row,f))
                if len(group)>LIMITS['fragments_per_message'] or len(links)>LIMITS['fragment_groups']:raise ValueError('Verifier reassembly residency')
            elif event=='complete_DTX':
                group=links.pop(token,[])
                first=fragments.pop(row['first_fragment'],None)
                if first is not None:
                    if first['index']!=0 or first['count']<=1 or first['actual_body_bytes']!=0:raise ValueError('Unexpected unlinked first fragment')
                    if sha(bytes.fromhex(first['wire_header_hex']))!=first['wire_fragment_sha256']:raise ValueError('First fragment wire SHA')
                if len(group)!=row['fragment_links_count']:raise ValueError('Missing fragment links')
                if row['expects_tap']:
                    pending[token]={'complete':row,'links':group,'stages':[]}
                    if len(pending)>LIMITS['pending_messages']:raise ValueError('Verifier pending residency')
            elif event in ('channel_enqueued','handler_enter','tap_put_committed','tap_get','source_received') and token in pending:
                entry=pending[token];entry['stages'].append(event)
                if len(entry['stages'])>8:raise ValueError('Duplicate transition')
                if event=='tap_get':entry['tap']=row
                if event=='source_received':entry['source']=row
            elif event=='archive_committed':
                entry=pending.pop(token,None)
                if entry is None:raise ValueError('Archive has no complete DTX')
                if entry['stages']!=['channel_enqueued','handler_enter','tap_put_committed','tap_get','source_received']:
                    raise ValueError('Incomplete layer transition order')
                source_seq=row['source_seq']
                if source_seq!=last_source_seq+1:raise ValueError('Archive source sequence mismatch')
                last_source_seq=source_seq
                offset=index.tell();saved_line=index.readline(64*1024+1)
                if len(saved_line)>64*1024 or not saved_line.endswith(b'\n'):raise ValueError('Original index line bound')
                ref=row['index_ref']
                if ref['file']!='payloads.jsonl' or ref['offset']!=offset or ref['length']!=len(saved_line) or ref['sha256']!=sha(saved_line):raise ValueError('Original index reference mismatch')
                saved=json.loads(saved_line)
                if saved['seq']!=source_seq or saved['kind']!=row['kind']:raise ValueError('Original kind/sequence mismatch')
                if entry['source']['source_seq']!=source_seq:raise ValueError('Read→archive sequence link mismatch')
                if row['kind']=='data':
                    ref=saved['raw_ref']
                    if row['raw_ref']!=ref or ref['file']!='payloads.bin' or ref['offset']!=raw.tell() or not 0<=ref['length']<=1024**2:raise ValueError('Original DATA reference range')
                    payload=raw.read(ref['length'])
                    if len(payload)!=ref['length'] or sha(payload)!=ref['sha256']:raise ValueError('Original DATA SHA')
                    complete=entry['complete']
                    if complete['payload_sha256']!=sha(payload) or complete['payload_length']!=len(payload):raise ValueError('DTX payload→archive DATA mismatch')
                    for observed in (entry['tap'],entry['source']):
                        if observed['domain']!='Activity_DATA' or observed['sha256']!=sha(payload) or observed['length']!=len(payload):raise ValueError('Tap/source DATA hash mismatch')
                    if complete['aux_hex'] is None:raise ValueError('DATA aux not reconstructible')
                    assembled=bytes.fromhex(complete['payload_header_hex'])+bytes.fromhex(complete['aux_hex'])+payload
                    if sha(assembled)!=complete['raw_DTX_sha256'] or len(assembled)!=complete['raw_length']:raise ValueError('Reconstructed DTX SHA')
                    position=0
                    for link,fragment in entry['links']:
                        if link['offset']!=position:raise ValueError('Reassembly segment order/range')
                        body=assembled[position:position+link['length']];position+=len(body)
                        if sha(body)!=fragment['fragment_body_sha256']:raise ValueError('Original DATA→fragment body SHA')
                        if sha(bytes.fromhex(fragment['wire_header_hex'])+body)!=fragment['wire_fragment_sha256']:raise ValueError('Original DATA→wire fragment SHA')
                    if position!=len(assembled):raise ValueError('Incomplete reconstructed fragments')
                    DATA_bytes+=len(payload);reconstructed+=1
                else:
                    canonical=json.dumps(saved['decoded_payload'],ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode('utf-8')
                    for observed in (entry['tap'],entry['source']):
                        if observed['domain']!='decoded_notification_canonical_JSON' or observed['sha256']!=sha(canonical):raise ValueError('Decoded notification identity mismatch')
                    canonical_notifications+=1
                archives+=1
        index_bytes=index.tell()
    if n!=summary['journal']['confirmed_records']:raise ValueError('Confirmed audit count mismatch')
    complete=(not fragments and not links and not pending and active_header is None and archives==durability.get('confirmed_source_messages')
        and DATA_bytes==durability.get('confirmed_DATA_bytes') and index_bytes==durability.get('confirmed_index_bytes')
        and summary['journal']['reserved_records']==n)
    return {'device_operations':False,'status':'consistent_observed' if complete and summary['status']=='consistent_observed' else 'inconclusive',
        'scope':'recorded_fragment_to_original_Activity_DATA_only','sender_continuity':'unproven',
        'audit_records_verified':n,'archive_messages_verified':archives,'DATA_messages_wire_reconstructed':reconstructed,
        'DATA_bytes_verified':DATA_bytes,'decoded_notifications_verified':canonical_notifications,
        'notifications_original_NSArchive_reconstructed':False,'capture_status':manifest['status'],
        'receive_audit_status':summary['status'],'source_manifest_sha256':sha((source/'manifest.json').read_bytes())}
