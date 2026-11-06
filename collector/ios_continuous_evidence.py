# Reviewed SDK-free physical verifier; derived from the pinned iOS delivery.
"""Streaming physical validation of a completed segmented capture; no device."""
import hashlib
import json
from pathlib import Path
import re
from collections import OrderedDict
from functools import lru_cache
RECORD_BYTES=4*1024**2
from ios_continuous_contract import SOURCES
DERIVED={'app_frames':'frame-windows.jsonl','sysmon':'process-observations.jsonl','network':'network-observations.jsonl','graphics':'graphics-observations.jsonl'}

COMMON={'payloads.jsonl','projections.jsonl','target-liveness.jsonl','source-status.jsonl','receive-journal.jsonl'}
FILES={source:COMMON|{DERIVED[source]}|({'payloads.bin','selected-events.jsonl'} if source=='app_frames' else {'native-packets.jsonl'}) for source in SOURCES}


def lines(path):
    if not path.exists():return
    with path.open('rb') as stream:
        while True:
            raw=stream.readline(RECORD_BYTES+1)
            if not raw:break
            if len(raw)>RECORD_BYTES or not raw.endswith(b'\n'):raise ValueError('Incomplete/oversize JSONL record: '+str(path))
            yield json.loads(raw)


def digest_file(path,length=None):
    digest=hashlib.sha256();remaining=path.stat().st_size if length is None else length
    with path.open('rb') as stream:
        while remaining:
            data=stream.read(min(1024**2,remaining))
            if not data:raise ValueError('File shorter than confirmation')
            digest.update(data);remaining-=len(data)
    return digest.hexdigest()


def _verify_archive(root,*,expect_complete=True,read_reference):
    root=Path(root).resolve(strict=True)
    manifest_path=root/'manifest.json'
    if manifest_path.stat().st_size>RECORD_BYTES:raise ValueError('Manifest byte limit')
    manifest=json.loads(manifest_path.read_bytes());run_id=manifest['run_id']
    last_raw={s:-1 for s in SOURCES};raw_previous={s:None for s in SOURCES};raw_messages={s:0 for s in SOURCES}
    derived_messages={s:0 for s in SOURCES};observations={s:0 for s in SOURCES};delivered={s:0 for s in SOURCES}
    last_delivery=-1;previous_delivery=None;point_count=ACK_count=0;catalog_count=0
    @lru_cache(maxsize=128)
    def directory(source,segment):
        if type(segment) is not int or not 0<=segment<=999999:raise ValueError('Segment ID bound')
        path=root/'delivery'/f'{segment:06d}' if source=='delivery' else root/'segments'/source/f'{segment:06d}'
        for component in (path,path.parent,path.parent.parent):
            if component.is_symlink() or component.is_junction():raise ValueError('Evidence symlink/reparse directory')
        return path
    def reference(ref):
        if ref['run_id']!=run_id or ref['source'] not in SOURCES or ref['file'] not in FILES[ref['source']]:raise ValueError('Reference identity/leaf')
        offset,length=ref['offset'],ref['length']
        if type(offset) is not int or type(length) is not int or offset<0 or not 0<length<=RECORD_BYTES:raise ValueError('Reference range')
        path=directory(ref['source'],ref['segment_id'])/ref['file']
        raw=read_reference(path,offset,length)
        if len(raw)!=length or hashlib.sha256(raw).hexdigest()!=ref['sha256']:raise ValueError('Reference physical SHA mismatch')
    for event in lines(root/'segments.jsonl'):
        catalog_count+=1;source=event['source'];segment=event['segment_id'];state=event['state']
        if source not in (*SOURCES,'delivery'):raise ValueError('Catalog source')
        if state=='raw_incomplete':
            if expect_complete:raise ValueError('Incomplete source segment')
            continue
        expected='seal.json' if state=='delivery_sealed' else 'raw-seal.json' if state=='raw_sealed' else 'derived-seal.json' if state=='derived_sealed' else None
        if expected is None or event['seal']['file']!=expected:raise ValueError('Catalog seal leaf/state')
        path=directory(source,segment);seal_path=path/expected
        if seal_path.stat().st_size!=event['seal']['length'] or digest_file(seal_path)!=event['seal']['sha256']:raise ValueError('Catalog seal SHA')
        seal=json.loads(seal_path.read_bytes())
        for ref in seal['files']:
            allowed={'points.jsonl','acknowledgements.jsonl'} if source=='delivery' else FILES[source]
            if ref['file'] not in allowed or ref.get('failed'):raise ValueError('Seal failed/unlisted file')
            file=path/ref['file']
            if file.is_symlink() or file.is_junction():raise ValueError('Seal file link')
            if file.stat().st_size!=ref['length'] or digest_file(file)!=ref['sha256']:raise ValueError('Sealed file physical SHA/length')
        if state=='raw_sealed':
            if segment!=last_raw[source]+1 or seal['previous_raw_seal_sha256']!=raw_previous[source]:raise ValueError('Raw segment chain')
            for entry in lines(path/'payloads.jsonl'):
                if entry['source_seq']!=raw_messages[source]+1:raise ValueError('Raw source sequence')
                if entry['native_ref'] is not None:reference(entry['native_ref'])
                if 'schema_ref' in entry:reference(entry['schema_ref'])
                raw_messages[source]+=1
            if seal['last_source_seq']!=raw_messages[source]:raise ValueError('Raw seal message prefix')
            last_raw[source]=segment;raw_previous[source]=event['seal']['sha256']
        elif state=='derived_sealed':
            if digest_file(path/'raw-seal.json')!=seal['raw_seal_sha256']:raise ValueError('Derived/raw seal binding')
            for projection in lines(path/'projections.jsonl'):
                sample=projection['sample']
                if sample['source_observation_seq']!=observations[source]:raise ValueError('Projection source observation sequence')
                observations[source]+=1
                refs=projection['evidence_refs']
                for ref in refs['native']+refs['derived']:reference(ref)
                if 'identity_gate' in refs:reference(refs['identity_gate'])
            derived_messages[source]=seal['last_derived_source_seq']
        else:
            if segment!=last_delivery+1 or seal['previous_delivery_seal_sha256']!=previous_delivery:raise ValueError('Delivery segment chain')
            for envelope in lines(path/'points.jsonl'):
                if envelope['seq']!=point_count:raise ValueError('Global point sequence')
                point=envelope['point'];source_name=point['source'];sample=point['sample']
                if sample['index']!=point_count or sample['source_observation_seq']!=delivered[source_name]:raise ValueError('Point/source index')
                refs=point['evidence_refs']
                for ref in refs['native']+refs['derived']+[refs['projection']]:reference(ref)
                if 'identity_gate' in refs:reference(refs['identity_gate'])
                delivered[source_name]+=1;point_count+=1
            for ACK in lines(path/'acknowledgements.jsonl'):
                if ACK['seq']!=ACK_count or ACK_count>=point_count:raise ValueError('ACK confirmation sequence')
                ACK_count+=1
            last_delivery=segment;previous_delivery=event['seal']['sha256']
    if expect_complete:
        if manifest['status'] not in ('completed','stopped','degraded'):raise ValueError('Capture did not complete cleanly')
        if raw_messages!=derived_messages or observations!=delivered or ACK_count!=point_count:raise ValueError('Incomplete source/point/ACK coverage')
        for source in SOURCES:
            stated=manifest['sources'][source]
            if raw_messages[source]!=stated['source_messages_archived'] or observations[source]!=stated['source_observations']:raise ValueError('Receipt source counts')
        if point_count!=manifest['delivery']['confirmed_points'] or ACK_count!=manifest['delivery']['locally_confirmed_ACKs']:raise ValueError('Receipt delivery counts')
    return {'status':'verified_complete' if expect_complete else 'verified_sealed_prefix','device_operations':False,
        'raw_messages':raw_messages,'derived_messages':derived_messages,'source_observations':observations,
        'points':point_count,'ACKs':ACK_count,'catalog_records':catalog_count}


class _ReferenceReaders:
    # Sealed archives are immutable. Cache handles only within this verification,
    # preserving first-open link rejection and never growing with point count.
    def __init__(self):self.files=OrderedDict()
    def __enter__(self):return self
    def read(self,path,offset,length):
        stream=self.files.pop(path,None)
        if stream is None:
            if path.is_symlink() or path.is_junction():raise ValueError('Evidence file link')
            stream=path.open('rb')
        self.files[path]=stream
        if len(self.files)>32:self.files.popitem(last=False)[1].close()
        stream.seek(offset);return stream.read(length)
    def __exit__(self,*args):
        for stream in self.files.values():stream.close()
        self.files.clear()


def verify_archive(root,*,expect_complete=True):
    with _ReferenceReaders() as readers:
        return _verify_archive(root,expect_complete=expect_complete,read_reference=readers.read)


# Public envelope and portable paths; no iOS installation is needed for history.
FORMAT='ios-continuous-archive-v1'
ROOT_FILES={'session.json','segments.jsonl','manifest.json'}
OUTER_FILES={'request.json','result.json','stderr.log'}


def _link(path):
    return path.is_symlink() or getattr(path,'is_junction',lambda:False)()


def _capture_files(folder,request):
    from ios_continuous_contract import validate_request
    policy=validate_request(request)['continuous'];total=0;found=[];names=set()
    if _link(folder):raise ValueError('continuous archive root is a link')
    for path in sorted(folder.rglob('*')):
        if _link(path):raise ValueError('continuous archive link/reparse point')
        if not path.is_file():continue
        parts=path.relative_to(folder).parts
        allowed=False
        if len(parts)==1:allowed=parts[0] in OUTER_FILES
        elif parts[:2]==('source','selection-check') and len(parts)==3:
            allowed=parts[2] in ('candidates.json','process-discovery.jsonl')
        elif parts[:2]==('source','continuous'):
            local=parts[2:]
            if len(local)==1:allowed=local[0] in ROOT_FILES
            elif len(local)==4 and local[0]=='segments' and local[1] in SOURCES and re.fullmatch('[0-9]{6}',local[2]):
                allowed=local[3] in FILES[local[1]]|{'raw-seal.json','derived-seal.json'}
            elif len(local)==3 and local[0]=='delivery' and re.fullmatch('[0-9]{6}',local[1]):
                allowed=local[2] in ('points.jsonl','acknowledgements.jsonl','seal.json')
        if not allowed:raise ValueError('unlisted continuous evidence file: '+str(path))
        name='/'.join(parts).casefold()
        if name in names:raise ValueError('duplicate normalized continuous path')
        names.add(name);size=path.stat().st_size;total+=size
        if len(parts)==1 and size>4*1024**2:raise ValueError('outer diagnostic byte bound')
        if len(found)>=policy['storage']['max_segments']*16+16 or total>policy['storage']['max_archive_bytes']+16*1024**2:
            raise ValueError('continuous archive count/byte budget exceeded')
        found.append(path)
    return found,total


def seal_archive(report,session_id,folder,request):
    root=Path(report).resolve().parent;folder=Path(folder)
    if folder!=root/'ios-continuous' or request['continuous']['run_id']!=session_id:
        raise ValueError('continuous archive session/root changed')
    files,total=_capture_files(folder,request)
    anchors=[]
    # Whole raw files are verified on history/export; stopping does not scan GB DATA.
    for path in files:
        rel=path.relative_to(folder).as_posix()
        if rel in OUTER_FILES or rel in {'source/continuous/'+name for name in ROOT_FILES}:
            anchors.append({'file':rel,'bytes':path.stat().st_size,'sha256':digest_file(path)})
    return {'format':FORMAT,'session_id':session_id,'directory':'ios-continuous',
        'native_directory':'ios-continuous/source/continuous','files_count':len(files),
        'bytes':total,'anchors':anchors}


def _context(report,rows):
    root=Path(report).resolve().parent
    terminal=next((row['payload'] for row in reversed(rows) if row.get('event')=='session_end'),{})
    archive=terminal.get('continuous_archive') or {}
    if archive.get('format')!=FORMAT or archive.get('session_id')!=rows[0].get('session_id') or archive.get('error'):
        raise ValueError('missing/invalid continuous archive receipt')
    if archive.get('directory')!='ios-continuous' or archive.get('native_directory')!='ios-continuous/source/continuous':
        raise ValueError('continuous archive root escaped')
    folder=root/'ios-continuous';request=rows[0].get('continuous_request')
    files,total=_capture_files(folder,request)
    if total!=archive.get('bytes') or len(files)!=archive.get('files_count'):
        raise ValueError('continuous archive physical count/length changed')
    by_name={path.relative_to(folder).as_posix():path for path in files}
    seen=set()
    for anchor in archive.get('anchors',[]):
        name=anchor.get('file')
        if name in seen or name not in by_name:raise ValueError('invalid continuous anchor')
        seen.add(name);path=by_name[name]
        if path.stat().st_size!=anchor['bytes'] or digest_file(path)!=anchor['sha256']:
            raise ValueError('continuous metadata anchor changed')
    if terminal.get('status')!='failed' and not {'source/continuous/'+n for n in ROOT_FILES}.issubset(seen):
        raise ValueError('continuous final manifest/catalog/session missing')
    session=folder/'source/continuous/session.json'
    if session.exists() and json.loads(session.read_bytes()).get('request')!=request:
        raise ValueError('source/public continuous request changed')
    return root,folder,terminal,archive,files


def _point_rows(native):
    for entry in lines(native/'segments.jsonl'):
        if entry.get('state')=='delivery_sealed' and entry.get('source')=='delivery':
            yield from lines(native/'delivery'/f"{entry['segment_id']:06d}"/'points.jsonl')


def archive_files(report,rows):
    _,folder,terminal,_,files=_context(report,rows);native=folder/'source/continuous'
    if terminal.get('status')=='failed':
        # Preserve diagnostically useful raw prefixes; do not certify unknown tails.
        return files
    result=verify_archive(native)
    source_points=iter(_point_rows(native));count=0
    for row in rows:
        if row.get('event')!='sample_batch':continue
        payload=row['payload'];saved=next(source_points,None)
        if saved is None or len(payload['samples'])!=1:raise ValueError('public point prefix exceeds source')
        info=payload.get('continuous_point') or {}
        point=saved['point']
        if (saved['seq']!=count or payload['samples'][0]!=point['sample'] or
                info!={k:v for k,v in point.items() if k!='sample'}|{'seq':count}):
            raise ValueError('public point differs from durable source delivery')
        count+=1
    if next(source_points,None) is not None or count!=result['points']:
        raise ValueError('source/public delivery counts differ')
    return files


def evidence_status(report,rows):
    try:
        archive_files(report,rows)
        terminal=next(row['payload'] for row in reversed(rows) if row.get('event')=='session_end')
        if terminal['status']=='failed':
            return {'complete':False,'files_verified':False,'reason':'采集失败；原始前缀与诊断保留，未认证完整原文'}
        degraded=terminal.get('capability_status')=='degraded'
        return {'complete':True,'reason':'分段原文、公共点及ACK校验通过'+('；部分可选来源不可用' if degraded else '')}
    except (OSError,ValueError,KeyError,TypeError,StopIteration) as exc:
        return {'complete':False,'reason':'持续多源证据校验失败：'+str(exc)[:1024]}
