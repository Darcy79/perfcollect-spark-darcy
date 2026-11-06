"""Streaming physical validation of a completed segmented capture; no device."""
import hashlib
import json
from pathlib import Path
import re
from .continuous_codec import RECORD_BYTES
from .continuous_storage import SOURCES,DERIVED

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


def verify_archive(root,*,expect_complete=True):
    root=Path(root).resolve(strict=True)
    manifest_path=root/'manifest.json'
    if manifest_path.stat().st_size>RECORD_BYTES:raise ValueError('Manifest byte limit')
    manifest=json.loads(manifest_path.read_bytes());run_id=manifest['run_id']
    last_raw={s:-1 for s in SOURCES};raw_previous={s:None for s in SOURCES};raw_messages={s:0 for s in SOURCES}
    derived_messages={s:0 for s in SOURCES};observations={s:0 for s in SOURCES};delivered={s:0 for s in SOURCES}
    last_delivery=-1;previous_delivery=None;point_count=ACK_count=0;catalog_count=0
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
        if path.is_symlink() or path.is_junction():raise ValueError('Evidence file link')
        with path.open('rb') as stream:stream.seek(offset);raw=stream.read(length)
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
