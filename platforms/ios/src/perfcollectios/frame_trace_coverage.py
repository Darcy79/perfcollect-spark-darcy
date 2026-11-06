"""Independent coverage contract. Does not itself import or call a V3 reader.

The reviewed caller must explicitly pin
the approved reader source digest before metadata results can affect coverage.
This module never certifies source domains, process identities or App metrics.
"""
import re

SCHEMA='perfcollectios-frame-format-coverage-v1'
METADATA_SCHEMA='perfcollectios-frame-v3-metadata-v1'
SHA=re.compile(r'^[0-9a-f]{64}$')


class CoverageContractError(ValueError):pass


def integer(value,maximum=2**63-1):return type(value) is int and 0<=value<=maximum


def reference(ref):
    if not isinstance(ref,dict) or ref.get('file')!='trace.bin' or not integer(ref.get('offset')) \
            or not integer(ref.get('length'),128*1024) or ref['length']==0 \
            or ref['offset']+ref['length']>2**63-1 or not integer(ref.get('chunk_seq'),4095) \
            or not isinstance(ref.get('sha256'),str) or not SHA.fullmatch(ref['sha256']) \
            or not isinstance(ref.get('chunk_sha256'),str) or not SHA.fullmatch(ref['chunk_sha256']):
        raise CoverageContractError('Malformed bounded embedded-source reference')
    return {k:ref[k] for k in ('file','offset','length','sha256','chunk_seq','chunk_sha256')}


def _key(ref):return tuple(ref[k] for k in ('offset','length','sha256','chunk_seq','chunk_sha256'))


def embedded_source_ref(descriptor):
    """Normalize the existing reassembly descriptor without editing it.

    Existing v1 stores the nested payload digest at descriptor.sha256, whereas
    Kimi's pure function expects that digest inside raw_ref. Preserve both and
    reject conflicting duplicate values rather than guessing a new reference.
    """
    if not isinstance(descriptor,dict) or not isinstance(descriptor.get('raw'),dict):
        raise CoverageContractError('Malformed embedded descriptor raw reference')
    raw=dict(descriptor['raw'])
    if 'sha256' not in raw:raw['sha256']=descriptor.get('sha256')
    normalized=reference(raw)
    if 'sha256' in descriptor and descriptor['sha256']!=normalized['sha256']:
        raise CoverageContractError('Embedded descriptor contains conflicting payload digests')
    if 'bytes' in descriptor and (type(descriptor['bytes']) is not int or descriptor['bytes']!=normalized['length']):
        raise CoverageContractError('Embedded descriptor byte count conflicts with physical reference')
    return normalized


def _tag_number(text):
    if not isinstance(text,str) or not 3<=len(text)<=10 or not text.startswith('0x'):
        raise CoverageContractError('Malformed reported tag')
    value=int(text,16)
    if not integer(value,2**32-1):raise CoverageContractError('Reported tag outside uint32')
    return value


def _observed_layout_contract(result,ref):
    """Validate report structure and the narrow layout contract, not source bytes.

    The future caller/reader still owns raw byte validation. In particular an
    opaque tail of an unknown length cannot support a negative event assertion.
    """
    if result.get('scope')!='observed_metadata_layout_only' or result.get('generic_v3_event_support') is not False \
            or type(result.get('events_decoded')) is not int or result['events_decoded']!=0 \
            or result.get('complete_for_observed_layout') is not True \
            or result.get('event_payloads_present') is not False or result.get('unknown_tags')!=[]:
        raise CoverageContractError('Reader did not establish this limited metadata-only contract')
    if reference(result.get('raw_ref'))!=ref:raise CoverageContractError('Reader result identifies another source blob')
    tags=result.get('tags')
    if not isinstance(tags,list) or len(tags)!=4:
        raise CoverageContractError('Observed metadata contract requires exactly four reported envelopes')
    expected=((0x55aa0300,1),(0x8c00,0x80001),(0x8c01,0),(0x8006,0x40001))
    ends=[]
    for index,(row,tag) in enumerate(zip(tags,expected)):
        if not isinstance(row,dict) or (_tag_number(row.get('tag_hex')),_tag_number(row.get('subtag_hex')))!=tag:
            raise CoverageContractError('Unknown reported tag/subtag for observed metadata layout')
        local=row.get('local_offset');body=row.get('body_length');pad=row.get('padding')
        if not integer(local,ref['length']) or row.get('header_length')!=16 or type(row.get('header_length')) is not int \
                or not integer(body,ref['length']) or not integer(pad,7) or local+16+body+pad>ref['length']:
            raise CoverageContractError('Reported tag/header/body/padding exceeds blob bounds')
        physical=row.get('physical_ref')
        if not isinstance(physical,dict) or physical.get('file')!='trace.bin' \
                or type(physical.get('offset')) is not int or physical['offset']!=ref['offset']+local \
                or type(physical.get('length')) is not int or physical['length']!=16+body \
                or not isinstance(physical.get('sha256'),str) or not SHA.fullmatch(physical['sha256']) \
                or type(physical.get('chunk_seq')) is not int or physical['chunk_seq']!=ref['chunk_seq']:
            raise CoverageContractError('Reported tag physical reference is inconsistent')
        if row.get('parent_local_offset')!=(0 if index in (1,2) else None):
            raise CoverageContractError('Reported tag parent is inconsistent')
        if index in (1,2) and type(row['parent_local_offset']) is not int:
            raise CoverageContractError('Reported tag parent must be a native integer offset')
        ends.append(local+16+body)
    root,cpu,tail,config=tags
    if root['local_offset']!=0 or root['padding']!=0 or cpu['local_offset']!=56 \
            or cpu['padding']!=(-ends[1])%8 or tail['local_offset']!=ends[1]+cpu['padding'] \
            or tail['body_length']!=16 or tail['padding']!=0 or ends[2]!=ends[0] \
            or config['local_offset']!=ends[0] or config['padding']!=0 or ends[3]!=ref['length'] \
            or root.get('child_local_offsets')!=[cpu['local_offset'],tail['local_offset']] \
            or any(type(n) is not int for n in root.get('child_local_offsets',[])) \
            or any(row.get('child_local_offsets')!=[] for row in tags[1:]):
        raise CoverageContractError('Observed layout has unknown tail length, gaps, children or trailing content')


def prepare_format_coverage(primary_v2,embedded,*,capture_status='unknown',metadata_results=(),reviewed_reader_sha256=None,
                            integration_stage='prepared_only_not_wired_to_main_analyzer'):
    """Return independent coverage states; never calls a parser or edits input.

    metadata_results entries: {source_ref, reader_source_sha256, result}.
    reviewed_reader_sha256 is trusted application configuration after public
    review, never a flag read from the metadata result. Omit it until review.
    """
    if not isinstance(primary_v2,dict) or primary_v2.get('status') not in ('complete','failed','incomplete','unknown') \
            or not integer(primary_v2.get('decoded_events'),1_100_000):
        raise CoverageContractError('Malformed primary V2 coverage result')
    if capture_status not in ('complete','failed','cancelled','unknown'):
        raise CoverageContractError('Unknown source capture state')
    if integration_stage not in ('prepared_only_not_wired_to_main_analyzer','integrated_offline_main_analyzer'):
        raise CoverageContractError('Unknown integration stage')
    if not isinstance(embedded,(list,tuple)) or len(embedded)>32 \
            or not isinstance(metadata_results,(list,tuple)) or len(metadata_results)>32:
        raise CoverageContractError('Embedded-source/result count budget exceeded')
    if reviewed_reader_sha256 is not None and (not isinstance(reviewed_reader_sha256,str) or not SHA.fullmatch(reviewed_reader_sha256)):
        raise CoverageContractError('Approved reader digest must be an explicit SHA256')
    sources=[];keys=set()
    for item in embedded:
        if not isinstance(item,dict) or item.get('format') not in ('v3','unknown'):
            raise CoverageContractError('Malformed embedded descriptor')
        raw=embedded_source_ref(item);key=_key(raw)
        if key in keys:raise CoverageContractError('Duplicate or ambiguous embedded descriptor')
        keys.add(key);sources.append((item['format'],raw))
    reports={}
    for item in metadata_results:
        if not isinstance(item,dict):raise CoverageContractError('Malformed metadata-result wrapper')
        key=_key(reference(item.get('source_ref')))
        if key not in keys or key in reports:raise CoverageContractError('Unmatched or duplicate metadata result')
        reports[key]=item
    rows=[]
    for fmt,ref in sources:
        wrapper=reports.get(_key(ref));status='not_analyzed';reason='No reader invoked or supplied'
        present=None;complete=False
        if fmt!='v3':status='unsupported';reason='Embedded format not reviewed'
        elif reviewed_reader_sha256 is None:
            status='quarantined_pending_reader_review';reason='Reader boundary fix and public review required before integration'
        elif wrapper is None:status='not_analyzed'
        elif wrapper.get('reader_source_sha256')!=reviewed_reader_sha256:
            status='quarantined_reader_digest_mismatch';reason='Reader implementation differs from explicit reviewed digest'
        else:
            result=wrapper.get('result')
            if not isinstance(result,dict) or result.get('schema')!=METADATA_SCHEMA:
                status='invalid_reader_result';reason='Metadata schema missing or unknown'
            elif result.get('status') in ('unsupported','malformed','budget_exceeded'):
                status=result['status'];reason='Reader did not establish limited metadata coverage'
            elif result.get('status')!='metadata_parsed':
                status='invalid_reader_result';reason='Unknown reader status'
            else:
                try:_observed_layout_contract(result,ref)
                except (CoverageContractError,ValueError,TypeError,KeyError) as exc:
                    status='unsupported_report_contract';reason=str(exc)[:512]
                else:
                    status='metadata_parsed_observed_layout';reason='Explicitly reviewed reader and narrow report contract; not generic V3 event support'
                    present=False;complete=True
        rows.append({'format':fmt,'source_ref':ref,'metadata_status':status,'reason':reason,
            'complete_for_observed_metadata_layout':complete,'event_payloads_present':present,
            'events_decoded_by_metadata_reader':0,'generic_v3_event_support':False,
            'event_coverage_scope':'observed_metadata_layout_only' if complete else 'unknown',
            'byte_validation_owner':'Main analyzer and reviewed reader; this helper validates reports only'})
    primary_complete=primary_v2['status']=='complete'
    all_metadata=all(row['complete_for_observed_metadata_layout'] for row in rows)
    coverage=('primary_v2_only' if not rows else 'primary_v2_and_observed_v3_metadata_only') \
        if primary_complete and all_metadata else 'partial_unsupported'
    return {'schema':SCHEMA,'integration_stage':integration_stage,
        'explicit_reviewed_reader_source_sha256':reviewed_reader_sha256,
        'source_capture_status':capture_status,'capture_window_complete':capture_status=='complete',
        'primary_v2_events':{'status':primary_v2['status'],'decoded_events':primary_v2['decoded_events']},
        'embedded_streams':rows,'coverage_status':coverage,'generic_v3_event_support':False,
        'legacy_analysis_status_policy':'Preserve legacy status; independent coverage does not rewrite historical reports',
        'app_metrics_eligible':False,'source_domain_certified':False,'process_identity_certified':False,
        'limitations':['Metadata coverage is independent of source capture success, event loss and App attribution',
            'CPU declarations and boot UUID hashes do not authorize a threadmap join',
            'This pure coverage helper does not import/call a reader; the caller owns validated invocation']}
