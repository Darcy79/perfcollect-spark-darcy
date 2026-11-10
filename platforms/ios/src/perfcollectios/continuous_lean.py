"""Schema 2 direct derivation with permanent summaries and one shared raw ring."""
from collections import deque
import hashlib
import os
import threading
import time
from .continuous_codec import packed,encode,decode
from .continuous_storage import Archive,SourceArchive,ConfirmedFile

class RawWindow:
    def __init__(self,archive,capacity):
        self.archive=archive;self.capacity=capacity;self.lock=threading.Lock()
        self.path=archive.root/'raw-window.bin';self.buffer=bytearray(capacity)
        self.cursor=0;self.logical_end=0;self.length=0;self.entries=deque();self.evicted=0;self.written=0;self.finalized=False
    def append(self,source,seq,kind,observed,raw,digest):
        if not 0<len(raw)<=self.capacity:raise ValueError('Raw window record bound')
        with self.lock:
            if self.finalized:raise ValueError('Raw window already finalized')
            logical_start=self.logical_end
            if logical_start%self.capacity+len(raw)>self.capacity:
                logical_start+=self.capacity-logical_start%self.capacity
            self.logical_end=logical_start+len(raw)
            while self.entries and (len(self.entries)>=4096 or self.entries[0]['logical_start']<self.logical_end-self.capacity):
                self.entries.popleft();self.evicted+=1
            start=logical_start%self.capacity;end=start+len(raw)
            self.buffer[start:end]=raw
            self.length=max(self.length,end);self.cursor=end;self.written+=len(raw)
            self.entries.append({'source':source,'source_seq':seq,'kind':kind,'offset':start,
                'length':len(raw),'sha256':digest,'observed_host_perf_ns':observed,'logical_start':logical_start})
    def finalize(self):
        with self.lock:
            if self.finalized:return
            self.archive.budget.reserve(self.length,native=True)
            with self.path.open('xb') as stream:
                count=stream.write(memoryview(self.buffer)[:self.length]);self.archive.budget.wrote(count)
                if count!=self.length:raise OSError('Short raw window final write')
                stream.flush();os.fsync(stream.fileno())
            value={'format':'ios-raw-window-v2','capacity_bytes':self.capacity,'physical_bytes':self.length,
                'logical_end':self.logical_end,'retained_bytes':sum(e['length'] for e in self.entries),'evicted_records':self.evicted,
                'total_observed_bytes':self.written,'raw_window_write_bytes':self.length,
                'persistence':'memory_until_finalize','hard_exit_window_available':False,'raw_history_complete':False,'entries':list(self.entries)}
            self.archive.atomic_json(self.archive.root/'raw-window-index.json',value)
            self.finalized=True
    def close(self):
        self.buffer=bytearray()

class BufferedObservations(ConfirmedFile):
    def __init__(self,path,budget):
        super().__init__(path,budget)
        self.confirmed_length=0
    def append(self,raw,*,final=False):
        if self.failed:raise OSError('Observation file failed')
        self.budget.reserve(len(raw),final=final)
        offset=self.length
        try:
            count=self.file.write(raw);self.budget.wrote(count)
            if count!=len(raw):raise OSError('Short observation write')
        except BaseException:self.failed=True;raise
        self.sha.update(raw);self.length+=len(raw)
        if self.length-self.confirmed_length>=64*1024:self.confirm()
        return {'file':self.path.name,'offset':offset,'length':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}
    def confirm(self):
        if self.confirmed_length==self.length:return
        try:self.file.flush();os.fsync(self.file.fileno())
        except BaseException:self.failed=True;raise
        self.confirmed_length=self.length
    def seal(self):
        self.confirm()
        return super().seal()

class LeanSource(SourceArchive):
    def append_native(self,kind,payload,observed,*,encoded_payload=None):
        if self.raw_done:raise ValueError('Source already closed')
        if kind not in ('data','plist'):raise ValueError('Unknown native packet kind')
        if kind=='data' and type(payload) is not bytes:raise ValueError('DATA must be original bytes')
        if self.source=='app_frames' and kind=='data' and len(payload)>self.app_frames_data_limit:raise ValueError('Frame source DATA bound')
        encoded=encode(payload) if kind=='plist' else None
        raw=payload if kind=='data' else packed(encoded)
        if not 0<=len(raw)<=4*1024**2:raise ValueError('Direct native packet bound')
        policy=self.archive.config['storage']
        if self.segment<0:self._open()
        elif self.message_count and (self.message_count>=policy['segment_max_messages'] or
            (observed-self.started)/1e9>=policy['segment_target_duration_s']):
            self.seal_raw();self.finish_derived_segment();self.reader_segment+=1;self.reader_offset=0;self._open()
        if not self.message_count:self.started=observed
        seq=self.confirmed_seq+1
        self.archive.budget.count('source_messages',self.archive.config['limits']['max_source_messages'])
        digest=hashlib.sha256(raw).hexdigest()
        descriptor={'format':'ios-source-observation-v2','source':self.source,'source_seq':seq,
            'kind':kind,'observed_host_perf_ns':observed,'payload_bytes':len(raw),'payload_sha256':digest,
            'retention':'optional_rolling_raw_window','permanent_native_payload':False}
        reference=self.reference(self._file('observations.jsonl').append(packed(descriptor)),seq)
        self.confirmed_seq=seq;self.message_count+=1;self.native_bytes+=len(raw);self.total_native_bytes+=len(raw)
        entry={'source_seq':seq,'kind':kind,'observed_host_perf_ns':observed,'native_ref':reference,
            '_direct_packet':payload,'_payload':payload,'_retained_raw':raw,'_payload_digest':digest}
        if kind=='plist':
            entry['_direct_decoded']=decode(encoded)
            if self.source=='app_frames':entry['decoded_payload']=encoded
        return entry
    def _file(self,name,native=False):
        if name=='observations.jsonl':
            if name not in self.files:self.files[name]=BufferedObservations(self.directory(self.segment)/name,self.archive.budget)
            return self.files[name]
        return super()._file(name,native)
    def append_derived(self,name,value,seq):
        if 'observations.jsonl' in self.files:self.files['observations.jsonl'].confirm()
        return super().append_derived(name,value,seq)
    def read_next(self):raise RuntimeError('Schema 2 derives directly from owned input')
    def commit_derived(self,entry):
        if entry['source_seq']!=self.derived_seq+1:raise ValueError('Direct source sequence gap')
        raw=entry['_retained_raw']
        if raw:self.archive.raw_window.append(self.source,entry['source_seq'],entry['kind'],entry['observed_host_perf_ns'],raw,entry['_payload_digest'])
        self.derived_seq=entry['source_seq'];self.derived_native_bytes+=len(raw)
    def append_event_batch(self,raw,seq):
        # Native parameters are still checked in Frames; full event rows expire.
        if self.source!='app_frames' or type(raw) is not bytes or len(raw)>64*1024:
            raise ValueError('Selected event batch bound')
        return None

class LeanArchive(Archive):
    def __init__(self,root,request):
        super().__init__(root,request)
        self.sources={source:LeanSource(self,source) for source in self.sources}
        self.raw_window=RawWindow(self,self.config['raw_retention_bytes'])
    def final_manifest(self,receipt):
        self.raw_window.finalize()
        receipt['format']='ios-continuous-receipt-v2'
        receipt['schema_version']=2
        receipt['raw_retention']={'capacity_bytes':self.config['raw_retention_bytes'],
            'raw_history_complete':False,'index_file':'raw-window-index.json','raw_file':'raw-window.bin'}
        super().final_manifest(receipt)
    def close(self):
        self.raw_window.close();super().close()
