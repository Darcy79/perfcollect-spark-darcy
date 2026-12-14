"""Portable stream evidence bundles; no SDK or device use during history reads."""
import gzip
import hashlib
import json
import os
import zlib
from pathlib import Path

from perfcollect.storage.capture_storage import report_detail_path

# Reader limits for the portable Harmony owned-spool v1 format. History also
# runs on machines without the capture SDK; it never takes limits from a report.
_OWNED_RAW_LIMIT = 128 * 1024 * 1024
_OWNED_INDEX_LIMIT = 8 * 1024 * 1024
_OWNED_SEGMENT_LIMIT = 32768


def manifest_path(report):
    return Path(report_detail_path(report, '.evidence.json'))


def publish_archive(report, session_id, references, summary, incomplete=False):
    from perfcollectios.stream_archive import verify_stream_archive
    footer = (summary.get('stream_terminal') or {}).get('evidence_ref')
    refs = list(references) + ([footer] if footer else [])
    try:
        manifest = verify_stream_archive(Path(report).parent, session_id, references=refs,
                                         allow_incomplete=incomplete)
        manifest['references'] = refs
    except Exception as exc:
        manifest = {'session_id':session_id, 'complete':False, 'files':[],
                    'error':type(exc).__name__+': '+str(exc)[:1024]}
        incomplete = True
    target = manifest_path(report)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix('.tmp')
    with temp.open('x', encoding='utf-8') as stream:
        json.dump(manifest, stream, ensure_ascii=False, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, target)
    if incomplete and summary.get('status') == 'complete':
        raise ValueError('采样结束但原始证据不完整，请查看历史诊断')
    return manifest


def requires_archive(rows):
    if not rows:
        return False
    return rows[0].get('event_capacity_profile') in ('continuous_metrics_v1','ios_app_frames_receive_25s','ios_app_frames_180s','sdk_standard_paced_stream','sdk_graphics_controlled','sdk_sysmon_graphics_combined_30s','sdk_sysmon_graphics_network_15s','sdk_sysmon_graphics_network_30s') or any(
        r.get('event') == 'session_info' and r.get('payload', {}).get('capture_mode') in ('controlled_app_owned_n60','app_recording')
        for r in rows)


def pending_chart_verification():
    return {'complete': False, 'verification_pending': True,
            'reason': '图表已读取；完整原始证据可单独校验'}


def _owned_archive(report, rows):
    root = Path(report).resolve().parent
    terminal = next((r['payload'] for r in reversed(rows) if r.get('event') == 'session_end'), {})
    archive = terminal.get('spool_archive')
    if not isinstance(archive, dict) or archive.get('format') != 'harmony-owned-spool-archive-v1':
        raise ValueError('缺少鸿蒙受控采集原文归档')
    directory = archive.get('directory')
    if (not isinstance(directory,str) or not directory or directory in ('.','..') or
            any(c in directory for c in '/\\:') or archive.get('session_id') != rows[0]['session_id']):
        raise ValueError('invalid owned archive path/session')
    folder = root / directory
    if folder.is_symlink() or folder.resolve().parent != root:
        raise ValueError('owned archive escapes report folder')
    limits = {'raw.bin':_OWNED_RAW_LIMIT,'segments.jsonl':_OWNED_INDEX_LIMIT,'manifest.json':256*1024}
    files = archive.get('files')
    if not isinstance(files,list) or len(files) != 3:
        raise ValueError('invalid owned archive files')
    found = {}
    for item in files:
        if not isinstance(item,dict):
            raise ValueError('invalid owned archive file entry')
        name = item.get('file')
        short = name.removeprefix(directory+'/') if isinstance(name,str) else ''
        if short not in limits or name != directory+'/'+short or short in found:
            raise ValueError('invalid owned evidence filename')
        path = folder / short
        if short != 'manifest.json' and not os.path.lexists(path):
            path=path.with_name(short+'.gz')
        if path.is_symlink() or path.resolve().parent != folder.resolve():
            raise ValueError('owned evidence escapes folder')
        length=item.get('bytes')
        if type(length) is not int or not 0<=length<=limits[short] or path.stat().st_size>limits[short]:
            raise ValueError('owned evidence length mismatch')
        digest=hashlib.sha256()
        opener=gzip.open if path.suffix=='.gz' else open
        try:
            with opener(path,'rb') as stream:
                remaining=length
                while remaining:
                    block=stream.read(min(256*1024,remaining))
                    if not block:raise ValueError('owned evidence truncated')
                    remaining-=len(block)
                    digest.update(block)
                if stream.read(1):raise ValueError('owned evidence longer than declared')
        except (EOFError,zlib.error) as exc:
            raise ValueError('invalid compressed owned evidence') from exc
        if digest.hexdigest() != item.get('sha256'):
            raise ValueError('owned evidence hash mismatch')
        found[short]=path
    manifest=json.loads(found['manifest.json'].read_text(encoding='utf-8'))
    if (manifest.get('format') != 'harmony-raw-spool-v1' or
            manifest.get('physical_raw_bytes') != next(i['bytes'] for i in files if i['file']==directory+'/raw.bin') or
            any(archive.get(k) != manifest.get(k) for k in ('physical_raw_bytes','indexed_raw_bytes')) or
            archive.get('raw_complete') != bool(manifest.get('outcome',{}).get('raw_complete'))):
        raise ValueError('owned raw manifest mismatch')
    # Point references identify durable prefixes of the bounded index.
    segments={}
    index=found['segments.jsonl']
    with (gzip.open if index.suffix=='.gz' else open)(index,'rb') as stream:
        for _ in range(_OWNED_SEGMENT_LIMIT + 1):
            line=stream.readline(65537)
            if not line: break
            if len(segments)>=_OWNED_SEGMENT_LIMIT or len(line)>65536 or not line.endswith(b'\n'):
                raise ValueError('owned raw index budget exceeded')
            record=json.loads(line)
            if not isinstance(record,dict) or record.get('segment_id') != len(segments):
                raise ValueError('owned raw index sequence mismatch')
            segments[len(segments)]=record
    for row in rows:
        if row.get('event') != 'sample_batch': continue
        raw=row['payload']['raw_evidence']
        ref=json.loads(raw['text']).get('owned_spool_ref')
        if not isinstance(ref,dict) or (raw.get('owned_spool_ref') is not None and raw['owned_spool_ref'] != ref):
            raise ValueError('owned point reference mismatch')
        through=ref.get('through_segment') or {}
        record=segments.get(through.get('segment_id'))
        if (ref.get('format') != 'harmony-owned-spool-ref-v1' or ref.get('directory') != directory or
                ref.get('raw_file') != directory+'/raw.bin' or ref.get('index_file') != directory+'/segments.jsonl' or
                record is None or any(through.get(k) != record.get(k) for k in ('segment_id','offset','bytes','sha256'))):
            raise ValueError('owned point reference mismatch')
    return list(found.values())


def archive_files(report, rows):
    """Verify the published immutable file list without materializing sidecar packets."""
    if rows[0].get('event_capacity_profile')=='continuous_metrics_v1':
        from perfcollect.adapters.ios.ios_continuous_evidence import archive_files as continuous_files
        return continuous_files(report,rows)
    if rows[0].get('event_capacity_profile') in ('ios_app_frames_180s','ios_app_frames_receive_25s'):
        from perfcollect.adapters.ios.ios_fps_evidence import archive_files as app_fps_files
        return app_fps_files(report,rows)
    if rows[0].get('platform') == 'harmonyos':
        return _owned_archive(report, rows)
    root = Path(report).resolve().parent
    path = manifest_path(report)
    if path.is_symlink() or path.stat().st_size > 256*1024:
        raise ValueError('invalid evidence manifest')
    manifest = json.loads(path.read_text(encoding='utf-8'))
    session = rows[0]['session_id']
    if manifest.get('session_id') != session or not manifest.get('complete'):
        raise ValueError(manifest.get('error') or '原始证据缺少完整终态')
    references = manifest.get('references', [])
    for event in rows:
        if event.get('event') == 'sample_batch':
            raw = json.loads(event['payload']['raw_evidence']['text'])
            for ref in raw['native_evidence_ref'].values():
                if ref not in references:
                    raise ValueError('report evidence reference mismatch')
    files = manifest.get('files')
    if not isinstance(files,list) or len(files) != 1:
        raise ValueError('invalid stream evidence file list')
    item = files[0]
    expected = 'stream-'+session+'.native.jsonl'
    if item.get('file') != expected or Path(expected).name != expected:
        raise ValueError('invalid evidence filename')
    sidecar = root / expected
    if sidecar.is_symlink() or sidecar.resolve().parent != root:
        raise ValueError('evidence path escapes report folder')
    size = sidecar.stat().st_size
    if size != item.get('bytes') or size > 64*1024*1024:
        raise ValueError('evidence length mismatch')
    digest = hashlib.sha256()
    with sidecar.open('rb') as stream:
        for block in iter(lambda: stream.read(256*1024), b''):
            digest.update(block)
    if digest.hexdigest() != item.get('sha256'):
        raise ValueError('evidence hash mismatch')
    return [path, sidecar]


def _verified_status(report, rows):
    if rows[0].get('event_capacity_profile')=='continuous_metrics_v1':
        from perfcollect.adapters.ios.ios_continuous_evidence import status_after_file_verification
        return status_after_file_verification(report, rows)
    terminal=next((r['payload'] for r in reversed(rows) if r.get('event')=='session_end'),{})
    if rows[0].get('event_capacity_profile') in ('ios_app_frames_180s','ios_app_frames_receive_25s'):
        if terminal.get('status')=='failed':
            return {'complete':False,'files_verified':True,'reason':'原始文件与已确认点校验通过；采集失败，保留前缀及失败诊断'}
    if rows[0].get('platform') == 'harmonyos' and terminal.get('spool_archive',{}).get('raw_complete') is not True:
        if (terminal.get('capture_mode') == 'app_recording' and terminal.get('reason') == 'user_stop'
                and terminal.get('status') == 'cancelled' and terminal.get('remote_cleanup') == 'owned_exit_observed'):
            return {'complete':False,'files_verified':True,'reason':'手动停止已确认；原始文件与已确认点校验通过，停止边界后的未完成数据不计入样本'}
        return {'complete':False,'files_verified':True,'reason':'原始文件校验通过；原始流不完整，保留已确认前缀'}
    return {'complete':True, 'reason':'原始证据校验通过'}


def verified_archive(report, rows):
    """Validate this request's archive and describe exactly the confirmed evidence."""
    files = archive_files(report, rows)
    return files, _verified_status(report, rows)


def evidence_status(report, rows):
    continuous = rows[0].get('event_capacity_profile') == 'continuous_metrics_v1'
    errors = (OSError, ValueError, KeyError, TypeError)
    if continuous:
        errors += (StopIteration, ImportError, RuntimeError)
    try:
        _, status = verified_archive(report, rows)
        return status
    except errors as exc:
        label = '持续多源证据校验失败：' if continuous else '原始证据不完整：'
        return {'complete': False, 'reason': label + str(exc)[:1024]}
