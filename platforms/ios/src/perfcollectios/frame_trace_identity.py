"""Bounded target-only identity observations from already captured natural kcdata.

No SDK import, device call, source-manifest edits or automatic trusted attribution.
"""
import hashlib
import struct
from .frame_trace_messages import stackshot_kind,MessageLimits,fail


def target_stackshot_identity(data,ref,*,target_pid,max_threads=4096):
    envelope=stackshot_kind(data,MessageLimits())
    stack=[];offset=0;target=None;threads=[];tasks=0;thread_records=0;clock={}
    def raw(local,length):
        return {'file':'trace.bin','offset':ref['offset']+local,'length':length,
                'sha256':hashlib.sha256(memoryview(data)[local:local+length]).hexdigest(),
                'chunk_seq':ref['seq'],'chunk_sha256':ref['sha256']}
    while offset<len(data):
        kind,n,flags=struct.unpack_from('<IIQ',data,offset);p=offset+16
        if kind==0x13:
            if n<4 or len(stack)>=32:fail('unsupported','Invalid/deep kcdata container')
            stack.append((struct.unpack_from('<I',data,p)[0],flags))
        elif kind==0x14:
            if not stack or stack[-1][1]!=flags:fail('integrity_error','Kcdata container end mismatch')
            stack.pop()
        elif kind==0x905:
            tasks+=1
            if n<120:fail('unsupported','Task snapshot shorter than reviewed120-byte prefix')
            pid=struct.unpack_from('<i',data,p+84)[0]
            if pid==target_pid:
                if target is not None:fail('unsupported','Duplicate target task snapshot')
                uid=struct.unpack_from('<Q',data,p)[0]
                if not stack or stack[-1]!=(0x903,uid):fail('integrity_error','Task native UID/container disagreement')
                target={'pid':pid,'ts_unique_pid':uid,'ts_p_start_sec':struct.unpack_from('<Q',data,p+32)[0],
                        'name':data[p+88:p+120].split(b'\0',1)[0].decode('utf-8',errors='backslashreplace'),
                        'record_bytes':n,'raw':raw(offset,16+n),'native_uid_field':raw(p,8),
                        'native_pid_field':raw(p+84,4),'start_sec_field':raw(p+32,8)}
        elif kind==0x906:
            thread_records+=1
            if target is not None and (0x903,target['ts_unique_pid']) in stack:
                if n!=128:fail('unsupported','Target thread snapshot differs from reviewed128-byte layout',size=n)
                tid=struct.unpack_from('<Q',data,p)[0]
                if not stack or stack[-1]!=(0x904,tid):fail('integrity_error','Thread native ID/container disagreement')
                if len(threads)>=max_threads:fail('budget_exceeded','Target-only thread evidence limit exceeded')
                threads.append({'tid':tid,'raw':raw(offset,16+n),'native_tid_field':raw(p,8)})
        elif kind==0x32 and n>=8:
            clock['timebase']={'numer':struct.unpack_from('<I',data,p)[0],'denom':struct.unpack_from('<I',data,p+4)[0],
                               'raw':raw(p,8)}
        elif kind==0x33 and n>=8:
            clock['mach_absolute_time']={'value':struct.unpack_from('<Q',data,p)[0],'raw':raw(p,8)}
        offset+=16+n
    if stack:fail('truncated','Unclosed kcdata task/thread containers')
    if len({row['tid'] for row in threads})!=len(threads):fail('unsupported','Duplicate target thread identity')
    return {'schema':'frame-trace-derived-target-identity-v1','source':'captured_natural_stackshot',
            'target_pid':target_pid,'target_task':target,'threads':threads,'clock_observations':clock,
            'envelope_records':envelope['records'],'observed_tasks':tasks,'observed_thread_records':thread_records,
            'host_received_monotonic_ns':ref['host_received_monotonic_ns'],
            'process_instance_candidate':None if target is None else {'source':'kcdata.task_snapshot',
                'ts_unique_pid':target['ts_unique_pid'],'ts_pid':target['pid'],'ts_p_start_sec':target['ts_p_start_sec'],
                'scope':'observed_snapshot_within_capture_only','boot_identity':None},
            'source_manifest_process_instance_changed':False,'attribution_usable':False,
            'covers_entire_capture_window':False,
            'limitations':['Native fields observed, not an independent cross-boot uniqueness certification',
                           'Single snapshot cannot establish full PID/TID lifetime coverage',
                           'Source manifest null remains unchanged; no automatic join into trusted attribution']}
