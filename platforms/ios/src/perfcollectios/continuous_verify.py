"""Streaming physical validation of a completed segmented capture; no device."""
from collections import OrderedDict
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from .continuous_codec import RECORD_BYTES
from .continuous_contract import PROJECTION_REF_ENCODING,validate_request
from .continuous_storage import SOURCES,DERIVED,delivery_point

COMMON={'payloads.jsonl','projections.jsonl','target-liveness.jsonl','source-status.jsonl','receive-journal.jsonl'}
FILES={source:COMMON|{DERIVED[source]}|({'payloads.bin','selected-events.jsonl'} if source=='app_frames' else {'native-packets.jsonl'}) for source in SOURCES}
LEAN_FILES={source:{'observations.jsonl','projections.jsonl','target-liveness.jsonl','source-status.jsonl',DERIVED[source]} for source in SOURCES}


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


def _directory_path(root,source,segment):
    if type(segment) is not int or not 0<=segment<=999999:raise ValueError('Segment ID bound')
    return root/'delivery'/f'{segment:06d}' if source=='delivery' else root/'segments'/source/f'{segment:06d}'


def _path_identity(path, *, directory=False):
    info=path.lstat()
    regular=stat.S_ISDIR if directory else stat.S_ISREG
    if not regular(info.st_mode) or getattr(info,'st_file_attributes',0)&stat.FILE_ATTRIBUTE_REPARSE_POINT:
        kind='directory' if directory else 'file'
        raise ValueError(f'Evidence {kind} link/reparse point or unexpected type')
    return info.st_dev,info.st_ino


def _directory(root,source,segment):
    path=_directory_path(root,source,segment)
    _directory_identity(path)
    return path


def _directory_identity(path):
    return tuple(_path_identity(part,directory=True) for part in (path.parent.parent,path.parent,path))


class _ReferenceReader:
    """Keep only read handles for recently used leaves, scoped to one archive walk."""

    def __init__(self,root,limit=32):
        self.root=root
        self.limit=limit
        self.files=OrderedDict()

    def close(self):
        while self.files:
            _,(_,_,_,stream)=self.files.popitem()
            stream.close()

    def read(self,source,segment,leaf,offset,length):
        key=(source,segment,leaf)
        cached=self.files.get(key)
        if cached is None:
            path=_directory_path(self.root,source,segment)/leaf
            directories=_directory_identity(path.parent)
            if any(other.parent==path.parent and before!=directories
                   for other,before,_,_ in self.files.values()):
                raise ValueError('Evidence directory changed during verification')
            identity=_path_identity(path)
            if len(self.files)==self.limit:
                _,(_,_,_,older)=self.files.popitem(last=False)
                older.close()
            # Use the opened object for both identity and reads. An unbuffered
            # handle ensures each SHA covers bytes read for that reference.
            stream=path.open('rb',buffering=0)
            try:
                info=os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or (info.st_dev,info.st_ino)!=identity or
                        _directory_identity(path.parent)!=directories or _path_identity(path)!=identity):
                    raise ValueError('Evidence path changed while opening')
            except BaseException:
                stream.close()
                raise
            self.files[key]=(path,directories,identity,stream)
        else:
            path,directories,identity,stream=cached
            if _directory_identity(path.parent)!=directories or _path_identity(path)!=identity:
                raise ValueError('Evidence path changed during verification')
            self.files.move_to_end(key)
        stream.seek(offset)
        return stream.read(length)


def _reference_bytes(reader,run_id,ref,allowed_files,lean):
    if type(ref) is not dict:raise ValueError('Evidence reference type')
    if lean and set(ref)!={'run_id','source','segment_id','file','offset','length','sha256','source_seq'}:raise ValueError('Lean reference shape')
    if lean and (type(ref['source_seq']) is not int or ref['source_seq']<=0):raise ValueError('Lean reference sequence')
    if ref['run_id']!=run_id or ref['source'] not in SOURCES or ref['file'] not in allowed_files[ref['source']]:raise ValueError('Reference identity/leaf')
    offset,length=ref['offset'],ref['length']
    if type(offset) is not int or type(length) is not int or offset<0 or not 0<length<=RECORD_BYTES:raise ValueError('Reference range')
    segment=ref['segment_id']
    if type(segment) is not int or not 0<=segment<=999999:raise ValueError('Segment ID bound')
    raw=reader.read(ref['source'],segment,ref['file'],offset,length)
    if len(raw)!=length or hashlib.sha256(raw).hexdigest()!=ref['sha256']:raise ValueError('Reference physical SHA mismatch')
    return raw


def _expand_delivery(envelope,reference_delivery,read_reference):
    if not reference_delivery:return envelope
    if type(envelope) is not dict or set(envelope)!={'seq','projection'}:
        raise ValueError('Reference delivery envelope shape')
    seq,ref=envelope['seq'],envelope['projection']
    if type(seq) is not int or seq<0 or type(ref) is not dict or ref.get('file')!='projections.jsonl':
        raise ValueError('Reference delivery identity')
    raw=read_reference(ref)
    if not raw.endswith(b'\n'):raise ValueError('Reference delivery record boundary')
    projection=json.loads(raw)
    if (projection['format']!='ios-continuous-point-v2' or projection['run_id']!=ref['run_id'] or
            projection['source']!=ref['source'] or projection['source_seq']!=ref['source_seq'] or
            projection['sample']['observation_source']!=ref['source'] or 'projection' in projection['evidence_refs']):
        raise ValueError('Reference delivery projection identity')
    return {'seq':seq,'point':delivery_point(projection,seq,ref)}


def iter_delivery_points(root):
    """Expand sealed delivery rows for the public evidence reader after verification."""
    root=Path(root).resolve(strict=True)
    config=validate_request(json.loads((root/'session.json').read_bytes())['request'])['continuous']
    reference_delivery=config.get('delivery_encoding')==PROJECTION_REF_ENCODING

    with closing(_ReferenceReader(root)) as reader:
        def read_reference(ref):
            return _reference_bytes(reader,config['run_id'],ref,LEAN_FILES,True)

        for entry in lines(root/'segments.jsonl'):
            if entry['source']=='delivery' and entry['state']=='delivery_sealed':
                directory=_directory(root,'delivery',entry['segment_id'])
                for envelope in lines(directory/'points.jsonl'):
                    yield _expand_delivery(envelope,reference_delivery,read_reference)


def verify_archive(root,*,expect_complete=True,after_parent_reap=False):
    root=Path(root).resolve(strict=True)
    with closing(_ReferenceReader(root)) as reader:
        return _verify_archive(root,reader,expect_complete=expect_complete,after_parent_reap=after_parent_reap)


def _verify_archive(root,reader,*,expect_complete,after_parent_reap):
    manifest_path=root/'manifest.json'
    if manifest_path.stat().st_size>RECORD_BYTES:raise ValueError('Manifest byte limit')
    manifest=json.loads(manifest_path.read_bytes());run_id=manifest['run_id']
    lean=manifest.get('format')=='ios-continuous-receipt-v2'
    allowed_files=LEAN_FILES if lean else FILES
    reference_delivery=False
    window=None;window_records={}
    if lean:
        session=json.loads((root/'session.json').read_bytes())
        config=validate_request(session['request'])['continuous']
        reference_delivery=config.get('delivery_encoding')==PROJECTION_REF_ENCODING
        if config['schema_version']!=2 or manifest.get('raw_retention',{}).get('raw_history_complete') is not False:
            raise ValueError('Lean retention contract')
        capacity=config['raw_retention_bytes']
        if manifest.get('schema_version')!=2 or manifest['run_id']!=config['run_id'] or manifest['raw_retention'].get('capacity_bytes')!=capacity:
            raise ValueError('Lean manifest/session identity')
        raw_path=root/'raw-window.bin';index_path=root/'raw-window-index.json'
        if raw_path.is_symlink() or raw_path.is_junction() or index_path.is_symlink() or index_path.is_junction():raise ValueError('Raw window link')
        if raw_path.exists() and raw_path.stat().st_size>capacity:raise ValueError('Raw window exceeds total retention')
        if index_path.exists():
            if index_path.stat().st_size>1024**2:raise ValueError('Raw index bound')
            window=json.loads(index_path.read_bytes())
            if window['capacity_bytes']!=capacity or window['physical_bytes']!=raw_path.stat().st_size or window['raw_history_complete'] is not False:
                raise ValueError('Raw window manifest mismatch')
            if type(window.get('entries')) is not list or len(window['entries'])>4096:raise ValueError('Raw index count')
            intervals=[];previous_logical=-1
            with raw_path.open('rb') as stream:
                for item in window['entries']:
                    start,length=item['offset'],item['length']
                    if type(start) is not int or type(length) is not int or start<0 or not 0<length<=RECORD_BYTES or start+length>window['physical_bytes']:
                        raise ValueError('Raw window range')
                    logical=item.get('logical_start')
                    if type(logical) is not int or logical<=previous_logical or logical%capacity!=start or logical<window['logical_end']-capacity:
                        raise ValueError('Raw window logical range')
                    previous_logical=logical
                    key=(item['source'],item['source_seq'])
                    if item['source'] not in SOURCES or key in window_records:raise ValueError('Raw window identity')
                    stream.seek(start)
                    if hashlib.sha256(stream.read(length)).hexdigest()!=item['sha256']:raise ValueError('Raw window SHA')
                    intervals.append((start,start+length));window_records[key]=item
            intervals.sort()
            if any(right[0]<left[1] for left,right in zip(intervals,intervals[1:])):raise ValueError('Raw window overlap')
            if sum(end-start for start,end in intervals)!=window['retained_bytes'] or window['retained_bytes']>capacity:raise ValueError('Raw retained accounting')
        # The diagnostic window is optional for permanent derived history.
    def evidence(refs,*,projection=False,source=None):
        if type(refs) is not dict:raise ValueError('Evidence reference object')
        key='observations' if lean else 'native'
        if lean and set(refs)!={key,'derived',*(['projection'] if projection else []),*(['identity_gate'] if 'identity_gate' in refs else [])}:
            raise ValueError('Lean permanent reference fields')
        if lean:
            if source=='network' and 'identity_gate' not in refs:raise ValueError('Network identity gate missing')
            if type(refs[key]) is not list or not 1<=len(refs[key])<=8 or type(refs['derived']) is not list or not 1<=len(refs['derived'])<=8:raise ValueError('Lean reference count')
            if any(type(ref) is not dict or ref.get('source')!=source for ref in refs[key]+refs['derived']+([refs['projection']] if projection else [])):raise ValueError('Lean reference source mismatch')
            if any(ref.get('file')!='observations.jsonl' for ref in refs[key]):raise ValueError('Lean observation reference leaf')
            if projection and refs['projection'].get('file')!='projections.jsonl':raise ValueError('Lean projection reference leaf')
        for ref in refs[key]+refs['derived']+([refs['projection']] if projection else []):reference(ref)
        if 'identity_gate' in refs:reference(refs['identity_gate'])

    last_raw={s:-1 for s in SOURCES};raw_previous={s:None for s in SOURCES};raw_messages={s:0 for s in SOURCES}
    derived_messages={s:0 for s in SOURCES};observations={s:0 for s in SOURCES};delivered={s:0 for s in SOURCES}
    last_delivery=-1;previous_delivery=None;point_count=ACK_count=0;catalog_count=0
    sealed_projections=set();referenced_projections=set()
    def directory(source,segment):
        return _directory(root,source,segment)
    def reference(ref):
        return _reference_bytes(reader,run_id,ref,allowed_files,lean)
    def frame_references(sample):
        window=sample.get('native_window')
        if type(window) is dict:
            for key in ('begin_ref','end_ref'):
                if window.get(key) is not None:reference(window[key])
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
            allowed={'points.jsonl','acknowledgements.jsonl'} if source=='delivery' else allowed_files[source]
            if ref['file'] not in allowed or ref.get('failed'):raise ValueError('Seal failed/unlisted file')
            file=path/ref['file']
            if file.is_symlink() or file.is_junction():raise ValueError('Seal file link')
            if file.stat().st_size!=ref['length'] or digest_file(file)!=ref['sha256']:raise ValueError('Sealed file physical SHA/length')
        if state=='raw_sealed':
            if segment!=last_raw[source]+1 or seal['previous_raw_seal_sha256']!=raw_previous[source]:raise ValueError('Raw segment chain')
            for entry in lines(path/('observations.jsonl' if lean else 'payloads.jsonl')):
                if entry['source_seq']!=raw_messages[source]+1:raise ValueError('Raw source sequence')
                if lean:
                    if type(entry.get('source_seq')) is not int or entry.get('kind') not in ('data','plist') or entry.get('format')!='ios-source-observation-v2' or entry.get('source')!=source or entry.get('permanent_native_payload') is not False:
                        raise ValueError('Observation descriptor contract')
                    if type(entry.get('payload_bytes')) is not int or not 0<=entry['payload_bytes']<=RECORD_BYTES or not re.fullmatch('[0-9a-f]{64}',entry.get('payload_sha256','')):
                        raise ValueError('Observation payload description')
                    retained=window_records.pop((source,entry['source_seq']),None)
                    if retained is not None and (retained['sha256']!=entry['payload_sha256'] or retained['length']!=entry['payload_bytes']):raise ValueError('Window/observation mismatch')
                else:
                    if entry['native_ref'] is not None:reference(entry['native_ref'])
                    if 'schema_ref' in entry:reference(entry['schema_ref'])
                raw_messages[source]+=1
            if seal['last_source_seq']!=raw_messages[source]:raise ValueError('Raw seal message prefix')
            last_raw[source]=segment;raw_previous[source]=event['seal']['sha256']
        elif state=='derived_sealed':
            if digest_file(path/'raw-seal.json')!=seal['raw_seal_sha256']:raise ValueError('Derived/raw seal binding')
            if reference_delivery and any(ref['file']=='projections.jsonl' for ref in seal['files']):
                sealed_projections.add((source,segment))
            for projection in lines(path/'projections.jsonl'):
                sample=projection['sample']
                frame_references(sample)
                if sample['source_observation_seq']!=observations[source]:raise ValueError('Projection source observation sequence')
                observations[source]+=1
                refs=projection['evidence_refs']
                evidence(refs,source=source)
            derived_messages[source]=seal['last_derived_source_seq']
        else:
            if segment!=last_delivery+1 or seal['previous_delivery_seal_sha256']!=previous_delivery:raise ValueError('Delivery segment chain')
            expected_format='ios-continuous-delivery-seal-v2' if reference_delivery else 'ios-continuous-delivery-seal-v1'
            if lean and seal.get('format')!=expected_format:raise ValueError('Delivery encoding/seal mismatch')
            for raw_envelope in lines(path/'points.jsonl'):
                envelope=_expand_delivery(raw_envelope,reference_delivery,reference)
                if envelope['seq']!=point_count:raise ValueError('Global point sequence')
                point=envelope['point'];source_name=point['source'];sample=point['sample']
                if sample['index']!=point_count or sample['source_observation_seq']!=delivered[source_name]:raise ValueError('Point/source index')
                frame_references(sample)
                refs=point['evidence_refs']
                evidence(refs,projection=True,source=source_name)
                if reference_delivery:referenced_projections.add((source_name,refs['projection']['segment_id']))
                delivered[source_name]+=1;point_count+=1
            for ACK in lines(path/'acknowledgements.jsonl'):
                if ACK['seq']!=ACK_count or ACK_count>=point_count:raise ValueError('ACK confirmation sequence')
                ACK_count+=1
            last_delivery=segment;previous_delivery=event['seal']['sha256']
    recovered=0
    if lean and not expect_complete and (after_parent_reap or not manifest.get('unsettled_io_requires_parent_reap',False)):
        def prefix_records(path):
            if not path.exists():return
            if path.is_symlink() or path.is_junction():raise ValueError('Recovery evidence link')
            with path.open('rb') as stream:
                while True:
                    raw=stream.readline(RECORD_BYTES+1)
                    if len(raw)>RECORD_BYTES:raise ValueError('Recovery record bound')
                    if not raw or not raw.endswith(b'\n'):return
                    yield json.loads(raw)
        for path in sorted((root/'delivery').iterdir()):
            if not path.is_dir() or not re.fullmatch('[0-9]{6}',path.name):raise ValueError('Delivery recovery directory')
            segment=int(path.name)
            if segment<=last_delivery:continue
            directory('delivery',segment)
            if segment!=last_delivery+1:raise ValueError('Recovery segment gap')
            points=iter(prefix_records(path/'points.jsonl'))
            for ack in prefix_records(path/'acknowledgements.jsonl'):
                raw_envelope=next(points,None)
                envelope=_expand_delivery(raw_envelope,reference_delivery,reference) if raw_envelope is not None else None
                if envelope is None or ack['seq']!=ACK_count or envelope['seq']!=point_count:raise ValueError('Recovery ACK/point sequence')
                point=envelope['point'];sample=point['sample'];source=point['source']
                if source not in SOURCES or point['format']!='ios-continuous-point-v2' or sample['index']!=point_count or sample['source_observation_seq']!=delivered[source]:
                    raise ValueError('Recovery point identity')
                frame_references(sample)
                evidence(point['evidence_refs'],projection=True,source=source)
                delivered[source]+=1;point_count+=1;ACK_count+=1;recovered+=1
            last_delivery=segment
    if lean and expect_complete and window_records:raise ValueError('Raw index has no corresponding observations')
    if expect_complete:
        if not referenced_projections<=sealed_projections:raise ValueError('Delivery refers to an unsealed projection file')
        if lean and manifest.get('tail_integrity',{}).get('status')!='confirmed_drained':raise ValueError('Lean tail unconfirmed')
        if manifest['status'] not in ('completed','stopped','degraded'):raise ValueError('Capture did not complete cleanly')
        if raw_messages!=derived_messages or observations!=delivered or ACK_count!=point_count:raise ValueError('Incomplete source/point/ACK coverage')
        for source in SOURCES:
            stated=manifest['sources'][source]
            if raw_messages[source]!=stated['source_messages_archived'] or observations[source]!=stated['source_observations']:raise ValueError('Receipt source counts')
        if point_count!=manifest['delivery']['confirmed_points'] or ACK_count!=manifest['delivery']['locally_confirmed_ACKs']:raise ValueError('Receipt delivery counts')
    return {'status':('verified_derived_complete' if lean else 'verified_complete') if expect_complete else 'verified_sealed_prefix','device_operations':False,
        **({'raw_history_complete':False,'raw_retention_bytes':capacity,'raw_window_records':len(window['entries']) if window else 0,'raw_window_status':'verified' if window else 'not_present','confirmed_tail_points_recovered':recovered} if lean else {}),
        'raw_messages':raw_messages,'derived_messages':derived_messages,'source_observations':observations,
        'points':point_count,'ACKs':ACK_count,'catalog_records':catalog_count}
