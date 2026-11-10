"""Project matching process instances and bounded Sysmon counters for one scene phase."""
import asyncio
import re
import time

from perfcollectios.app_sync_diagnostic import _decode_packet, _rows
from perfcollectios.continuous_sources import TapSource
from fractions import Fraction
from pymobiledevice3.dtx.ns_types import NSDate

CPU_FIELDS=('cpuTotalUser','cpuTotalSystem','procAge')
IDENTITY_FIELDS=('uniqueID','startAbsTime')


def uint(value):return type(value) is int and 0<=value<2**64


def instance_of(row):
    return {k:row[k] for k in IDENTITY_FIELDS if row.get(k) is not None}


class ShortWindow:
    """Two endpoint counters, not lifetime average CPU or all-system ranking."""
    def __init__(self):self.states={};self.samples=0

    def accept(self,row,attributes,packet_seq):
        if 'Processes' not in row:return
        processes=row['Processes']
        if type(processes) is not dict:raise ValueError('Invalid Sysmon Processes')
        self.samples+=1
        dead=row.get('DeadProcesses',[]) if row.get('Type')==5 else []
        for pid in dead:
            if pid in self.states:self.states[pid]['changed']=True
        seen=set()
        for raw_pid,values in processes.items():
            if not isinstance(values,(list,tuple)) or len(values)!=len(attributes):raise ValueError('Full process schema mismatch')
            fields=dict(zip(attributes,values));pid=fields.get('pid')
            if type(pid) is not int or pid<=0 or raw_pid not in (pid,str(pid)) or pid in seen:raise ValueError('Ambiguous/mismatched PID')
            seen.add(pid)
            endpoint={k:fields.get(k) for k in (*CPU_FIELDS,*IDENTITY_FIELDS,'physFootprint','ppid','parentUniqueID','cpuUsage')}
            endpoint['packet_seq']=packet_seq
            state=self.states.setdefault(pid,{'first':endpoint,'last':endpoint,'count':0,'changed':False})
            old=instance_of(state['first']);now=instance_of(endpoint)
            if old and now and old!=now:state['changed']=True
            state['last']=endpoint;state['count']+=1
        if len(self.states)>4096:raise ValueError('Preparation process count limit')

    def metrics(self,pid):
        state=self.states.get(pid)
        missing={'value':None,'status':'not_acquired'}
        if state is None:return {'cpu':dict(missing),'memory':dict(missing),'native_instance':{}}
        first,last=state['first'],state['last'];identity=instance_of(last)
        status='process_restarted' if state['changed'] else 'not_acquired'
        cpu={'value':None,'status':status,'unit':'percent_of_one_core','statistic':'short_window_counter_delta',
             'raw_counter_fields':list(CPU_FIELDS),'packet_sequences':[first['packet_seq'],last['packet_seq']]}
        if not state['changed'] and state['count']>=2 and identity and identity==instance_of(first) and all(uint(x.get(k)) for x in (first,last) for k in CPU_FIELDS):
            age=last['procAge']-first['procAge']
            user=last['cpuTotalUser']-first['cpuTotalUser'];system=last['cpuTotalSystem']-first['cpuTotalSystem']
            if age>0 and user>=0 and system>=0:
                value=Fraction(100*(user+system),age)
                cpu.update(value=float(value),status='available',window_ns=age,cpu_delta_ns=user+system,
                           numerator=value.numerator,denominator=value.denominator)
            else:cpu['status']='counter_reset_or_invalid_window'
        value=last.get('physFootprint')
        memory={'value':value if uint(value) and not state['changed'] else None,
                'status':'available' if uint(value) and not state['changed'] else status,
                'unit':'bytes','native_field':'physFootprint','scope':'process',
                'packet_seq':last['packet_seq'],'miniapp_exclusive':False}
        return {'cpu':cpu,'memory':memory,'native_instance':identity,'source':'Sysmon full SDK profile',
                'source_semantics':'source_defined_unverified','changed':state['changed'],
                'ppid':last.get('ppid'),'parentUniqueID':last.get('parentUniqueID')}

WECHAT_BUNDLE = re.compile(r'^com\.tencent\.xin(?:\.|$)')
NAME_HINT = re.compile(r'wechat|weixin|xweb|micromessenger|com\.apple\.webkit\.', re.I)
MAX_PHASE_PROCESSES = 16


def phase_processes(rows):
    if not isinstance(rows, list) or len(rows) > 4096:
        raise ValueError('Process catalog outside diagnostic bounds')
    app_roots = set()
    for row in rows:
        if type(row) is dict and row.get('bundleIdentifier') == 'com.tencent.xin':
            path = row.get('path') or row.get('realAppName')
            if type(path) is str and '.app/' in path:
                app_roots.add(path.split('.app/', 1)[0] + '.app/')
    results = {}
    for row in rows:
        if type(row) is not dict or type(row.get('pid')) is not int:
            continue
        name = row.get('name')
        path, real_name = row.get('path'), row.get('realAppName')
        bundle = row.get('bundleIdentifier')
        reasons = []
        if type(bundle) is str and WECHAT_BUNDLE.match(bundle):
            reasons.append('wechat_bundle_or_extension')
        if any(value.startswith(root) for value in (path, real_name) if type(value) is str for root in app_roots):
            reasons.append('wechat_app_directory')
        if any(NAME_HINT.search(value) for value in (name, path, real_name) if type(value) is str):
            reasons.append('process_name_or_path_hint')
        if not reasons:
            continue
        instance = {k: row[k] for k in ('uniqueID', 'startAbsTime')
                    if type(row.get(k)) is int and 0 < row[k] < 2**64}
        date = row.get('startDate')
        if isinstance(date, NSDate):
            instance['startDate_cocoa_seconds'] = date.timestamp
        pid = row['pid']
        if pid in results or len(results) >= MAX_PHASE_PROCESSES:
            raise ValueError('Duplicate or too many candidate processes')
        results[pid] = {'pid': pid, 'name': name, 'path': path if type(path) is str else None,
                        'realAppName': real_name if type(real_name) is str else None,
                        'bundleIdentifier': bundle if type(bundle) is str else None, 'instance': instance,
                        'candidate_basis': reasons}
    return list(results.values())


async def sample_phase_sysmon(dvt, deadline, candidates, call, close_call, drain):
    adapter = TapSource(dvt, 'sysmon', 1000, read_gate_wait_s=.25)
    short = ShortWindow()
    receipt = {'status': 'partial', 'observed_host_perf_ns': [], 'sample_budget': 3, 'message_budget': 16,
               'messages_read': 0, 'start_begin_host_perf_ns': time.perf_counter_ns()}
    try:
        await call(adapter.start(), 'phase_sysmon_start', 4)
        receipt['start_returned_host_perf_ns'] = time.perf_counter_ns()
        receipt['remaining_read_window_ms'] = max(0, 1000 * (deadline - asyncio.get_running_loop().time()))
        window = asyncio.timeout_at(deadline)
        try:
            async with window:
                for seq in range(1, 17):
                    kind, payload, observed = await adapter.read()
                    receipt['messages_read'] += 1
                    before = short.samples
                    for row in _rows(_decode_packet(kind, payload)):
                        short.accept(row, adapter.process_attrs, seq)
                    if short.samples != before:
                        receipt['observed_host_perf_ns'].append(observed)
                    if short.samples >= receipt['sample_budget']:
                        break
        except TimeoutError:
            if not window.expired():
                raise
        if short.samples >= 2:
            receipt['status'] = 'observed'
    except Exception as exc:
        receipt['error'] = getattr(exc, 'code', type(exc).__name__)
    finally:
        receipt['read_ended_host_perf_ns'] = time.perf_counter_ns()
        if adapter.session is not None:
            stop_task = asyncio.create_task(close_call(adapter.stop_receiving(), 'phase_sysmon_stop', 2))
            try:
                discarded, ended = await drain(adapter, stop_task)
                receipt.update(stop_discarded_messages=discarded, stop_queue_ended=ended)
            except Exception as exc:
                receipt.update(status='partial', stop_error=getattr(exc, 'code', type(exc).__name__))
            finally:
                await asyncio.gather(stop_task, return_exceptions=True)
                receipt['termination'] = adapter.cleanup()
        receipt.update(process_samples=short.samples, finished_host_perf_ns=time.perf_counter_ns(),
                       processes={str(row['pid']): short.metrics(row['pid']) for row in candidates})
    return receipt
