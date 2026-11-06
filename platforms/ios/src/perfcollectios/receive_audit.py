"""Explicit instance-only DTX→Tap→confirmed-archive provenance, metadata only.

This observes the installed bounded fragment gate; it does not replace SDK
reassembly, reorder input, infer identifier gaps, or recover a failed decoder.
"""
import asyncio
from collections import deque,OrderedDict
from contextvars import ContextVar
import hashlib
import json
from pathlib import Path
import queue
import threading
import time
import os

LIMITS={'records':65536,'bytes':32*1024**2,'record_bytes':2048,
    'writer_records':64,'writer_bytes':128*1024,'pending_messages':64,
    'fragment_groups':5,'fragments_per_message':64,'recent_messages':256,
    'close_s':2,'enqueue_wait_s':.05,'summary_bytes':64*1024}
CURRENT=ContextVar('perfcollect_receive_audit',default=None)


def digest(value):return hashlib.sha256(value).hexdigest()


def fingerprint(kind,payload):
    if kind=='data':return {'domain':'Activity_DATA','length':len(payload),'sha256':digest(payload)}
    from .activity_frame_probe import _native_value,Limits
    value=_native_value(payload,Limits())
    raw=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode('utf-8')
    if len(raw)>64*1024:raise AuditError('decoded_notification_fingerprint_bound')
    return {'domain':'decoded_notification_canonical_JSON','length':len(raw),'sha256':digest(raw)}


class AuditError(RuntimeError):
    code='receive_audit_failed'
    stage='receive_audit'


class Journal:
    """One finite metadata writer; no payloads, no unbounded executor backlog."""
    def __init__(self,root,limits):
        self.root=root;self.limits=limits;self.lock=threading.Lock()
        self.producer=threading.Lock();self.waits=self.wait_ns=0
        self.queue=queue.Queue(maxsize=limits['writer_records']);self.stopping=threading.Event()
        self.records=self.reserved_bytes=self.committed_records=self.committed_bytes=self.queued_bytes=0
        self.peak_records=self.peak_bytes=0;self.fault=None;self.write_ns=0
        self.file=(root/'receive-events.jsonl').open('xb')
        self.thread=threading.Thread(target=self._writer,name='ios-receive-audit',daemon=True);self.thread.start()

    def _fault(self,reason):
        if self.fault is None:self.fault=str(reason)[:512]

    def emit(self,event,**fields):
        start=time.monotonic_ns();deadline=time.monotonic()+self.limits['enqueue_wait_s'];waited=False
        if not self.producer.acquire(timeout=self.limits['enqueue_wait_s']):
            with self.lock:self._fault('audit_writer_producer_wait_timeout')
            raise AuditError(self.fault)
        try:
            value={'n':self.records+1,'host_monotonic_ns':time.monotonic_ns(),'event':event,**fields}
            raw=(json.dumps(value,ensure_ascii=False,separators=(',',':'),allow_nan=False)+'\n').encode('utf-8')
            while True:
                with self.lock:
                    if self.fault:raise AuditError(self.fault)
                    if self.stopping.is_set():raise AuditError('audit_write_after_close')
                    if len(raw)>self.limits['record_bytes'] or self.records>=self.limits['records'] or self.reserved_bytes+len(raw)>self.limits['bytes']:
                        self._fault('audit_record_or_byte_capacity');raise AuditError(self.fault)
                    if not self.queue.full() and self.queued_bytes+len(raw)<=self.limits['writer_bytes']:
                        self.queue.put_nowait(raw);self.records+=1;self.reserved_bytes+=len(raw);self.queued_bytes+=len(raw)
                        self.peak_records=max(self.peak_records,self.queue.qsize());self.peak_bytes=max(self.peak_bytes,self.queued_bytes)
                        return value['n']
                    if time.monotonic()>=deadline:
                        self._fault('audit_writer_queue_capacity_wait_timeout');raise AuditError(self.fault)
                # Writer is an independent native IO thread; release its state
                # lock during this finite diagnostic-only wait. No queue grows.
                waited=True;time.sleep(.001)
        finally:
            if waited:
                self.waits+=1;self.wait_ns+=time.monotonic_ns()-start
            self.producer.release()

    def _writer(self):
        try:
            pending_records=pending_bytes=0
            while not self.stopping.is_set() or not self.queue.empty():
                try:raw=self.queue.get(timeout=.05)
                except queue.Empty:
                    raw=None
                if raw is not None:
                    start=time.monotonic_ns();self._write_raw(raw);self.write_ns+=time.monotonic_ns()-start
                    pending_records+=1;pending_bytes+=len(raw)
                    with self.lock:self.queued_bytes-=len(raw)
                if pending_records and (raw is None or pending_records>=32 or self.stopping.is_set()):
                    start=time.monotonic_ns();self.file.flush();os.fsync(self.file.fileno());self.write_ns+=time.monotonic_ns()-start
                    with self.lock:self.committed_records+=pending_records;self.committed_bytes+=pending_bytes
                    pending_records=pending_bytes=0
        except BaseException as exc:
            with self.lock:self._fault(type(exc).__name__+': '+str(exc))
        finally:
            try:self.file.close()
            except Exception as exc:
                with self.lock:self._fault(type(exc).__name__+': '+str(exc))

    def _write_raw(self,raw):self.file.write(raw)

    def close(self):
        self.stopping.set();self.thread.join(self.limits['close_s'])
        with self.lock:
            if self.thread.is_alive():self._fault('audit_writer_unsettled_requires_worker_reap')
            return {'reserved_records':self.records,'reserved_bytes':self.reserved_bytes,
                'confirmed_records':self.committed_records,'confirmed_bytes':self.committed_bytes,
                'peak_writer_records':self.peak_records,'peak_writer_bytes':self.peak_bytes,
                'writer_ns':self.write_ns,'enqueue_waits':self.waits,'enqueue_wait_ns':self.wait_ns,
                'fault':self.fault,'unsettled':self.thread.is_alive()}


class ReceiveAudit:
    def __init__(self,output,*,limits=None):
        self.root=Path(output);self.root.mkdir(exist_ok=False)
        self.limits=dict(LIMITS)
        if limits:
            for name,value in limits.items():
                if name not in LIMITS or type(value) not in (int,float) or not 0<value<=LIMITS[name] or (name not in ('close_s','enqueue_wait_s') and type(value) is not int):raise ValueError('Audit limits may only be lowered')
                self.limits[name]=value
        self.journal=Journal(self.root,self.limits);self.originals=[];self.attached=False;self.bound=False;self.closed=False
        self.connection=self.target=None;self.groups={};self.pending={};self.message_objects={};self.recent=OrderedDict()
        self.tap_fifo=deque();self.read_fifo=deque();self.start_order=deque();self.fragments=self.messages=self.archives=0
        self.headers=0;self.active_header=None
        self.issues=[];self.issue_count=0;self.peak_pending=0;self.peak_groups=0;self.first_error=None
        self.layer_counts={};self.count_lock=threading.Lock();self.received_DATA_bytes=self.archived_DATA_bytes=0
        self.record('observer_created',scope='bounded_fragment_header_read_to_confirmed_archive',limits=self.limits)

    def record(self,event,**fields):
        with self.count_lock:
            self.layer_counts[event]=self.layer_counts.get(event,0)+1
            layer_seq=self.layer_counts[event]
        try:return self.journal.emit(event,layer_seq=layer_seq,**fields)
        except AuditError as exc:
            if self.first_error is None:self.first_error={'stage':event,'type':type(exc).__name__,'reason':str(exc)}
            raise

    def issue(self,kind,**fields):
        self.issue_count+=1
        if len(self.issues)<16:self.issues.append({'kind':kind,**fields})
        self.record('anomaly',kind=kind,**fields)

    def safe_record(self,event,**fields):
        try:return self.record(event,**fields)
        except AuditError:return None

    def abort(self,reason):
        if self.first_error is None:self.first_error={'stage':'audit_bound','type':'AuditError','reason':reason}
        self.safe_record('audit_aborted',reason=reason)
        raise AuditError(reason)

    def mark(self,token,stage):
        entry=self.pending.get(token)
        if entry is None:
            self.issue('transition_without_message',message=token,stage=stage);return
        if stage in entry['stages']:self.issue('duplicate_layer_transition',message=token,stage=stage)
        if len(entry['stages'])>=8:raise AuditError('audit_message_transition_bound')
        entry['stages'].append(stage)

    def _wrap(self,owner,name,value):
        self.originals.append((owner,name,owner.__dict__.get(name),name in owner.__dict__))
        setattr(owner,name,value)

    @staticmethod
    def key(fragment):return (fragment.identifier,fragment.channel_code,fragment.conversation_index)

    @staticmethod
    def normalized_channel(fragment):
        return -fragment.channel_code if fragment.conversation_index%2==0 else fragment.channel_code

    def attach(self,dvt):
        if self.attached:raise ValueError('Audit already attached')
        from pymobiledevice3.dtx.fragment import DTXFragment
        if 'bounded_fragment' not in getattr(getattr(DTXFragment.read,'__code__',None),'co_names',()):
            raise ValueError('Installed bounded fragment gate required before audit attachment')
        connection=dvt.dtx;stream=connection._reader
        if getattr(stream,'_perfcollect_fragment_observer',None) is not None:raise ValueError('Reader already audited')
        self.connection=connection;self.attached=True
        self._wrap(stream,'_perfcollect_fragment_observer',self)
        process=connection._process_message;normalize=connection._normalize_reader_exception
        async def observed_process(raw,fragment):
            from pymobiledevice3.dtx.message import DTXMessage
            key=self.key(fragment);group=self.groups.pop(key,None)
            if group is None:
                self.issue('complete_without_observed_fragments',identifier=fragment.identifier,channel=fragment.channel_code,conversation=fragment.conversation_index)
                raise AuditError('unobserved_fragment_prefix')
            self.messages+=1;token='m'+str(self.messages)
            body=group['parts'];offset=0;links=[]
            for index in sorted(body):
                part=body[index]
                if index==0 and group['count']>1:continue
                length=part['length'];actual=digest(memoryview(raw)[offset:offset+length])
                if actual!=part['sha256']:self.issue('reassembly_fragment_hash_mismatch',message=token,fragment=part['f'],index=index)
                links.append({'fragment':part['f'],'offset':offset,'length':length});offset+=length
                self.record('reassembly_link',message=token,fragment=part['f'],index=index,offset=offset-length,length=length,sha256=actual)
            if len(body)!=group['count'] or offset!=len(raw):self.issue('incomplete_reassembly',message=token,fragments=len(body),declared_count=group['count'],bytes=offset,actual=len(raw))
            message=DTXMessage.parse(fragment,raw)
            code=self.normalized_channel(fragment)
            target=code==self.target and fragment.conversation_index==0
            identity=(key,int(message.type),digest(raw))
            if identity in self.recent:self.issue('repeated_complete_identity',message=token,previous=self.recent[identity],identifier=fragment.identifier)
            self.recent[identity]=token
            if len(self.recent)>self.limits['recent_messages']:self.recent.popitem(last=False)
            if target:
                first=group['first']
                if self.start_order and self.start_order[0]!=first:self.issue('target_completion_overtook_earlier_first_fragment',message=token,first_fragment=first,earliest_pending=self.start_order[0])
                if first in self.start_order:self.start_order.remove(first)
            from pymobiledevice3.dtx.message import DTXMessageType
            expected_tap=target and message.type in (DTXMessageType.DATA,DTXMessageType.OK,DTXMessageType.OBJECT,DTXMessageType.ERROR)
            entry={'message':token,'identifier':fragment.identifier,'raw_channel':fragment.channel_code,
                'conversation':fragment.conversation_index,'normalized_channel':code,'type':int(message.type),
                'expects_tap':expected_tap,'stages':[],
                'DTX_payload_sha256':digest(message.payload_data),'DTX_payload_bytes':len(message.payload_data)}
            if target:
                if len(self.pending)>=self.limits['pending_messages']:raise AuditError('pending_message_bound')
                self.pending[token]=entry;self.peak_pending=max(self.peak_pending,len(self.pending))
            self.record('complete_DTX',**{k:v for k,v in entry.items() if k!='stages'},
                raw_length=len(raw),raw_DTX_sha256=digest(raw),payload_length=len(message.payload_data),
                payload_sha256=digest(message.payload_data),aux_length=len(message.aux_data),aux_sha256=digest(message.aux_data),
                fragment_links_count=len(links),first_fragment=group['first'],
                payload_header_hex=bytes(memoryview(raw)[:16]).hex(),
                aux_hex=bytes(message.aux_data).hex() if len(message.aux_data)<=128 else None)
            if expected_tap and message.type==DTXMessageType.DATA and len(message.aux_data)>128:
                self.issue('DATA_aux_not_reconstructible',message=token,aux_bytes=len(message.aux_data))
            context=CURRENT.set((self,token))
            try:return await process(raw,fragment)
            except BaseException as exc:
                self.safe_record('complete_dispatch_error',message=token,type=type(exc).__name__,reason=str(exc)[:256]);raise
            finally:CURRENT.reset(context)
        def observed_error(exc):
            partial=getattr(exc,'partial',None)
            evidence={'type':type(exc).__name__,'reason':str(exc)[:256],
                'partial_read_bytes':len(partial) if isinstance(partial,(bytes,bytearray)) else None,
                'partial_read_sha256':digest(partial) if isinstance(partial,(bytes,bytearray)) else None,
                'expected_read_bytes':getattr(exc,'expected',None)}
            if not hasattr(self,'reader_error'):self.reader_error=evidence
            self.safe_record('reader_error',**evidence,pending_groups=len(self.groups))
            return normalize(exc)
        self._wrap(connection,'_process_message',observed_process)
        self._wrap(connection,'_normalize_reader_exception',observed_error)
        self.record('observer_enabled',existing_fragmenters=len(connection._fragmenters),
            observation_boundary='bounded header/body reads before SDK reassembly',
            prior_transport_bytes='unobservable',identifier_gaps='not_inferred')
        if connection._fragmenters:self.issue('preexisting_fragmenters',count=len(connection._fragmenters))

    def header(self,raw_header,header):
        self.headers+=1;token='h'+str(self.headers)
        if self.active_header is not None:self.issue('next_header_before_fragment_ready',previous=self.active_header['header_read'])
        self.active_header={'header_read':token,'identifier':header.identifier,'channel':header.channel_code,
            'conversation':header.conversation_index,'index':header.index,'count':header.count,
            'declared_size':header.data_size,'header_size':header.header_size,'minimum_header_sha256':digest(raw_header)}
        self.record('fragment_header_read',**self.active_header,observed_before='header_budget_validation_and_body_read')

    def fragment(self,raw_header,extension,header,payload):
        self.fragments+=1;f='f'+str(self.fragments);key=self.key(header)
        if self.active_header is None:self.issue('fragment_header_not_observed',fragment=f)
        header_read=self.active_header['header_read'] if self.active_header else None
        if self.active_header and self.active_header['minimum_header_sha256']!=digest(raw_header):self.issue('fragment_header_changed',fragment=f)
        self.active_header=None
        h=hashlib.sha256();h.update(raw_header);h.update(extension);h.update(payload)
        self.record('fragment_ready',fragment=f,header_read=header_read,identifier=header.identifier,channel=header.channel_code,
            conversation=header.conversation_index,index=header.index,count=header.count,declared_size=header.data_size,
            header_bytes=len(raw_header)+len(extension),actual_body_bytes=len(payload),flags=int(header.flags),
            wire_fragment_sha256=h.hexdigest(),fragment_body_sha256=digest(payload),wire_header_hex=(raw_header+extension).hex(),
            observed_before='SDK_reassembly')
        if header.index==0:
            if key in self.groups:self.issue('duplicate_first_fragment',fragment=f,identifier=header.identifier)
            if len(self.groups)>=self.limits['fragment_groups']:raise AuditError('audit_fragment_group_bound')
            # SDK indexes by identifier only; explicitly expose cross-channel collisions.
            collisions=[g['first'] for k,g in self.groups.items() if k[0]==header.identifier and k!=key]
            if collisions:self.issue('SDK_identifier_reassembly_collision',fragment=f,others=collisions)
            self.groups[key]={'count':header.count,'declared':header.data_size,'first':f,'parts':{}}
            if self.normalized_channel(header)==self.target and header.conversation_index==0:self.start_order.append(f)
        group=self.groups.get(key)
        if group is None:
            self.issue('fragment_without_matching_first',fragment=f,identifier=header.identifier,channel=header.channel_code,conversation=header.conversation_index)
            return
        if group['count']!=header.count:self.issue('fragment_count_changed',fragment=f,first=group['first'])
        if header.index in group['parts']:self.issue('duplicate_fragment_index',fragment=f,index=header.index,first=group['first'])
        if len(group['parts'])>=self.limits['fragments_per_message']:raise AuditError('audit_fragment_index_bound')
        group['parts'][header.index]={'f':f,'length':len(payload),'sha256':digest(payload)}
        self.peak_groups=max(self.peak_groups,len(self.groups))

    def _token(self):
        context=CURRENT.get()
        return context[1] if context and context[0] is self else None

    def bind(self,session):
        if not self.attached or self.bound:raise ValueError('Attach once before bind')
        channel=session.service._channel;messages=session.service.messages;self.target=channel.code;self.bound=True
        enqueue=channel._enqueue_message;handler=channel._handle_message
        def observed_enqueue(message):
            token=self._token()
            if token is None:self.issue('enqueue_without_complete_message',identifier=message.identifier)
            if len(self.message_objects)>=self.limits['pending_messages']:raise AuditError('audit_handler_bound')
            self.record('channel_enqueue_enter',message=token,identifier=message.identifier,qsize=channel._queue.qsize())
            result=enqueue(message);self.message_objects[id(message)]=token
            if token in self.pending:self.mark(token,'enqueued')
            self.record('channel_enqueued',message=token,qsize=channel._queue.qsize());return result
        async def observed_handler(message):
            token=self.message_objects.pop(id(message),None)
            if token is None:self.issue('handler_without_enqueue',identifier=message.identifier)
            self.record('handler_enter',message=token,identifier=message.identifier)
            if token in self.pending:self.mark(token,'handler_enter')
            context=CURRENT.set((self,token))
            try:return await handler(message)
            except BaseException as exc:
                self.safe_record('handler_error',message=token,type=type(exc).__name__,reason=str(exc)[:256]);raise
            finally:
                CURRENT.reset(context);self.safe_record('handler_exit',message=token)
                if token in self.pending and not self.pending[token]['expects_tap']:self.pending.pop(token)
        self._wrap(channel,'_enqueue_message',observed_enqueue);self._wrap(channel,'_handle_message',observed_handler)
        for name in ('on_data','on_notification'):
            callback=getattr(channel,name)
            def wrap(callback,name):
                async def observed(*args):
                    token=self._token();self.record('tap_handler_enter',message=token,callback=name)
                    try:return await callback(*args)
                    except BaseException as exc:
                        self.safe_record('tap_handler_error',message=token,type=type(exc).__name__,reason=str(exc)[:256]);raise
                    finally:self.safe_record('tap_handler_exit',message=token,callback=name)
                return observed
            self._wrap(channel,name,wrap(callback,name))
        put_nowait=messages.put_nowait;get=messages.get;shutdown=messages.shutdown
        def observed_put(item):
            if item is getattr(messages,'_SHUTDOWN_SENTINEL',None):return put_nowait(item)
            token=self._token();kind,payload=item;fp=fingerprint(kind,payload)
            if token not in self.pending:self.issue('tap_put_without_message',message=token)
            if kind=='data' and token in self.pending:
                entry=self.pending[token]
                if fp['sha256']!=entry['DTX_payload_sha256'] or fp['length']!=entry['DTX_payload_bytes']:
                    self.issue('DTX_to_tap_DATA_changed',message=token)
            if len(self.tap_fifo)>=messages.maxsize:raise AuditError('audit_tap_fifo_bound')
            self.record('tap_put_enter',message=token,kind=kind,**fp,qsize=messages.qsize())
            result=put_nowait(item);self.tap_fifo.append((token,kind,fp))
            self.mark(token,'tap_put')
            if token in self.pending:self.pending[token]['fingerprint']=fp
            self.record('tap_put_committed',message=token,kind=kind,qsize=messages.qsize());return result
        async def observed_get():
            item=await get()
            if item is getattr(messages,'_SHUTDOWN_SENTINEL',None):return item
            kind,payload=item;fp=fingerprint(kind,payload)
            if not self.tap_fifo:self.issue('tap_get_without_put');raise AuditError('unmatched_tap_get')
            token,expected_kind,expected_fp=self.tap_fifo.popleft()
            if kind!=expected_kind or fp!=expected_fp:self.issue('tap_queue_content_or_order_changed',message=token)
            if len(self.read_fifo)>=self.limits['pending_messages']:raise AuditError('audit_read_fifo_bound')
            self.read_fifo.append((token,kind,fp));self.record('tap_get',message=token,kind=kind,**fp,qsize=messages.qsize())
            self.mark(token,'tap_get')
            return item
        def observed_shutdown(*args,**kwargs):
            self.safe_record('tap_shutdown',qsize=messages.qsize(),unconsumed=len(self.tap_fifo));return shutdown(*args,**kwargs)
        self._wrap(messages,'put_nowait',observed_put);self._wrap(messages,'get',observed_get);self._wrap(messages,'shutdown',observed_shutdown)
        original_stop=session.trace_stop
        def stop(phase,**fields):self.safe_record('source_lifecycle',phase=phase);return original_stop(phase,**fields)
        self._wrap(session,'trace_stop',stop)
        self.record('target_bound',channel=self.target,channel_queue=channel._queue.maxsize,tap_queue=messages.maxsize,
            existing_tap_messages=messages.qsize())
        if messages.qsize():self.issue('preexisting_tap_messages')

    def received(self,kind,payload,seq):
        if not self.read_fifo:self.issue('source_receive_without_tap_get',seq=seq);raise AuditError('unmatched_source_receive')
        token,expected_kind,fp=self.read_fifo.popleft()
        if kind!=expected_kind or fingerprint(kind,payload)!=fp:self.issue('source_receive_content_or_order_changed',message=token,seq=seq)
        self.record('source_received',message=token,source_seq=seq,kind=kind,**fp)
        self.mark(token,'source_received')
        if kind=='data':self.received_DATA_bytes+=len(payload)
        return token

    def archived(self,token,seq,kind,index_ref,raw_ref=None):
        entry=self.pending.get(token)
        if entry is None:self.issue('archive_without_message',message=token,seq=seq);return
        if kind=='data':
            fp=entry.get('fingerprint',{})
            if not raw_ref or fp.get('sha256')!=raw_ref.get('sha256') or fp.get('length')!=raw_ref.get('length'):
                self.issue('archive_DATA_hash_or_length_changed',message=token,seq=seq)
            self.archived_DATA_bytes+=raw_ref['length'] if raw_ref else 0
        expected=['enqueued','handler_enter','tap_put','tap_get','source_received']
        if entry['stages']!=expected:self.issue('archive_transition_order_incomplete',message=token,stages=entry['stages'])
        self.record('archive_committed',message=token,source_seq=seq,kind=kind,index_ref=index_ref,raw_ref=raw_ref)
        self.archives+=1;self.pending.pop(token,None)

    def close(self,*,owner_closed=False):
        if self.closed:return self.summary
        incomplete={'fragment_groups':len(self.groups),'pending_messages':len(self.pending),
            'handler_messages':len(self.message_objects),'tap_fifo':len(self.tap_fifo),'read_fifo':len(self.read_fifo),
            'partial_fragment_read':int(self.active_header is not None),
            'unread_transport_bytes':len(getattr(getattr(self.connection,'_reader',None),'_buffer',()))}
        try:self.record('observer_disabling',incomplete=incomplete,owner_closed=owner_closed,connection_closed=getattr(self.connection,'_closed',None))
        except AuditError:pass
        for owner,name,previous,existed in reversed(self.originals):
            if existed:setattr(owner,name,previous)
            else:owner.__dict__.pop(name,None)
        self.originals.clear();self.closed=True
        self.safe_record('observer_disabled',wrappers_restored=True)
        journal=self.journal.close()
        status='consistent_observed'
        if self.issue_count or any(incomplete.values()) or hasattr(self,'reader_error') or not self.bound:status='inconclusive'
        if journal['fault'] or self.first_error or getattr(self,'reader_error',{}).get('type')=='AuditError':status='failed'
        self.summary={'status':status,'scope':'observed_header_fragment_to_confirmed_archive_only',
            'pre_observation_loss':'unobservable','device_sender_continuity':'unproven','identifier_gaps':'not_inferred',
            'owner_closed':owner_closed,'connection_closed':getattr(self.connection,'_closed',None),
            'target_channel':self.target,'fragments':self.fragments,'complete_messages':self.messages,'archived_messages':self.archives,
            'received_DATA_bytes':self.received_DATA_bytes,'archived_DATA_bytes':self.archived_DATA_bytes,
            'issue_count':self.issue_count,'issues':self.issues,'first_error':self.first_error,'incomplete':incomplete,
            'pending_examples':[{k:v for k,v in row.items() if k not in ('fingerprint',)} for row in list(self.pending.values())[:16]],
            'pending_fragment_examples':[{'key':list(k),'first':g['first'],'indices':list(g['parts'])} for k,g in list(self.groups.items())[:5]],
            'reader_error':getattr(self,'reader_error',None),
            'unfinished_header':self.active_header,
            'peak_pending_messages':self.peak_pending,'peak_fragment_groups':self.peak_groups,'layer_counts':self.layer_counts,
            'journal':journal,'wrappers_restored':True,'limits':self.limits}
        raw=json.dumps(self.summary,ensure_ascii=False,indent=2).encode('utf-8')
        if len(raw)>self.limits['summary_bytes']:raise AuditError('summary_byte_bound')
        with (self.root/'receive-summary.json').open('xb') as stream:stream.write(raw);stream.flush();os.fsync(stream.fileno())
        return self.summary
