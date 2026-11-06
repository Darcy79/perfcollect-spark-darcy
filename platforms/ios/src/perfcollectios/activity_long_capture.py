"""Explicit continuous long_180s Activity source, bounded resident state/archive.

The original 10s probe and ABI-1 DLL are unchanged. No provider opener/retry.
"""
import asyncio
import ctypes as ct
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import threading
import time
import types

from . import activity_frame_probe as probe, native_activity_decoder as native, frame_presented_stats as stats
from .app_sync_diagnostic import BorrowedDvt, Ledger, error, json_bytes
from .activity_stages import StageTimings,StageWorker

ROOT=Path(__file__).resolve().parents[2]
DLL=ROOT/'native/activity_decoder_stream/build/activity_decoder.dll'
DLL_SHA='0f0937853274eafa71ede86d9d9f8646dd1f0aeb3f84248f68e875c7fcebdf3a'
WRAPPER_SHA='8398da1e033d5134de84a203a561fedde78117852685e91f6d4ff14aaa81f64f'
PROFILE={'name':'long_180s','duration_s':180,'overall_s':200,'parent_deadline_s':220,
    'raw_bytes':384*1024**2,'messages':32768,'message_bytes':1024**2,'index_bytes':16*1024**2,
    'event_bytes':128*1024**2,'window_bytes':4*1024**2,'report_bytes':256*1024,
    'liveness_bytes':256*1024,
    'pending_messages':2,'pending_bytes':2*1024**2,'queue_wait_s':.25,'close_s':2,'io_s':5,
    'wire_bytes':512*1024**2,'wire_fragments':65536,'wire_progress_bytes':8*1024**2,
    'event_batch_rows':32,'event_batch_bytes':64*1024,'selected_rows':32768,
    'active_groups':64,'pending_parameter_records':16,'orphan_parameters':512,'check_interval_s':5}


class StreamDecoder(native.Decoder):
    def __init__(self,pid,on_row):
        if hashlib.sha256(DLL.read_bytes()).hexdigest()!=DLL_SHA:raise ValueError('Long DLL SHA mismatch')
        if hashlib.sha256((ROOT/'native/activity_decoder_stream/activity_decoder.c').read_bytes()).hexdigest()!=WRAPPER_SHA:raise ValueError('Long wrapper source SHA mismatch')
        for f,h in [('activity_decoder.c',native.NativeDerivation.C_SHA),('activity_decoder.h',native.NativeDerivation.H_SHA)]:
            if hashlib.sha256((ROOT/'native/activity_decoder'/f).read_bytes()).hexdigest()!=h:raise ValueError('Accepted C/H changed')
        capacity=native.Capacity(selected_rows=PROFILE['selected_rows'])
        super().__init__(pid,capacity=capacity,dll=DLL,on_row=on_row)
        self.lib.ad_stream_abi_version.argtypes=[];self.lib.ad_stream_abi_version.restype=native.U32
        self.lib.ad_stream_create.argtypes=[ct.POINTER(native.Config),native.PTR,native.PTR,native.ROW,native.PTR];self.lib.ad_stream_create.restype=native.PTR
        self.lib.ad_stream_feed.argtypes=[native.PTR,native.PTR,native.U64,native.U64];self.lib.ad_stream_feed.restype=ct.c_int
        if self.lib.ad_stream_abi_version()!=1:self.close();raise ValueError('Long extension ABI mismatch')
        self.lib.ad_destroy(self.vm)
        config=native.Config(**asdict(capacity),target_pid=pid,selection=1)
        self.vm=self.lib.ad_stream_create(ct.byref(config),ct.cast(self._crt.malloc,native.PTR),ct.cast(self._crt.free,native.PTR),self._callback,None)
        if not self.vm:raise ValueError('Long native configuration rejected')
        self.peak_materialized_per_feed=0;self.total_materialization_cost=0

    def feed(self,blob,seq=1):
        if type(blob) is not bytes:raise TypeError('DATA bytes required')
        self._materialized=0  # Per-feed copies only; protocol VM is never reset.
        self._row_base=self.metrics()['rows']
        try:
            if not self.lib.ad_stream_feed(self.vm,blob,len(blob),seq):
                if self._callback_error is not None:raise self._callback_error
                raise native.NativeError(self.metrics())
        finally:
            self.peak_materialized_per_feed=max(self.peak_materialized_per_feed,self._materialized)
            self.total_materialization_cost+=self._materialized

    def reset(self):raise RuntimeError('Continuous profile never resets protocol state')


def preflight_long():
    probe.verify_sdk_contract()
    decoder=StreamDecoder(1,lambda row:None)
    try:return {'profile':PROFILE,'DLL_sha256':DLL_SHA,'wrapper_sha256':WRAPPER_SHA,'extension_ABI':1,
        'native_resident_requested_bytes':64*1024**2,'single_value_bytes':16*1024**2,
        'carry_encoded_input_limit':20*1024**2,'Python_materialization_cost_per_feed':32*1024**2,
        'protocol_reset_between_DATA':False,'device_opened':False}
    finally:decoder.close()


def configure_long_wire_budget(sdk):
    """Instance-only session quota; existing message/queue/progress guards remain.
    Keep until the outer owner completes DVT teardown; do not restore at capture
    return with a cumulative counter already above the old short-profile quota.
    """
    state=sdk.budget
    if getattr(state,'long_180s',False):return
    state.long_180s=True;state.enable_stream();original=state.snapshot
    def charge(self,size):
        self.fragments+=1;self.wire_bytes+=size;self.progress_wire_bytes+=size;self.progress_fragments+=1
        if self.fragments>PROFILE['wire_fragments'] or self.wire_bytes>PROFILE['wire_bytes'] or self.progress_fragments>512 or self.progress_wire_bytes>PROFILE['wire_progress_bytes']:
            raise self.reject('long_180s wire/session/progress quota exceeded')
    def snapshot():
        value=original();value['stream_budget'].update(profile='long_180s',session_wire_limit=PROFILE['wire_bytes'],session_fragment_limit=PROFILE['wire_fragments'])
        return value
    state.charge=types.MethodType(charge,state);state.snapshot=snapshot


class EventArchive:
    def __init__(self,root):
        self.file=(root/'selected-events.jsonl').open('xb');self.buffer=[];self.buffer_bytes=0
        self.bytes=self.rows=self.confirmed_rows=0;self.peak_buffer_bytes=0

    def append(self,event):
        raw=json_bytes(event,PROFILE['event_batch_bytes'])
        if self.bytes+self.buffer_bytes+len(raw)>PROFILE['event_bytes']:raise ValueError('Long event archive quota')
        if self.buffer and (len(self.buffer)>=32 or self.buffer_bytes+len(raw)>PROFILE['event_batch_bytes']):self.flush()
        self.buffer.append(raw);self.buffer_bytes+=len(raw);self.rows+=1
        self.peak_buffer_bytes=max(self.peak_buffer_bytes,self.buffer_bytes)
        if self.confirmed_rows==0:self.flush()

    def flush(self):
        if not self.buffer:return
        self.file.write(b''.join(self.buffer));self.file.flush();os.fsync(self.file.fileno())
        self.bytes+=self.buffer_bytes;self.confirmed_rows=self.rows;self.buffer.clear();self.buffer_bytes=0


class LongOutput:
    def __init__(self,root,pid,emit,emitter_group=None,receive_audit=None,timings=None):
        self.root,self.pid,self.emit,self.emitter_group=root,pid,emit,emitter_group
        self.receive_audit=receive_audit
        self.timings=timings or StageTimings()
        self.raw=(root/'payloads.bin').open('xb');self.index=Ledger(root,'payloads.jsonl',PROFILE['index_bytes'],64*1024)
        self.index_reader=(root/'payloads.jsonl').open('rb');self.raw_reader=(root/'payloads.bin').open('rb');self.derive_cursor=0
        self.events=EventArchive(root);self.windows=Ledger(root,'frame-windows.jsonl',PROFILE['window_bytes'],64*1024)
        self.liveness=Ledger(root,'target-liveness.jsonl',PROFILE['liveness_bytes'],8*1024)
        self.raw_bytes=self.confirmed_messages=self.last_decoded_seq=self.window_ACKs=self.available_ACKs=0
        self.safe_prefix={'confirmed_source_messages':0,'confirmed_DATA_bytes':0,'confirmed_index_bytes':0}
        self.derivation_broken=False
        self.last_metric_ns=None;self.last_confirmed_ns=None;self.first_metric_ns=None
        self.pending={};self.orphans={};self.expected={};self.descriptors={};self.descriptor_epochs={};self.last_end={}
        self.peak_pending=self.peak_parameters=self.peak_orphans=0;self.argument_matches=self.argument_mismatches=0
        self.binding={};self.binding_invalid=False;self.protocol_resets=0
        self.collector=native.FrameAccumulator(self.selected_event)
        def row(value):
            self.collector.selected(value)
            self.collector.records.clear();self.collector.arguments.clear();self.collector.metadata.clear()
        self.decoder=StreamDecoder(pid,row)

    def selected_event(self,event):
        self.events.append(event);role=event['role'];row=event['native']
        if role=='argument':
            key=stats.join_key(row);index=row['argument_index']
            if key in self.expected:self.check_argument(key,index,row['raw_value'])
            else:
                if len(self.orphans)>=PROFILE['orphan_parameters']:raise ValueError('Long orphan parameter residency quota')
                token=(key,index)
                if token in self.orphans:raise ValueError('Duplicate long argument row')
                self.orphans[token]=row['raw_value'];self.peak_orphans=max(self.peak_orphans,len(self.orphans))
            return
        identity=(row['pid'],row['path'],row['scope'].get('hex'),row['identifier_hex'],row['native_process_hash'])
        if role=='metadata':
            if row.get('format_verified'):
                fingerprint=stats.sha(stats.encode(row['raw_arguments']))
                if identity in self.descriptors and self.descriptors[identity]!=fingerprint:
                    self.descriptor_epochs[identity]=self.descriptor_epochs.get(identity,0)+1
                    for key in list(self.pending):
                        if key[:5]==identity:self.pending.pop(key)
                if identity not in self.descriptors and len(self.descriptors)>=64:raise ValueError('Long metadata group residency quota')
                self.descriptors[identity]=fingerprint
            return
        original=self.collector.records[-1]
        if original['decoded']['status']!='exact_core_fields':return
        key=stats.join_key(original)
        if len(self.expected)>=PROFILE['pending_parameter_records']:raise ValueError('Long parameter record residency quota')
        self.expected[key]={'expected':{i:stats.raw([item]) for i,item in enumerate(original['raw_scalar_items'])},'seen':set()}
        self.peak_parameters=max(self.peak_parameters,len(self.expected))
        for token in list(self.orphans):
            if token[0]==key:self.check_argument(key,token[1],self.orphans.pop(token))
        group=(*identity,row['format_sha256'])
        if row['event_type']=='Begin':
            if group not in self.pending and len(self.pending)>=64:raise ValueError('Long active window residency quota')
            self.pending[group]=original;self.peak_pending=max(self.peak_pending,len(self.pending));return
        if row['event_type']!='End' or group not in self.pending:return
        begin=self.pending.pop(group)
        with self.timings.span('window.analysis',self.collector.ref.get('seq')):
            windows=stats.analyze_windows([begin,original],stats.Limits())['windows']
        for window in windows:
            rate=window.get('conditional_Frames_per_second_candidate');value=rate['approximation'] if rate else None
            status='available' if value is not None else 'missing_clock_or_pair'
            if group in self.last_end and window['native_begin']<=self.last_end[group]:value=None;status='overlap_or_regression'
            self.last_end[group]=window['native_end']
            if len(self.last_end)>64:raise ValueError('Long emitter history quota')
            if self.binding_invalid:value=None;status='target_binding_invalid'
            point={'source':'Activity.native.FrameStats','profile':'long_180s','pid':self.pid,
                'metric':'experimental.app_frame_statistics_fps','value':value,'status':status,'unit':'frames/s',
                'window':window,'native_process_hash':row['native_process_hash'],'target_binding':self.binding,
                'raw_ref_directory':str(self.root.resolve()),'metadata_descriptor_epoch':self.descriptor_epochs.get(identity,0),
                'host_projected_monotonic_ns':time.monotonic_ns(),'object_generation':'not_assumed',
                'selected_for_display':self.emitter_group is None or window['emitter_group']==self.emitter_group}
            with self.timings.span('events.confirm_before_window',self.collector.ref.get('seq')):self.events.flush()
            with self.timings.span('window.fsync',self.collector.ref.get('seq')):ref=self.windows.append(point)
            if point['selected_for_display']:
                with self.timings.span('public.emit_to_ACK',self.collector.ref.get('seq')):
                    if self.emit({**point,'projection_ref':ref}) is not True:raise ValueError('Long frame receiver did not ACK')
                self.window_ACKs+=1;self.available_ACKs+=value is not None
                self.last_metric_ns=time.monotonic_ns()
                if self.first_metric_ns is None:self.first_metric_ns=self.last_metric_ns

    def check_argument(self,key,index,value):
        state=self.expected[key]
        if index in state['seen'] or index not in state['expected'] or state['expected'][index]!=value:
            self.argument_mismatches+=1;raise ValueError('Long argument raw match failed')
        state['seen'].add(index);self.argument_matches+=1
        if len(state['seen'])==len(state['expected']):self.expected.pop(key)

    def archive(self,seq,kind,payload,observed_ns,audit_token=None):
        ref=None
        if kind=='data':
            if type(payload) is not bytes or len(payload)>PROFILE['message_bytes'] or self.raw_bytes+len(payload)>PROFILE['raw_bytes']:raise ValueError('Long raw DATA quota/type')
            ref={'file':'payloads.bin','seq':seq,'offset':self.raw_bytes,'length':len(payload),'sha256':hashlib.sha256(payload).hexdigest(),
                 'host_received_at':probe._host_time(),'host_received_monotonic_ns':observed_ns,'identity':'original_DTX_DATA_payload'}
            with self.timings.span('raw.write_fsync',seq):self.raw.write(payload);self.raw.flush();os.fsync(self.raw.fileno())
            with self.timings.span('index.write_fsync',seq):index_ref=self.index.append({'seq':seq,'kind':'data','raw_ref':ref})
            self.raw_bytes+=len(payload)
        elif kind=='plist':
            mapping=probe._time_mapping_from_decoded(payload)
            with self.timings.span('index.write_fsync',seq):
                index_ref=self.index.append({'seq':seq,'kind':'plist','identity':'decoded_only','decoded_payload':probe._native_value(payload,probe.Limits()),'time_mapping':mapping,'host_received_monotonic_ns':observed_ns})
        else:raise ValueError('Unknown Activity message kind')
        self.confirmed_messages=seq;self.last_confirmed_ns=time.monotonic_ns()
        self.safe_prefix={'confirmed_source_messages':seq,'confirmed_DATA_bytes':self.raw_bytes,'confirmed_index_bytes':self.index.offset}
        if self.receive_audit is not None:self.receive_audit.archived(audit_token,seq,kind,index_ref,ref)
        return {'seq':seq,'kind':kind,'raw_ref':ref,'time_mapping':mapping if kind=='plist' else None}

    def consume(self,seq,kind,payload,observed_ns,audit_token=None,archived=None):
        # Direct offline use retains the old archive+derive convenience API.
        entry=archived or self.archive(seq,kind,payload,observed_ns,audit_token)
        self.derive(seq,kind,payload,entry)

    def derive(self,seq,kind,payload,entry):
        if self.derivation_broken:return
        try:
            if kind=='plist':self.collector.mapping_notice(entry.get('time_mapping'),seq)
            elif payload.startswith(b'bplist'):
                from pymobiledevice3.services.dvt.instruments.activity_trace_tap import _parse_time_mapping
                values=_parse_time_mapping(payload)
                if values is not None:self.collector.mapping_notice(dict(zip(('mach_continuous','since1970','numerator','denominator'),values)),seq)
            else:
                self.collector.ref=entry['raw_ref']
                with self.timings.span('decode.including_callbacks',seq):self.decoder.feed(payload,seq)
            with self.timings.span('events.flush',seq):self.events.flush()
            self.last_decoded_seq=seq
        except BaseException:self.derivation_broken=True;raise

    def derive_next(self,confirmed_index_bytes):
        if self.derive_cursor>=confirmed_index_bytes:return False
        self.index_reader.seek(self.derive_cursor)
        line=self.index_reader.readline(64*1024+1)
        if not line.endswith(b'\n') or len(line)>64*1024 or self.index_reader.tell()>confirmed_index_bytes:raise ValueError('Unconfirmed/big derivation index record')
        entry=json.loads(line);seq=entry['seq'];kind=entry['kind']
        if seq!=self.last_decoded_seq+1:raise ValueError('Derivation ledger sequence gap')
        if kind=='data':
            ref=entry['raw_ref']
            if ref['file']!='payloads.bin' or not 0<=ref['length']<=PROFILE['message_bytes']:raise ValueError('Derivation raw reference')
            self.raw_reader.seek(ref['offset']);payload=self.raw_reader.read(ref['length'])
            if len(payload)!=ref['length'] or hashlib.sha256(payload).hexdigest()!=ref['sha256']:raise ValueError('Derivation DATA SHA/range')
        else:payload=None
        self.consume(seq,kind,payload,0,None,entry)
        self.derive_cursor=self.index_reader.tell()
        return True

    def snapshot(self):
        return {'confirmed_source_messages':self.confirmed_messages,'confirmed_DATA_bytes':self.raw_bytes,'confirmed_index_bytes':self.index.offset,
            'last_fully_decoded_seq':self.last_decoded_seq,'confirmed_native_event_rows':self.events.confirmed_rows,
            'confirmed_native_event_bytes':self.events.bytes,'confirmed_windows':self.windows.count,'ACKed_selected_windows':self.window_ACKs,
            'available_ACKed_windows':self.available_ACKs,'first_metric_host_ns':self.first_metric_ns,'last_metric_host_ns':self.last_metric_ns,
            'last_confirmed_source_host_ns':self.last_confirmed_ns,'argument_matches':self.argument_matches,'argument_mismatches':self.argument_mismatches,
            'parameter_records_pending':len(self.expected),'orphan_parameters':len(self.orphans),
            'peak_active_window_groups':self.peak_pending,'peak_parameter_records':self.peak_parameters,'peak_orphan_parameters':self.peak_orphans,
            'peak_event_batch_bytes':self.events.peak_buffer_bytes,'peak_materialization_cost_per_feed':self.decoder.peak_materialized_per_feed,
            'cumulative_materialization_cost_not_residency':self.decoder.total_materialization_cost,
            'C_metrics':self.decoder.metrics(),'protocol_resets':self.protocol_resets}

    def finish(self):self.events.flush();self.decoder.finish()
    def close(self):
        self.decoder.close();self.raw.close();self.index.close();self.index_reader.close();self.raw_reader.close();self.events.file.close();self.windows.close();self.liveness.close()


async def run_long_180s_owned(dvt,sdk,config,*,emit,validate_target,stop_event=None,_session=None,receive_audit=None):
    """Continuous source. emit runs in the single bounded IO/derive worker.
    _session requires synthetic=True and is for offline SDK/replay only.
    Parent owns a 220s deadline and final DVT/USB/RSD/wire/stderr audit.
    """
    if config.get('profile')!='long_180s':raise ValueError('Explicit long_180s profile required')
    probe.validate_capture(config)
    if config.get('limits'):raise ValueError('Long quotas are fixed as a unified profile')
    if _session is not None and not config.get('synthetic'):raise ValueError('Offline session requires synthetic=True')
    if not callable(validate_target):raise ValueError('Bounded target liveness/instance validator required')
    preflight=preflight_long();configure_long_wire_budget(sdk)
    root=Path(config['output']);root.mkdir(exist_ok=False)
    selected=config.get('emitter_group')
    if selected is not None and (type(selected) is not list or len(selected)!=5 or selected[0]!=config['pid']):raise ValueError('Selected emitter/PID mismatch')
    timings=StageTimings()
    output=LongOutput(root,config['pid'],emit,selected,receive_audit,timings)
    workers={name:StageWorker(name,timings,2 if name=='metadata' else PROFILE['io_s']) for name in ('raw','derive','metadata')}
    if hasattr(validate_target,'set_stage_worker'):validate_target.set_stage_worker(workers['metadata'],timings)
    session=_session or probe._make_sdk_session(BorrowedDvt(dvt),probe.Limits(),python_parser=False)
    from .activity_read_owner import ActivityReadOwner,WAITING
    read_owner=ActivityReadOwner(session.read,budget=sdk.budget)
    queue=asyncio.Queue(maxsize=2);done=asyncio.Event();raw_done=asyncio.Event();ledger_ready=asyncio.Event();halt=asyncio.Event()
    started=time.monotonic();capture_started=None;primary=None;unsettled=False;io_future=None
    received=0;last_source_ns=None;queued_bytes=0;peak_queued=0;peak_queued_bytes=0
    report={'profile':PROFILE,'preflight':preflight,'status':'failed','capture_status':'not_started','derivation_status':'not_started',
        'target_pid':config['pid'],'loss_or_drop':'unknown','outer_owner_audit':'pending','source_termination':None,'stop_tail':{'received_messages':0}}

    def fail(exc,stage):
        nonlocal primary
        observed=getattr(exc,'_probe_observed_perf_ns',time.perf_counter_ns())
        record={'stage':stage,**error(exc),'observed_perf_counter_ns':observed}
        if primary is None or observed<primary.get('observed_perf_counter_ns',observed):primary=record
        halt.set()

    async def work(fn,*args,stage='raw',seq=None):
        nonlocal io_future,unsettled
        worker=workers[stage]
        try:return await worker.run(fn,*args,seq=seq)
        except asyncio.CancelledError:
            if worker.unsettled:unsettled=True
            raise
        except Exception:
            if worker.unsettled:unsettled=True
            raise

    async def accept(kind,payload,tail=False):
        nonlocal received,last_source_ns,queued_bytes,peak_queued,peak_queued_bytes
        size=len(payload) if kind=='data' and type(payload) is bytes else len(json_bytes(probe._native_value(payload,probe.Limits()),64*1024))
        if size>PROFILE['message_bytes'] or received>=PROFILE['messages']:raise ValueError('Long receive quota')
        deadline=time.monotonic()+.25
        wait_started=time.perf_counter_ns()
        while queue.full() or queued_bytes+size>PROFILE['pending_bytes']:
            if time.monotonic()>=deadline:raise ValueError('Long bounded ingress wait exceeded')
            await asyncio.sleep(.001)
        timings.observe('receive.ingress_wait',time.perf_counter_ns()-wait_started,seq=received+1,start=wait_started)
        received+=1;last_source_ns=time.monotonic_ns();queued_bytes+=size
        audit_token=receive_audit.received(kind,payload,received) if receive_audit is not None else None
        queue.put_nowait((received,kind,payload,last_source_ns,size,audit_token))
        peak_queued=max(peak_queued,queue.qsize());peak_queued_bytes=max(peak_queued_bytes,queued_bytes)
        if tail:report['stop_tail']['received_messages']+=1

    async def receive():
        try:
            while time.monotonic()-capture_started<180 and not halt.is_set() and not (stop_event and stop_event.is_set()):
                item=await read_owner.poll(.1)
                if item is WAITING:continue
                kind,payload=item
                try:await accept(kind,payload)
                except Exception as exc:read_owner.reject_delivery(exc);raise
                read_owner.commit()
            if sdk.budget.failed.is_set():raise sdk.budget.error
            report['capture_status']='failed' if halt.is_set() else ('stopped' if stop_event and stop_event.is_set() else 'completed')
        except asyncio.CancelledError as exc:
            fail(exc,'receive_cancelled');report['capture_status']='cancelled';raise
        except Exception as exc:fail(exc,'receive');report['capture_status']='failed'
        finally:
            report['source_cutoff']={'last_received_seq':received,'host_monotonic_ns':time.monotonic_ns(),'host_perf_counter_ns':time.perf_counter_ns()}
            async def stop_owned_source():
                # Lazy creation: cancelling this task before its first turn
                # cannot leak an un-awaited stop_receiving coroutine.
                async with asyncio.timeout(PROFILE['close_s']):return await session.stop_receiving()
            closing=asyncio.create_task(stop_owned_source())
            try:
                async with asyncio.timeout(PROFILE['close_s']):
                    while read_owner.pending or not closing.done() or session.has_stop_tail_pending():
                        try:item=await read_owner.poll(.02,monitor_budget=False)
                        except Exception as exc:
                            if isinstance(exc,EOFError) or type(exc).__name__ in ('QueueShutDown','QueueShutDownError'):await closing;break
                            raise
                        if item is WAITING:continue
                        kind,payload=item
                        try:await accept(kind,payload,True)
                        except Exception as exc:read_owner.reject_delivery(exc);raise
                        read_owner.commit()
                    await closing
            except Exception as exc:
                fail(exc,'source_close')
                # A rejected retained read must not prevent the close task from
                # starting. Its existing 2s deadline remains in force.
                try:await asyncio.shield(closing)
                except Exception as secondary:report['stop_tail']['close_error']=error(secondary)
            finally:
                if not closing.done():closing.cancel()
                await asyncio.gather(closing,return_exceptions=True);done.set()

    async def persist():
        nonlocal queued_bytes
        broken=False
        while not done.is_set() or not queue.empty():
            try:item=await asyncio.wait_for(queue.get(),.1)
            except TimeoutError:continue
            seq,kind,payload,observed,size,audit_token=item
            try:
                if not broken:
                    await work(output.archive,seq,kind,payload,observed,audit_token,seq=seq)
                    sdk.budget.mark_durable_progress()
                    ledger_ready.set()
            except Exception as exc:
                broken=True
                fail(exc,'raw_persist')
            finally:queued_bytes-=size
        raw_done.set();ledger_ready.set()

    async def derive():
        report['derivation_status']='running'
        try:
            while not raw_done.is_set() or output.derive_cursor<output.safe_prefix['confirmed_index_bytes']:
                watermark=output.safe_prefix['confirmed_index_bytes']
                if output.derive_cursor<watermark:
                    await work(output.derive_next,watermark,stage='derive',seq=output.last_decoded_seq+1)
                else:
                    ledger_ready.clear()
                    try:await asyncio.wait_for(ledger_ready.wait(),.05)
                    except TimeoutError:pass
            await work(output.finish,stage='derive');report['derivation_status']='completed'
        except Exception as exc:
            fail(exc,'derive_or_ACK');report['derivation_status']='failed'
            if not workers['derive'].unsettled:
                try:await work(output.events.flush,stage='derive')
                except Exception as secondary:report['event_prefix_flush_error']=error(secondary)

    async def loop_watch():
        expected=time.perf_counter()+.02
        while not raw_done.is_set():
            await asyncio.sleep(.02);now=time.perf_counter()
            timings.observe('event_loop.lag',int(max(0,now-expected)*1e9));expected=now+.02

    async def check_binding():
        while not done.is_set() and not halt.is_set():
            try:
                with timings.span('target.validate_total'):binding=await asyncio.wait_for(validate_target(),2)
                if binding.get('pid')!=config['pid'] or (output.binding.get('instance_key') is not None and binding.get('instance_key')!=output.binding['instance_key']):
                    output.binding_invalid=True;raise ValueError('Selected process changed; no reselection')
                output.binding={**binding,'last_validated_host_ns':time.monotonic_ns()}
                await work(output.liveness.append,output.binding,stage='metadata')
                sdk.budget.mark_durable_progress()
                report['last_liveness_check_host_ns']=time.monotonic_ns()
            except Exception as exc:output.binding_invalid=True;fail(exc,'target_binding');return
            try:await asyncio.wait_for(done.wait(),5)
            except TimeoutError:pass

    tasks=[]
    try:
        async with asyncio.timeout(200):
            binding=await asyncio.wait_for(validate_target(),2)
            if binding.get('pid')!=config['pid']:raise ValueError('Selected PID changed before source start')
            output.binding=binding
            await work(output.liveness.append,binding,stage='metadata');sdk.budget.mark_durable_progress()
            if receive_audit is not None:
                if receive_audit.connection is not dvt.dtx:raise ValueError('Audit must be attached to this owned DVT before capture')
                await asyncio.wait_for(sdk.budget.guard(session.prepare()),4)
                receive_audit.bind(session)
            await asyncio.wait_for(sdk.budget.guard(session.start()),4)
            capture_started=time.monotonic();report['source_started_host_ns']=time.monotonic_ns()
            tasks=[asyncio.create_task(fn()) for fn in (receive,persist,derive,check_binding,loop_watch)]
            await asyncio.gather(*tasks)
    except asyncio.CancelledError as exc:
        fail(exc,'parent_cancel');report['parent_cancelled']=True;raise
    except Exception as exc:fail(exc,'long_capture')
    finally:
        halt.set()
        for task in tasks:
            if not task.done():task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        unsettled=unsettled or any(worker.unsettled for worker in workers.values())
        if not getattr(session,'closed',False):
            try:await asyncio.wait_for(session.close(),2)
            except Exception as exc:fail(exc,'final_close')
        if hasattr(session,'cleanup_observers'):
            session.cleanup_observers();report['source_termination']={'integrity':session.stop_integrity,'events':session.stop_trace,'source_error':session.source_error}
            if session.source_error:
                source_error=session.source_error
                if primary is None or source_error.get('observed_perf_counter_ns',float('inf'))<primary.get('observed_perf_counter_ns',float('inf')):
                    if primary is not None:report['consequence_after_source_error']=primary
                    primary=source_error
                else:report['secondary_source_error']=source_error
        if sdk.budget.failed.is_set() and primary is None:
            fail(sdk.budget.error,'receive_budget')
            if report['capture_status']!='cancelled':report['capture_status']='failed'
        report['read_handoff']=await read_owner.close()
        if not unsettled:
            report.update(durability=output.snapshot(),elapsed_s=time.monotonic()-started,
                last_received_source_host_ns=last_source_ns,received_messages=received,
                peak_ingress_messages=peak_queued,peak_ingress_bytes=peak_queued_bytes,
                target_binding=output.binding,metrics_without_update='missing_not_zero')
            report['source_activity_observed']=received>0
            report['liveness_checks_confirmed']=output.liveness.count
            if output.expected or output.orphans:
                report['parameter_coverage']='incomplete'
                if primary is None:primary={'stage':'parameter_coverage','code':'incomplete_parameter_prefix','reason':'Pending or orphan native argument rows'}
            else:report['parameter_coverage']='complete'
            if primary is None and report['derivation_status']=='completed':report['status']='stopped' if report['capture_status']=='stopped' else 'completed'
            output.close()
        else:
            report['unsettled_io_requires_parent_reap']=True
            report['durability_as_of_timeout']=dict(output.safe_prefix)
        report['error']=primary;report['wire_budget_at_capture_return']=sdk.budget.snapshot()
        report['stage_timing']=timings.snapshot()
        report['pipeline_storage']={'raw_ingress_messages':2,'raw_ingress_bytes':PROFILE['pending_bytes'],
            'derivation_backlog':'confirmed disk ledger; original archive quotas unchanged',
            'derivation_payloads_in_RAM':1,'derivation_payload_bytes_limit':PROFILE['message_bytes'],
            'raw_consumer_seq':output.confirmed_messages,'derived_seq':output.last_decoded_seq}
        for worker in workers.values():worker.close()
        if receive_audit is not None:
            report['receive_audit']={'directory':str(receive_audit.root.resolve()),'status':'pending_owner_finalization',
                'fault':receive_audit.journal.fault,'first_error':receive_audit.first_error}
        with (root/'manifest.json').open('xb') as stream:
            stream.write(json_bytes(report,PROFILE['report_bytes']));stream.flush();os.fsync(stream.fileno())
    return report


async def run_receive_diagnostic_owned(dvt,sdk,config,*,emit,validate_target,receive_audit,duration_s=25,stop_event=None,_session=None):
    """One explicit 20..30s diagnostic on the existing single Activity source.
    Caller owns/attaches ReceiveAudit and finalizes it after DVT close. No opener.
    """
    if type(duration_s) not in (int,float) or not 20<=duration_s<=30:raise ValueError('Diagnostic duration must be 20..30 seconds')
    if receive_audit is None:raise ValueError('Explicit caller-owned ReceiveAudit required')
    stopped=asyncio.Event()
    async def deadline():
        if stop_event is None:await asyncio.sleep(duration_s)
        else:
            try:await asyncio.wait_for(stop_event.wait(),duration_s)
            except TimeoutError:pass
        stopped.set()
    timer=asyncio.create_task(deadline())
    try:
        result=await run_long_180s_owned(dvt,sdk,config,emit=emit,validate_target=validate_target,
            stop_event=stopped,_session=_session,receive_audit=receive_audit)
        return {'diagnostic_duration_s':duration_s,'single_attempt':True,'capture':result,
            'receive_audit_finalization':'required_after_outer_owner_close'}
    finally:
        timer.cancel();await asyncio.gather(timer,return_exceptions=True)
