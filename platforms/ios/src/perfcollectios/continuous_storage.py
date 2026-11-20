"""Finite disk-coordinated source segments and independent delivery evidence."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import threading
import time
from contextlib import contextmanager
from .activity_stages import StageTimings

from .continuous_codec import packed,RECORD_BYTES
from .continuous_contract import COREPROFILE_FRAME_SOURCE,PROJECTION_REF_ENCODING

SOURCES=('app_frames','sysmon','network','graphics')
DERIVED={'app_frames':'frame-windows.jsonl','sysmon':'process-observations.jsonl',
         'network':'network-observations.jsonl','graphics':'graphics-observations.jsonl'}


class DiskBudget:
    def __init__(self,root,policy):
        self.root=root;self.policy=policy;self.lock=threading.Lock();self.charged=0;self.native=0;self.segments=0
        self.counters={};self.fault=None;self.application_write_bytes=0
        self.wall_timings=None;self.cpu_timings=None
    @contextmanager
    def timed(self,name):
        start=time.perf_counter_ns();cpu=time.thread_time_ns()
        try:yield
        finally:
            if self.wall_timings is not None:self.wall_timings.observe(name,time.perf_counter_ns()-start,start=start)
            if self.cpu_timings is not None:self.cpu_timings.observe(name,time.thread_time_ns()-cpu,start=start)
    def reserve(self,length,*,native=False,final=False):
        if type(length) is not int or length<0:raise ValueError('Invalid disk reservation')
        with self.lock:
            limit=self.policy['max_archive_bytes']-(0 if final else self.policy['finalization_reserve_bytes'])
            if self.charged+length>limit:raise ValueError('storage_budget_exhausted: archive')
            if native and self.native+length>self.policy['max_data_bytes']:raise ValueError('storage_budget_exhausted: native payload')
            with self.timed('storage.reserve_check'):
                if shutil.disk_usage(self.root).free-length<self.policy['min_free_bytes']:raise OSError('storage_low_space')
            self.charged+=length
            if native:self.native+=length
    def segment(self):
        with self.lock:
            if self.segments>=self.policy['max_segments']:raise ValueError('storage_budget_exhausted: segments')
            self.segments+=1
    def count(self,key,limit):
        with self.lock:
            value=self.counters.get(key,0)+1
            if value>limit:raise ValueError('session count quota: '+key)
            self.counters[key]=value
            return value
    def wrote(self,length):
        with self.lock:self.application_write_bytes+=length
    def snapshot(self):
        with self.lock:return {'charged_archive_bytes':self.charged,'native_payload_bytes':self.native,'application_write_bytes':self.application_write_bytes,
            'segments_created':self.segments,'counters':dict(self.counters),'policy':dict(self.policy)}


class ConfirmedFile:
    def __init__(self,path,budget,*,native=False):
        self.path=path;self.budget=budget;self.native=native;self.file=path.open('xb')
        self.length=0;self.sha=hashlib.sha256();self.failed=False
    def append(self,raw,*,final=False):
        if self.failed:raise OSError('Evidence file failed; cannot append')
        self.budget.reserve(len(raw),native=self.native,final=final);offset=self.length
        try:
            with self.budget.timed('storage.write'):
                count=self.file.write(raw);self.budget.wrote(count)
                if count!=len(raw):raise OSError('Short evidence write')
            with self.budget.timed('storage.fsync'):self.file.flush();os.fsync(self.file.fileno())
        except BaseException:self.failed=True;raise
        self.sha.update(raw);self.length+=len(raw)
        return {'file':self.path.name,'offset':offset,'length':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}
    def seal(self):return {'file':self.path.name,'length':self.length,'sha256':self.sha.hexdigest(),'failed':self.failed}
    def close(self):self.file.close()


class Archive:
    def __init__(self,root,request):
        self.root=Path(root);self.root.mkdir(exist_ok=False);self.request=request;self.config=request['continuous']
        self.budget=DiskBudget(self.root,self.config['storage']);self.catalog_lock=threading.Lock()
        self.catalog=ConfirmedFile(self.root/'segments.jsonl',self.budget)
        session=ConfirmedFile(self.root/'session.json',self.budget)
        try:session.append(packed({'format':'ios-continuous-session-v2' if self.config.get('schema_version',1)==2 else 'ios-continuous-session-v1','request':request}))
        finally:session.close()
        self.sources={source:SourceArchive(self,source) for source in SOURCES}
    def pack(self,value):
        with self.budget.timed('storage.json_encode'):return packed(value)
    def catalog_event(self,value):
        value={**value,'stream':'delivery' if value['source']=='delivery' else 'source'}
        with self.catalog_lock:return self.catalog.append(self.pack(value),final=True)
    def atomic_json(self,path,value,*,reserved=False):
        raw=self.pack(value)
        if not reserved:self.budget.reserve(len(raw),final=True)
        temporary=path.with_name(path.name+'.tmp')
        with self.budget.timed('storage.seal'):
            with temporary.open('xb') as stream:
                count=stream.write(raw);self.budget.wrote(count)
                if count!=len(raw):raise OSError('Short seal write')
                stream.flush();os.fsync(stream.fileno())
            os.replace(temporary,path)
        return {'file':path.name,'length':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}
    def final_manifest(self,receipt):
        before=self.budget.snapshot();charged=before['charged_archive_bytes'];size=0
        for _ in range(10):
            receipt['archive']={**before,'charged_archive_bytes':charged+size,
                'application_write_bytes':before['application_write_bytes']+size}
            updated=len(packed(receipt))
            if updated==size:break
            size=updated
        else:raise ValueError('Manifest size accounting did not converge')
        self.budget.reserve(size,final=True)
        self.atomic_json(self.root/'manifest.json',receipt,reserved=True)
    def close(self):self.catalog.close()


class SourceArchive:
    """One raw writer, one derived writer, one disk cursor per source."""
    def __init__(self,archive,source):
        self.archive=archive;self.source=source;self.root=archive.root/'segments'/source
        self.segment=-1;self.files={};self.message_count=0;self.native_bytes=0;self.started=None;self.previous_seal=None
        self.confirmed_seq=0;self.total_native_bytes=0;self.derived_native_bytes=0
        self.raw_done=False;self.raw_seals=0;self.derived_seq=0;self.derived_seals=0
        self.reader_segment=0;self.reader_offset=0;self.derived_files={};self.observations=0;self.raw_first_seq=1
        self.schema=None;self.schema_ref=None;self.app_frames_data_limit=1024**2
        self.continuity={}
    def directory(self,segment):return self.root/f'{segment:06d}'
    def reference(self,ref,seq,segment=None):
        return {'run_id':self.archive.config['run_id'],'source':self.source,
            'segment_id':self.segment if segment is None else segment,**ref,'source_seq':seq}
    def _open(self):
        self.archive.budget.segment();self.segment+=1
        if self.segment>999999:raise ValueError('Segment field width exceeded')
        path=self.directory(self.segment);path.mkdir(parents=True,exist_ok=False)
        self.files={};self.native_bytes=self.message_count=0;self.started=time.perf_counter_ns();self.raw_first_seq=self.confirmed_seq+1
        if self.schema is not None:
            ref=self._file('source-status.jsonl').append(packed({'kind':'source_schema','schema':self.schema}))
            self.schema_ref=self.reference(ref,self.raw_first_seq)
    def _file(self,name,native=False):
        if name not in self.files:self.files[name]=ConfirmedFile(self.directory(self.segment)/name,self.archive.budget,native=native)
        return self.files[name]
    def seal_raw(self):
        if self.segment<0 or not self.files:return
        if not self.message_count or any(file.failed for file in self.files.values()):
            self.archive.catalog_event({'state':'raw_incomplete','source':self.source,'segment_id':self.segment,
                'confirmed_source_seq':self.confirmed_seq,'files':[file.seal() for file in self.files.values()]})
            for file in self.files.values():file.close()
            self.files={};return
        value={'format':'ios-continuous-observation-seal-v2' if self.archive.config.get('schema_version',1)==2 else 'ios-continuous-raw-seal-v1','source':self.source,'segment_id':self.segment,
            'first_source_seq':self.raw_first_seq,'last_source_seq':self.confirmed_seq,
            'native_payload_bytes':self.native_bytes,'previous_raw_seal_sha256':self.previous_seal,
            'files':[file.seal() for file in self.files.values()]}
        ref=self.archive.atomic_json(self.directory(self.segment)/'raw-seal.json',value)
        self.archive.catalog_event({'state':'raw_sealed','source':self.source,'segment_id':self.segment,'seal':ref})
        self.previous_seal=ref['sha256'];self.raw_seals+=1
        for file in self.files.values():file.close()
        self.files={}
    def append_native(self,kind,payload,observed,*,encoded_payload=None):
        if self.raw_done:raise ValueError('Source raw archive already closed')
        seq=self.confirmed_seq+1
        binary=self.source=='app_frames' and kind=='data'
        if binary:
            if type(payload) is not bytes or len(payload)>self.app_frames_data_limit:raise ValueError('Frame source DATA bound/type')
            raw=payload;name='payloads.bin'
        else:raw=self.archive.pack({'kind':kind,'decoded_payload':encoded_payload,'observed_host_perf_ns':observed});name='native-packets.jsonl'
        # Activity notifications live in its payload index, not a second
        # unapproved native-packets file.
        if self.source=='app_frames' and not binary:name=None
        estimate=len(raw)
        if name is None:
            prototype={'source_seq':seq,'kind':kind,'observed_host_perf_ns':observed,'native_ref':None,'decoded_payload':encoded_payload}
            candidates=[dict(prototype)]
            if self.schema is not None:
                schema_raw=packed({'kind':'source_schema','schema':self.schema})
                for segment,first in [(max(0,self.segment),self.raw_first_seq),(self.segment+1,seq)]:
                    schema_ref=self.reference({'file':'source-status.jsonl','offset':0,'length':len(schema_raw),
                        'sha256':hashlib.sha256(schema_raw).hexdigest()},first,max(0,segment))
                    candidates.append({**prototype,'schema_ref':schema_ref})
            estimate=max(len(packed(candidate)) for candidate in candidates)
        policy=self.archive.config['storage']
        if estimate>policy['segment_max_data_bytes']:raise ValueError('One native message exceeds segment budget')
        rotate=(self.segment<0 or (self.message_count and (self.native_bytes+estimate>policy['segment_max_data_bytes'] or
            self.message_count>=policy['segment_max_messages'] or (observed-self.started)/1e9>=policy['segment_target_duration_s'])))
        if rotate:
            self.seal_raw();self._open()
            self.started=observed
        self.archive.budget.count('source_messages',self.archive.config['limits']['max_source_messages'])
        ref=self.reference(self._file(name,True).append(raw),seq) if name else None
        entry={'source_seq':seq,'kind':kind,'observed_host_perf_ns':observed,'native_ref':ref}
        if self.schema_ref is not None:entry['schema_ref']=self.schema_ref
        if self.source=='app_frames' and not binary:
            entry['decoded_payload']=encoded_payload
            # This index line is also the native notification evidence.
        index_raw=self.archive.pack(entry)
        index=self._file('payloads.jsonl',self.source=='app_frames' and not binary).append(index_raw)
        if ref is None:ref=self.reference(index,seq);entry['native_ref']=ref
        amount=len(raw) if name else len(index_raw)
        self.native_bytes+=amount;self.total_native_bytes+=amount;self.message_count+=1;self.confirmed_seq=seq
        return entry
    def finish_raw(self):
        self.seal_raw();self.raw_done=True
    def read_next(self):
        """Read exactly one fsynced source record; no in-memory backlog list."""
        if self.derived_seq>=self.confirmed_seq:return None
        while True:
            path=self.directory(self.reader_segment)/'payloads.jsonl'
            with path.open('rb') as stream:
                stream.seek(self.reader_offset);line=stream.readline(RECORD_BYTES+1)
                end=stream.tell()
            if not line:
                if not (path.parent/'raw-seal.json').exists():return None
                self.finish_derived_segment();self.reader_segment+=1;self.reader_offset=0;continue
            if len(line)>RECORD_BYTES:raise ValueError('Oversize source index record')
            if not line.endswith(b'\n'):return None
            entry=json.loads(line)
            if entry['source_seq']>self.confirmed_seq:return None
            if entry['source_seq']!=self.derived_seq+1:raise ValueError('Source ledger sequence gap')
            ref=entry['native_ref']
            if ref is None:
                ref=self.reference({'file':'payloads.jsonl','offset':self.reader_offset,'length':len(line),
                    'sha256':hashlib.sha256(line).hexdigest()},entry['source_seq'],self.reader_segment)
                payload=None
            else:
                allowed={'payloads.bin'} if self.source=='app_frames' else {'native-packets.jsonl'}
                if ref['file'] not in allowed or ref['segment_id']!=self.reader_segment or ref['source']!=self.source:
                    raise ValueError('Native evidence reference target')
                if not 0<=ref['offset'] or not 0<=ref['length']<=RECORD_BYTES:raise ValueError('Native reference range')
                with (path.parent/ref['file']).open('rb') as stream:
                    stream.seek(ref['offset']);payload=stream.read(ref['length'])
                if len(payload)!=ref['length'] or hashlib.sha256(payload).hexdigest()!=ref['sha256']:raise ValueError('Native evidence hash mismatch')
            entry['native_ref']=ref;entry['_reader_end']=end;entry['_payload']=payload
            return entry
    def commit_derived(self,entry):
        self.reader_offset=entry['_reader_end'];self.derived_seq=entry['source_seq']
        self.derived_native_bytes+=entry['native_ref']['length']
    def append_derived(self,name,value,seq):
        allowed={DERIVED[self.source],'projections.jsonl','target-liveness.jsonl','source-status.jsonl'}
        if self.source=='app_frames':allowed.add('selected-events.jsonl')
        if name not in allowed:raise ValueError('Derived file not in source whitelist')
        if name==DERIVED[self.source]:self.archive.budget.count('native_event_rows',self.archive.config['limits']['max_native_event_rows'])
        if name not in self.derived_files:
            self.derived_files[name]=ConfirmedFile(self.directory(self.reader_segment)/name,self.archive.budget)
        ref=self.derived_files[name].append(self.archive.pack(value))
        return self.reference(ref,seq,self.reader_segment)
    def append_event_batch(self,raw,seq):
        if self.source!='app_frames' or type(raw) is not bytes or len(raw)>64*1024:raise ValueError('Bounded Activity event batch required')
        name='selected-events.jsonl'
        if name not in self.derived_files:self.derived_files[name]=ConfirmedFile(self.directory(self.reader_segment)/name,self.archive.budget)
        return self.reference(self.derived_files[name].append(raw),seq,self.reader_segment)
    def finish_derived_segment(self):
        directory=self.directory(self.reader_segment)
        if not (directory/'raw-seal.json').exists():raise ValueError('Derived seal requires raw seal')
        if (directory/'derived-seal.json').exists():return
        raw=(directory/'raw-seal.json').read_bytes();raw_seal=json.loads(raw)
        if self.derived_seq<raw_seal['last_source_seq']:raise ValueError('Cannot seal unprocessed source prefix')
        value={'format':'ios-continuous-derived-seal-v1','source':self.source,'segment_id':self.reader_segment,
            'raw_seal_sha256':hashlib.sha256(raw).hexdigest(),'last_derived_source_seq':self.derived_seq,
            'continuity':dict(self.continuity),'files':[file.seal() for file in self.derived_files.values()]}
        ref=self.archive.atomic_json(directory/'derived-seal.json',value)
        self.archive.catalog_event({'state':'derived_sealed','source':self.source,'segment_id':self.reader_segment,'seal':ref})
        for file in self.derived_files.values():file.close()
        self.derived_files={};self.derived_seals+=1
    def finish_derived(self):
        if self.segment>=0:self.finish_derived_segment()
    def close_files(self):
        for file in (*self.files.values(),*self.derived_files.values()):file.close()


class ProjectionCursor:
    def __init__(self,source):self.source=source;self.segment=0;self.offset=0;self.count=0
    def next(self):
        if self.count>=self.source.observations:return None
        while self.segment<=self.source.reader_segment:
            directory=self.source.directory(self.segment);path=directory/'projections.jsonl'
            line=b'';end=self.offset
            if path.exists():
                with path.open('rb') as stream:
                    stream.seek(self.offset);line=stream.readline(RECORD_BYTES+1);end=stream.tell()
            if line:
                if len(line)>RECORD_BYTES or not line.endswith(b'\n'):raise ValueError('Projection record bound')
                item=json.loads(line)
                if item['sample']['source_observation_seq']!=self.count:raise ValueError('Projection observation sequence')
                ref=self.source.reference({'file':'projections.jsonl','offset':self.offset,'length':len(line),
                    'sha256':hashlib.sha256(line).hexdigest()},item['source_seq'],self.segment)
                item['evidence_refs']['projection']=ref
                return item,end
            if (directory/'derived-seal.json').exists():self.segment+=1;self.offset=0
            else:return None
        return None
    def commit(self,end):self.offset=end;self.count+=1


def delivery_point(projection,seq,reference):
    point={key:projection[key] for key in ('format','run_id','source','sample','evidence_refs')}
    point['sample']={**point['sample'],'sample_id':point['run_id']+':'+str(seq),'index':seq}
    point['evidence_refs']={**point['evidence_refs'],'projection':reference}
    return point


class DeliveryArchive:
    def __init__(self,archive,emit):
        self.archive=archive;self.emit=emit;self.segment=-1;self.files={};self.count=0;self.ACKs=0;self.observed_ACKs=0
        self.segment_points=0;self.segment_bytes=0;self.started=0;self.previous_seal=None;self.seals=0;self.pending_observed=None
        self.cursors=[ProjectionCursor(archive.sources[source]) for source in SOURCES];self.round_robin=0
        self.ACKs_by_source={s:0 for s in SOURCES};self.latencies=StageTimings();self.first_ACK_perf_ns=None
        self.reference_delivery=archive.config.get('delivery_encoding')==PROJECTION_REF_ENCODING
        self.prioritize_frames=(self.reference_delivery and archive.config.get('schema_version')==2
                                and archive.config.get('frame_source')==COREPROFILE_FRAME_SOURCE)
        self.last_was_frame=False
    def _open(self):
        self.archive.budget.segment();self.segment+=1
        if self.segment>999999:raise ValueError('Delivery segment width')
        directory=self.archive.root/'delivery'/f'{self.segment:06d}';directory.mkdir(parents=True,exist_ok=False)
        self.files={name:ConfirmedFile(directory/name,self.archive.budget) for name in ('points.jsonl','acknowledgements.jsonl')}
        self.segment_points=self.segment_bytes=0;self.started=time.perf_counter_ns()
    def _candidate_order(self):
        order=tuple((self.round_robin+shift)%len(SOURCES) for shift in range(len(SOURCES)))
        if not self.prioritize_frames:return order
        frame=SOURCES.index('app_frames')
        others=tuple(index for index in order if index!=frame)
        return (*others,frame) if self.last_was_frame else (frame,*others)

    def deliver_next(self):
        for index in self._candidate_order():
            cursor=self.cursors[index];candidate=cursor.next()
            if candidate is None:continue
            if cursor.source.source=='network' and self.ACKs_by_source['sysmon']==0:continue
            item,end=candidate;seq=self.count;reference=item['evidence_refs']['projection']
            point=delivery_point(item,seq,reference)
            envelope={'seq':seq,'point':point};raw=self.archive.pack(envelope);policy=self.archive.config['storage']
            if len(raw)>1024**2:raise ValueError('Public continuous point byte bound')
            if self.reference_delivery:raw=self.archive.pack({'seq':seq,'projection':reference})
            if len(raw)>policy['segment_max_data_bytes']:raise ValueError('Point exceeds delivery segment byte budget')
            if self.segment<0 or (self.segment_points and (self.segment_bytes+len(raw)>policy['segment_max_data_bytes'] or
                self.segment_points>=policy['segment_max_messages'] or (time.perf_counter_ns()-self.started)/1e9>=policy['segment_target_duration_s'])):
                self.seal();self._open()
            self.archive.budget.count('points',self.archive.config['limits']['max_points'])
            self.files['points.jsonl'].append(raw);self.count+=1;self.segment_points+=1;self.segment_bytes+=len(raw)
            self.pending_observed=point['sample']['source_timestamp']['value']
            if self.emit(point) is not True:raise ValueError('Continuous public receiver did not ACK point')
            self.observed_ACKs+=1
            ack_time=time.perf_counter_ns()
            self.latencies.observe(point['source']+'.observation_to_ACK',ack_time-self.pending_observed,
                seq=seq,start=self.pending_observed)
            if self.first_ACK_perf_ns is None:self.first_ACK_perf_ns=ack_time
            self.files['acknowledgements.jsonl'].append(packed({'seq':seq,'ack_observed_host_perf_ns':time.perf_counter_ns()}))
            self.ACKs+=1;self.ACKs_by_source[point['source']]+=1;self.pending_observed=None;cursor.commit(end)
            self.last_was_frame=point['source']=='app_frames'
            if not self.prioritize_frames or not self.last_was_frame:self.round_robin=(index+1)%len(SOURCES)
            return envelope
        return None
    def seal(self):
        if not self.files:return
        directory=self.archive.root/'delivery'/f'{self.segment:06d}'
        value={'format':'ios-continuous-delivery-seal-v2' if self.reference_delivery else 'ios-continuous-delivery-seal-v1','segment_id':self.segment,
            'last_point_seq':self.count-1,'observed_ACKs':self.observed_ACKs,'locally_confirmed_ACKs':self.ACKs,
            'previous_delivery_seal_sha256':self.previous_seal,'files':[file.seal() for file in self.files.values()]}
        ref=self.archive.atomic_json(directory/'seal.json',value)
        self.archive.catalog_event({'state':'delivery_sealed','source':'delivery','segment_id':self.segment,'seal':ref})
        self.previous_seal=ref['sha256'];self.seals+=1
        for file in self.files.values():file.close()
        self.files={}
    def close_files(self):
        for file in self.files.values():file.close()
