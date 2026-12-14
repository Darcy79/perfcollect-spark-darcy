"""Portable, bounded App FPS evidence. History access never imports the iOS SDK."""
import hashlib
import json
from pathlib import Path, PurePosixPath

FORMAT='ios-app-fps-archive-v1'
MAX_TOTAL=592*1024**2
LIMITS={'payloads.bin':384*1024**2,'payloads.jsonl':16*1024**2,
        'selected-events.jsonl':128*1024**2,'frame-windows.jsonl':4*1024**2,
        'target-liveness.jsonl':256*1024,'manifest.json':256*1024,
        'request.json':128*1024,'result.json':4*1024**2,'stderr.log':4*1024**2,
        'candidates.json':4*1024**2,'process-discovery.jsonl':4*1024**2,
        'receive-events.jsonl':32*1024**2,'receive-summary.json':64*1024}


def digest(path):
    h=hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda:stream.read(256*1024),b''):h.update(block)
    return h.hexdigest()


def checked_path(root,name):
    if not isinstance(name,str) or '\\' in name or ':' in name:
        raise ValueError('invalid App FPS evidence path')
    parts=PurePosixPath(name).parts
    if not parts or parts[0]!='ios-fps-native' or any(p in ('.','..') for p in parts):
        raise ValueError('invalid App FPS evidence directory')
    path=root.joinpath(*parts)
    if any(parent.is_symlink() for parent in [path,*path.parents] if parent!=root and root in parent.parents):
        raise ValueError('App FPS evidence symlink')
    if not path.resolve().is_relative_to(root.resolve()) or path.name not in LIMITS:
        raise ValueError('App FPS evidence escapes report')
    return path


def seal_archive(report,session_id,folder):
    root=Path(report).resolve().parent;folder=Path(folder)
    if folder.resolve()!=root/'ios-fps-native' or folder.is_symlink():
        raise ValueError('unexpected App FPS evidence root')
    folder=folder.resolve()
    files=[];total=0
    for path in sorted(folder.rglob('*')):
        if path.is_symlink():raise ValueError('App FPS evidence symlink')
        if not path.is_file():continue
        name=path.relative_to(root).as_posix();checked_path(root,name)
        size=path.stat().st_size;total+=size
        if len(files)>=32 or size>LIMITS[path.name] or total>MAX_TOTAL:
            raise ValueError('App FPS archive budget exceeded')
        files.append({'file':name,'bytes':size,'sha256':digest(path)})
    native=[item['file'].rsplit('/',1)[0] for item in files if item['file'].endswith('/payloads.bin')]
    if len(native)>1:raise ValueError('ambiguous App FPS native directory')
    return {'format':FORMAT,'session_id':session_id,'directory':'ios-fps-native',
            'native_directory':native[0] if native else None,'files':files}


def archive_files(report,rows):
    root=Path(report).resolve().parent
    terminal=next((r['payload'] for r in reversed(rows) if r.get('event')=='session_end'),{})
    archive=terminal.get('ios_fps_archive') or {}
    if archive.get('format')!=FORMAT or archive.get('session_id')!=rows[0]['session_id'] or archive.get('error'):
        raise ValueError('missing App FPS archive')
    files=archive.get('files');found={};total=0
    if not isinstance(files,list) or not 1<=len(files)<=32:raise ValueError('invalid App FPS file list')
    for item in files:
        path=checked_path(root,item['file']);size=path.stat().st_size;total+=size
        if item['file'] in found or size!=item.get('bytes') or size>LIMITS[path.name] or total>MAX_TOTAL or digest(path)!=item.get('sha256'):
            raise ValueError('App FPS evidence hash/length/budget mismatch')
        found[item['file']]=path
    if rows[0].get('event_capacity_profile')=='ios_app_frames_receive_25s':
        for name in ('receive-events.jsonl','receive-summary.json'):
            if 'ios-fps-native/receive-audit/'+name not in found and terminal.get('status')!='failed':
                raise ValueError('missing receive audit evidence')
        summary=found.get('ios-fps-native/receive-audit/receive-summary.json')
        if summary is not None and (terminal.get('receive_audit_status') is not None or terminal.get('status')!='failed') and json.loads(summary.read_bytes()).get('status')!=terminal.get('receive_audit_status'):
            raise ValueError('receive audit terminal differs from final summary')
    # Every public point must identify a durable native window and both raw DATA payloads.
    # Read at most 1 MiB per reference, not the entire potentially 384 MiB DATA file.
    for row in rows:
        if row.get('event')!='sample_batch':continue
        point=json.loads(row['payload']['raw_evidence']['text'])['ios_app_frames_point']
        directory=archive.get('native_directory')
        if not isinstance(directory,str):raise ValueError('missing App FPS native directory')
        refs=[point['projection_ref'],point['window']['begin_ref'],point['window']['end_ref']]
        for ref in refs:
            name=directory+'/'+ref['file'];checked_path(root,name)
            if ref['file'] not in ('payloads.bin','frame-windows.jsonl') or name not in found:
                raise ValueError('App FPS point references missing native evidence')
            offset,length=ref.get('offset'),ref.get('length')
            if type(offset) is not int or offset<0 or type(length) is not int or not 0<length<=1024**2:
                raise ValueError('invalid App FPS native reference range')
            with found[name].open('rb') as stream:
                stream.seek(offset);data=stream.read(length)
            if len(data)!=length or hashlib.sha256(data).hexdigest()!=ref.get('sha256'):
                raise ValueError('App FPS native reference mismatch')
        # Projection record is checked separately because the raw refs above follow it.
        ref=point['projection_ref']
        with found[directory+'/frame-windows.jsonl'].open('rb') as stream:
            stream.seek(ref['offset']);stored=json.loads(stream.read(ref['length']))
        expected={k:v for k,v in point.items() if k!='projection_ref'}
        if stored!=expected:raise ValueError('App FPS projection differs from archived window')
        samples=row['payload']['samples']
        if len(samples)!=1 or len(samples[0]['metrics'])!=1:raise ValueError('invalid App FPS public point')
        metric=next(iter(samples[0]['metrics'].values()))
        if (metric['value']!=point['value'] or metric.get('render_object')!=point['window']['emitter_group'] or
                samples[0]['target'].get('process_id')!=point['pid']):
            raise ValueError('App FPS public metric differs from native window')
    return list(found.values())
