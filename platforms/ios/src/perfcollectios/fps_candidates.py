"""Bounded offline candidate pages and explicit PID/emitter selection.

No service/provider construction, CPU ranking or inferred miniapp ownership.
"""
import base64
from collections import Counter
import hashlib
import json
import math
from pathlib import Path

RAW_BYTES=256*1024
REPORT_BYTES=4*1024**2
PAGE_BYTES=64*1024
MAX_PIDS=4


def packed(value):
    return json.dumps(value,ensure_ascii=False,allow_nan=False,sort_keys=True,separators=(',',':')).encode('utf-8')


def digest(value):return hashlib.sha256(packed(value)).hexdigest()


def read_json(path,limit):
    with Path(path).open('rb') as stream:raw=stream.read(limit+1)
    if len(raw)>limit:raise ValueError('Candidate input exceeds byte limit')
    return json.loads(raw)


def process_fields(row):
    """Display only absolute iOS paths as paths; retain realAppName verbatim."""
    path=source=None
    for key in ('path','execPath','executablePath','realAppName'):
        value=row.get(key)
        if type(value) is str and value.startswith('/') and not value.startswith('//') and not any(c in value for c in ('\x00','\r','\n')):
            path,source=value,key;break
    return {'name':row.get('name') if type(row.get('name')) is str else None,
            'path':path,'path_source':source,
            'realAppName':row.get('realAppName') if type(row.get('realAppName')) is str else None}


def decode_snapshot(value):
    nodes=0
    def visit(item,depth=0):
        nonlocal nodes
        nodes+=1
        if nodes>20000 or depth>32:raise ValueError('Candidate snapshot node/depth limit')
        if item is None or type(item) in (str,int,bool):return item
        if type(item) is float:
            if not math.isfinite(item):raise ValueError('Nonfinite snapshot value')
            return item
        if type(item) is list:return [visit(x,depth+1) for x in item]
        if type(item) is not dict:raise ValueError('Unknown snapshot value')
        kind=item.get('$type')
        if kind=='dict':
            result={}
            for pair in item['items']:
                if type(pair) is not list or len(pair)!=2:raise ValueError('Invalid tagged dictionary')
                key,val=visit(pair[0],depth+1),visit(pair[1],depth+1)
                if type(key) not in (str,int,bool) or key in result:raise ValueError('Duplicate/invalid snapshot key')
                result[key]=val
            return result
        if kind in ('NSMutableArray','list','tuple'):return [visit(x,depth+1) for x in item['items']]
        if kind=='bytes':return base64.b64decode(item['base64'],validate=True)
        if kind in ('NSDate','NSUUID'):return {k:visit(v,depth+1) for k,v in item.items()}
        if kind is not None:raise ValueError('Unsupported snapshot tag: '+str(kind))
        return {k:visit(v,depth+1) for k,v in item.items()}
    return visit(value)


def page_rows(rows,snapshot,*,query='',cursor=None,page_size=25):
    if type(page_size) is not int or not 1<=page_size<=50:raise ValueError('Page size must be 1..50')
    if type(query) is not str or len(query)>128:raise ValueError('Query must be <=128 characters')
    query=query.casefold().strip();qhash=digest(query)[:16]
    filtered=[r for r in rows if not query or query in ' '.join(str(r.get(k) or '') for k in
              ('pid','name','path','realAppName','identifier_hex','metadata_name','object_id')).casefold()]
    offset=0
    if cursor is not None:
        if type(cursor) is not str:raise ValueError('Invalid cursor')
        parts=cursor.split(':')
        if len(parts)!=3 or parts[0]!=snapshot or parts[1]!=qhash or not parts[2].isdigit():raise ValueError('Stale snapshot/query cursor')
        offset=int(parts[2])
    if offset>len(filtered):raise ValueError('Cursor outside page')
    selected=filtered[offset:offset+page_size];end=offset+len(selected)
    result={'snapshot_id':snapshot,'total':len(rows),'matched':len(filtered),'offset':offset,'rows':selected,
            'next_cursor':snapshot+':'+qhash+':'+str(end) if end<len(filtered) else None}
    if len(packed(result))>PAGE_BYTES:raise ValueError('Page exceeds 64KiB; use a smaller page size')
    return result


class ProcessCatalog:
    def __init__(self,rows,bound_pid,ref,*,app_id=None):
        if type(rows) is not list or len(rows)>4096:raise ValueError('Invalid bounded process snapshot')
        self.raw=rows;self.bound_pid=bound_pid;self.ref=ref;self.app_id=app_id
        self.snapshot=ref['sha256'];self.rows=[]
        counts=Counter(r.get('pid') for r in rows if type(r) is dict and type(r.get('pid')) is int)
        for index,row in enumerate(rows):
            if type(row) is not dict:raise ValueError('Process row is not a mapping')
            pid=row.get('pid');valid=type(pid) is int and 0<pid<2**31
            self.rows.append({'pid':pid if type(pid) is int else None,**process_fields(row),'raw_row_index':index,
                'selectable':valid and counts[pid]==1,'selection_reason':None if valid and counts[pid]==1 else 'invalid_or_ambiguous_pid',
                'binding':'bundle_pid_snapshot' if valid and pid==bound_pid else 'runningProcesses_snapshot',
                'relationship_to_bundle':'bundle_resolution' if valid and pid==bound_pid else 'unknown',
                'miniapp_ownership':'unknown','cpu':{'value':None,'status':'not_acquired'},
                'memory':{'value':None,'status':'not_acquired'},'discovery_ref':ref})
        self.rows.sort(key=lambda r:(r['pid']!=bound_pid,r['pid'] if r['pid'] is not None else 2**31,r['raw_row_index']))

    @classmethod
    def from_discovery(cls,directory):
        root=Path(directory).resolve(strict=True)
        summary=read_json(root/'candidates.json',64*1024)
        ref=summary['discovery_ref']
        if ref.get('file')!='process-discovery.jsonl':raise ValueError('Unexpected discovery file')
        offset,length=ref.get('offset'),ref.get('length')
        if type(offset) is not int or type(length) is not int or not 0<=offset or not 0<length<=RAW_BYTES or offset+length>RAW_BYTES:
            raise ValueError('Invalid discovery byte range')
        path=root/ref['file']
        if path.resolve().parent!=root:raise ValueError('Discovery reference escapes directory')
        with path.open('rb') as stream:stream.seek(offset);raw=stream.read(length)
        if len(raw)!=length or hashlib.sha256(raw).hexdigest()!=ref.get('sha256'):raise ValueError('Discovery SHA/range mismatch')
        entry=json.loads(raw)
        if entry.get('omissions'):raise ValueError('Raw process snapshot has omissions; not a full catalog')
        if entry.get('app_id')!=summary.get('app_id'):raise ValueError('Discovery app identity mismatch')
        rows=decode_snapshot(entry['native_running_processes'])
        return cls(rows,entry.get('bundle_pid'),{**ref,'directory':str(root)},app_id=entry.get('app_id'))

    def page(self,**kwargs):return page_rows(self.rows,self.snapshot,**kwargs)

    def select(self,pids):
        if type(pids) is not list or not 1<=len(pids)<=MAX_PIDS or any(type(p) is not int or not 0<p<2**31 for p in pids) or len(set(pids))!=len(pids):
            raise ValueError('Explicit selection requires 1..4 unique positive PIDs per replay batch')
        selected=[]
        for pid in pids:
            hits=[r for r in self.rows if r['pid']==pid and r['selectable']]
            if len(hits)!=1:raise ValueError('Selected PID missing/ambiguous in saved snapshot')
            item=hits[0];native=self.raw[item['raw_row_index']]
            selected.append({**item,'binding':'bundle_pid_snapshot' if pid==self.bound_pid else 'user_selected_from_snapshot',
                'native_instance':{k:native[k] for k in ('uniqueID','startAbsTime') if k in native}})
        return selected


class EmitterCatalog:
    """Keep one row per (PID,path,scope,full identifier,format), never sum FPS."""
    def __init__(self,replays):
        if type(replays) is dict:replays=replays['PID_replays']
        if type(replays) is not list or len(replays)>MAX_PIDS:raise ValueError('At most four PID replays')
        self.rows=[]
        for replay in replays:
            pid=replay['pid'];windows=replay['windows'];metadata=replay.get('metadata',[])
            if type(pid) is not int or not 0<pid<2**31 or type(windows) is not list or len(windows)>256 or type(metadata) is not list or len(metadata)>64:
                raise ValueError('Invalid bounded replay')
            groups={}
            for window in windows:
                key=window['emitter_group']
                if type(key) is not list or len(key)!=5 or key[0]!=pid:raise ValueError('Emitter PID/key mismatch')
                encoded=packed(key)
                if encoded not in groups and len(groups)>=64:raise ValueError('Emitter group limit')
                groups.setdefault(encoded,[]).append(window)
            for encoded,group in groups.items():
                key=json.loads(encoded);metas=[m for m in metadata if m.get('format_verified') is True and
                    [m.get('pid'),m.get('path'),m.get('scope',{}).get('hex'),m.get('identifier_hex')]==key[:4]]
                names=[m['raw_arguments'][0].get('value') for m in metas if type(m.get('raw_arguments')) is list and
                       m['raw_arguments'] and type(m['raw_arguments'][0]) is dict]
                source=replay.get('source_hashes',{})
                refs=[{'begin_ref':w['begin_ref'],'end_ref':w['end_ref']} for w in group]
                object_id=digest({'source':source,'emitter':key,'window_refs':refs})
                rates=[w['conditional_Frames_per_second_candidate']['approximation'] for w in group if w.get('conditional_Frames_per_second_candidate')]
                self.rows.append({'object_id':object_id,'pid':pid,'path':key[1],'scope_hex':key[2],'identifier_hex':key[3],
                    'format_sha256':key[4],'emitter_group':key,'metadata_name':next((n for n in names if type(n) is str),None),
                    'windows_observed':len(group),'rates_available':bool(rates),'rates':rates,
                    'metadata_rows':len(metas),'relationship_to_miniapp':'unknown','global_object_identity':'unknown',
                    'cpu':{'value':None,'status':'not_acquired'},'memory':{'value':None,'status':'not_acquired'},
                    'window_ref_examples':refs[:1]+refs[-1:] if len(refs)>1 else refs,
                    'source_hashes':source})
                if not hasattr(self,'_windows'):self._windows={}
                self._windows[object_id]=group
        self.rows.sort(key=lambda r:(r['pid'],r['object_id']))
        self.snapshot=digest(self.rows)

    def page(self,**kwargs):return page_rows(self.rows,self.snapshot,**kwargs)

    def select(self,object_ids):
        if type(object_ids) is not list or not 1<=len(object_ids)<=64 or len(set(object_ids))!=len(object_ids):raise ValueError('Select 1..64 unique object IDs')
        by_id={r['object_id']:r for r in self.rows}
        if any(type(k) is not str or k not in by_id for k in object_ids):raise ValueError('Unknown/stale object selection')
        return [by_id[k] for k in object_ids]

    def windows_for(self,object_ids):
        return [{'object_id':row['object_id'],'emitter_group':row['emitter_group'],
                 'windows':self._windows[row['object_id']]} for row in self.select(object_ids)]


def replay_selected(source,candidates):
    """Existing bounded per-PID C replay, not a new acquisition or inference."""
    from .app_sync_diagnostic import replay_candidates
    return replay_candidates(source,candidates)
