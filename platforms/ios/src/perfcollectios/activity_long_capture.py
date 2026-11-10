"""Offline re-derivation of confirmed long Activity archives."""
import ctypes as ct
from dataclasses import asdict
import hashlib
import os
from pathlib import Path
import time

from . import activity_frame_probe as probe, native_activity_decoder as native, frame_presented_stats as stats
from .app_sync_diagnostic import Ledger, json_bytes
from .activity_stages import StageTimings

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
    def __init__(self,root,pid,emit,emitter_group=None):
        self.root,self.pid,self.emit,self.emitter_group=root,pid,emit,emitter_group
        self.timings=StageTimings()
        self.raw=(root/'payloads.bin').open('xb');self.index=Ledger(root,'payloads.jsonl',PROFILE['index_bytes'],64*1024)
        self.events=EventArchive(root);self.windows=Ledger(root,'frame-windows.jsonl',PROFILE['window_bytes'],64*1024)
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

    def archive(self,seq,kind,payload,observed_ns):
        ref=None
        if kind=='data':
            if type(payload) is not bytes or len(payload)>PROFILE['message_bytes'] or self.raw_bytes+len(payload)>PROFILE['raw_bytes']:raise ValueError('Long raw DATA quota/type')
            ref={'file':'payloads.bin','seq':seq,'offset':self.raw_bytes,'length':len(payload),'sha256':hashlib.sha256(payload).hexdigest(),
                 'host_received_at':probe._host_time(),'host_received_monotonic_ns':observed_ns,'identity':'original_DTX_DATA_payload'}
            with self.timings.span('raw.write_fsync',seq):self.raw.write(payload);self.raw.flush();os.fsync(self.raw.fileno())
            with self.timings.span('index.write_fsync',seq):self.index.append({'seq':seq,'kind':'data','raw_ref':ref})
            self.raw_bytes+=len(payload)
        elif kind=='plist':
            mapping=probe._time_mapping_from_decoded(payload)
            with self.timings.span('index.write_fsync',seq):
                self.index.append({'seq':seq,'kind':'plist','identity':'decoded_only','decoded_payload':probe._native_value(payload,probe.Limits()),'time_mapping':mapping,'host_received_monotonic_ns':observed_ns})
        else:raise ValueError('Unknown Activity message kind')
        self.confirmed_messages=seq;self.last_confirmed_ns=time.monotonic_ns()
        self.safe_prefix={'confirmed_source_messages':seq,'confirmed_DATA_bytes':self.raw_bytes,'confirmed_index_bytes':self.index.offset}
        return {'seq':seq,'kind':kind,'raw_ref':ref,'time_mapping':mapping if kind=='plist' else None}

    def consume(self,seq,kind,payload,observed_ns):
        entry=self.archive(seq,kind,payload,observed_ns)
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
        self.decoder.close();self.raw.close();self.index.close();self.events.file.close();self.windows.close()
