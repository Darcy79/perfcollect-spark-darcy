"""Bounded CoreProfile message classification and logical-to-physical evidence mapping.

SDK payload boundaries come from chunks.jsonl. Controls must be complete independent
messages; no magic scanning, recovery by deletion, or App frame semantics here.
"""
from bisect import bisect_right
from dataclasses import dataclass
import hashlib
import plistlib
import struct

from .frame_trace_decode import KdebugV2Decoder, RAW_VERSION2, RAW_VERSION3, TraceDecodeError

STACKSHOT = struct.pack('<I', 0x59A25807)
KCDATA_END = 0xF19158ED


@dataclass(frozen=True)
class MessageLimits:
    messages: int = 4096
    total_bytes: int = 64*1024**2
    message_bytes: int = 8*1024**2
    control_bytes: int = 64*1024
    control_nodes: int = 4096
    stackshot_records: int = 65536
    diagnostic_samples: int = 32

    def __post_init__(self):
        for field in self.__dataclass_fields__:
            if type(getattr(self,field)) is not int or getattr(self,field) <= 0:
                raise ValueError('Message limits must be positive integers')


def fail(code, reason, **evidence):
    raise TraceDecodeError(code,reason,evidence)


def bounded_plist(data, limits):
    """Preflight object lengths/references before stdlib plistlib allocates containers."""
    if len(data)>limits.control_bytes:
        fail('budget_exceeded','Control plist byte limit exceeded',bytes=len(data))
    if len(data)<40 or not data.startswith(b'bplist00'):
        fail('truncated','Control message is not a complete supported binary plist')
    trailer=data[-32:]
    offset_size,ref_size=trailer[6],trailer[7]
    count,top,offset_table=struct.unpack('>QQQ',trailer[8:])
    if not 1<=offset_size<=8 or not 1<=ref_size<=8 or count<1:
        fail('integrity_error','Invalid plist trailer widths/object count')
    if count>limits.control_nodes:
        fail('budget_exceeded','Control plist object count exceeded')
    if top>=count or not 8<=offset_table<=len(data)-32 \
            or offset_table+count*offset_size!=len(data)-32:
        fail('integrity_error','Control plist offset table/trailer inconsistent')
    refs=0
    for index in range(count):
        p=offset_table+index*offset_size
        pos=int.from_bytes(data[p:p+offset_size],'big')
        if not 8<=pos<offset_table: fail('integrity_error','Plist object offset outside object table')
        token=data[pos];pos+=1;kind=token>>4;length=token&15
        if kind in (4,5,6,10,13) and length==15:
            if pos>=offset_table or data[pos]>>4!=1 or data[pos]&15>3:
                fail('unsupported','Unsupported plist length integer')
            size=1<<(data[pos]&15);pos+=1
            if pos+size>offset_table: fail('truncated','Plist length integer truncated')
            length=int.from_bytes(data[pos:pos+size],'big');pos+=size
        if kind in (10,13):
            refs+=length*(2 if kind==13 else 1)
            if length>limits.control_nodes or refs>limits.control_nodes*4:
                fail('budget_exceeded','Control plist container/reference budget exceeded')
            size=length*ref_size*(2 if kind==13 else 1)
            if pos+size>offset_table: fail('truncated','Plist references truncated')
            for q in range(pos,pos+size,ref_size):
                if int.from_bytes(data[q:q+ref_size],'big')>=count:
                    fail('integrity_error','Plist reference outside object table')
        elif kind in (4,5,6):
            size=length*(2 if kind==6 else 1)
        elif kind in (1,2,3):
            if length>3: fail('unsupported','Overwide plist scalar')
            size=1<<length
        elif kind==8:
            size=length+1
            if size>8: fail('unsupported','Overwide plist UID')
        elif kind==0 and length in (0,8,9,15): size=0
        else: fail('unsupported','Unknown binary plist object type',marker=token)
        if pos+size>offset_table: fail('truncated','Plist object extends beyond object table')
    try:
        value=plistlib.loads(data)
    except (ValueError,TypeError,OverflowError,RecursionError,IndexError) as exc:
        fail('integrity_error','Cannot decode control plist',error_type=type(exc).__name__)
    seen=set();stack=[(value,0)];nodes=0
    while stack:
        item,depth=stack.pop();nodes+=1
        if nodes>limits.control_nodes*4 or depth>24: fail('budget_exceeded','Control object graph budget exceeded')
        if isinstance(item,(list,dict)):
            if id(item) in seen: continue
            seen.add(id(item))
            stack.extend((v,depth+1) for v in (item.values() if isinstance(item,dict) else item))
    if not isinstance(value,dict) or '$archiver' not in value: return value
    if value.get('$archiver')!='NSKeyedArchiver' or value.get('$version')!=100000:
        fail('unsupported','Unknown keyed archive version/class')
    objects=value.get('$objects');top=value.get('$top')
    if not isinstance(objects,list) or not isinstance(top,dict): fail('integrity_error','Invalid keyed archive root')
    visiting=set();memo={}
    def resolve(item,depth=0):
        if depth>24: fail('budget_exceeded','Keyed archive nesting exceeded')
        if isinstance(item,plistlib.UID):
            index=item.data
            if index>=len(objects): fail('integrity_error','Keyed archive UID outside table')
            if index in visiting: fail('unsupported','Cyclic keyed archive control')
            if index in memo: return memo[index]
            visiting.add(index);result=resolve(objects[index],depth+1);visiting.remove(index)
            memo[index]=result;return result
        if isinstance(item,list): return [resolve(x,depth+1) for x in item]
        if isinstance(item,dict):
            cls=item.get('$class')
            if not isinstance(cls,plistlib.UID) or cls.data>=len(objects):
                fail('unsupported','Unrecognized keyed archive control object')
            meta=objects[cls.data]
            name=meta.get('$classname') if isinstance(meta,dict) else None
            if name in ('NSDictionary','NSMutableDictionary'):
                keys=resolve(item.get('NS.keys'),depth+1);values=resolve(item.get('NS.objects'),depth+1)
                if not isinstance(keys,list) or not isinstance(values,list) or len(keys)!=len(values) \
                        or not all(type(k) is str for k in keys) or len(set(keys))!=len(keys):
                    fail('integrity_error','Invalid keyed dictionary')
                return dict(zip(keys,values))
            if name in ('NSArray','NSMutableArray'): return resolve(item.get('NS.objects'),depth+1)
            if name=='NSString': return resolve(item.get('NS.string'),depth+1)
            fail('unsupported','Unsupported keyed control class',class_name=name)
        return item
    return resolve(top.get('root'))


def control_kind(data, limits):
    value=bounded_plist(data,limits)
    if not isinstance(value,dict): fail('unsupported','Control root is not a recognized status/notice dictionary')
    status=value.get('status');notice=value.get('notice')
    if type(status) is int:
        details={'native_status':status,'notice':notice[:1024] if type(notice) is str else None}
        if status!=0:
            fail('source_notice_error','Native CoreProfile control reports nonzero status',**details)
        return {'kind':'control_status_zero','details':details,'meaning':'Observed control status only; not App frame evidence'}
    if status is None and type(notice) is str:
        return {'kind':'control_notice','details':{'notice':notice[:1024],'native_status':None},
                'meaning':'Notice without an error status; semantics unverified'}
    keys=set(value)
    k=value.get('k')
    uint=lambda x:type(x) is int and 0<=x<2**64
    if keys=={'k','cc','tv','tc'} and k==0 and all(uint(value[x]) for x in keys):
        return {'kind':'native_k0_config_observation','details':value,
                'meaning':'Real M2 exact native shape; cc/tv/tc semantics unverified, not remote success proof'}
    if keys=={'k'} and type(k) is int and k in (6,1024):
        return {'kind':f'native_k{k}_notice','details':value,'meaning':'Observed exact native notice, not frame/end/loss inference'}
    if keys=={'k','heart'} and type(k) is int and k==8 and uint(value['heart']):
        return {'kind':'native_k8_heartbeat','details':value,'meaning':'Native heartbeat value/unit unverified; not a frame clock'}
    if keys=={'k','sm'} and type(k) is int and k==7:
        sm=value['sm']
        if type(sm) is not dict or set(sm)!={'actionIDs','triggerIDs','triggerUUIDs','ktrace'}:
            fail('unsupported','Unknown k7 sample metadata shape')
        if not all(type(sm[x]) is list and len(sm[x])<=16 for x in ('actionIDs','triggerIDs','triggerUUIDs')) \
                or not all(uint(x) for name in ('actionIDs','triggerIDs') for x in sm[name]) \
                or not all(type(x) is str and len(x)<=64 for x in sm['triggerUUIDs']) or type(sm['ktrace']) is not bytes:
            fail('unsupported','Invalid k7 sample metadata field types')
        embedded=sm['ktrace'];digest=hashlib.sha256(embedded).hexdigest()
        ranges=plist_data_ranges(data,len(embedded),digest)
        if len(ranges)!=1:fail('unsupported','Nested trace storage range is ambiguous')
        return {'kind':'native_k7_sample_metadata','details':{x:sm[x] for x in ('actionIDs','triggerIDs','triggerUUIDs')},
                'embedded_stream':{'format':'v3' if embedded.startswith(RAW_VERSION3) else 'unknown',
                    'status':'unsupported','bytes':len(embedded),'sha256':digest,**ranges[0],
                    'meaning':'Parallel nested bytes retained, not concatenated or guessed into primary v2'}}
    fail('unsupported','Unknown control payload; retained without skipping',keys=list(value)[:16])


def plist_data_ranges(data,length,digest):
    """Locate an already-preflighted binary-plist data object by its table, never magic search."""
    trailer=data[-32:];width=trailer[6]
    count,_,table=struct.unpack('>QQQ',trailer[8:]);result=[]
    for index in range(count):
        p=table+index*width;pos=int.from_bytes(data[p:p+width],'big');token=data[pos];pos+=1
        if token>>4!=4:continue
        n=token&15
        if n==15:
            size=1<<(data[pos]&15);pos+=1;n=int.from_bytes(data[pos:pos+size],'big');pos+=size
        if n==length and hashlib.sha256(memoryview(data)[pos:pos+n]).hexdigest()==digest:
            result.append({'control_payload_offset':pos,'object_index':index})
    return result


def stackshot_kind(data, limits):
    offset=0;records=0;ended=False
    while offset<len(data):
        if records>=limits.stackshot_records: fail('budget_exceeded','Stackshot envelope record limit exceeded')
        if len(data)-offset<16: fail('truncated','Partial stackshot item header')
        kind,size,flags=struct.unpack_from('<IIQ',data,offset)
        if records==0 and kind!=0x59A25807: fail('unsupported','Unknown stackshot begin type')
        if size>len(data)-offset-16: fail('truncated','Partial stackshot payload')
        offset+=16+size;records+=1
        if kind==KCDATA_END:
            if size!=0 or offset!=len(data): fail('unsupported','Stackshot end/trailing layout unsupported')
            ended=True;break
    if not ended: fail('truncated','Stackshot has no complete end marker')
    return {'kind':'stackshot_envelope','records':records,'meaning':'Envelope validated; stackshot payload/threads not decoded or discarded from source'}


class CoreProfileV2Stream:
    def __init__(self, *, decoder=None, trace_codes=None, time_config=None, decode_limits=None,
                 limits=None, on_message=None, on_mapping=None):
        self.decoder=decoder or KdebugV2Decoder(trace_codes=trace_codes,time_config=time_config,limits=decode_limits)
        self.limits=limits or MessageLimits()
        self.on_message=on_message or (lambda row:None)
        self.on_mapping=on_mapping or (lambda row:None)
        self._segments=[];self._starts=[];self._logical_bytes=0
        self._next_seq=0;self._physical=0;self._active=False;self._failed=False;self._finished=False
        self._counts={};self._samples=[]
        self._embedded=[]

    def _message(self,row):
        kind=row['kind'];self._counts[kind]=self._counts.get(kind,0)+1
        self.on_message(row)
        if len(self._samples)<self.limits.diagnostic_samples: self._samples.append(row)

    def raw_fragments(self, offset, length):
        end=offset+length;index=max(0,bisect_right(self._starts,offset)-1);parts=[]
        while offset<end and index<len(self._segments):
            seg=self._segments[index]
            if not seg['logical_offset']<=offset<seg['logical_offset']+seg['length']:
                fail('integrity_error','Logical mapping has a gap',logical_offset=offset)
            take=min(end-offset,seg['logical_offset']+seg['length']-offset)
            delta=offset-seg['logical_offset']
            parts.append({'file':'trace.bin','offset':seg['physical_offset']+delta,'length':take,
                          'chunk_seq':seg['chunk_seq'],'chunk_offset':delta,'chunk_sha256':seg['chunk_sha256'],
                          'host_received_monotonic_ns':seg['host_received_monotonic_ns']})
            offset+=take;index+=1
        if offset!=end: fail('integrity_error','Logical record exceeds mapped bytes')
        return parts

    def iter_message(self,data,ref):
        if self._active or self._failed or self._finished: fail('integrity_error','Message stream is closed or previous iterator incomplete')
        if type(data) is not bytes or len(data)>self.limits.message_bytes:
            fail('budget_exceeded','SDK message type/size outside bounds')
        if self._next_seq>=self.limits.messages or self._physical+len(data)>self.limits.total_bytes:
            fail('budget_exceeded','SDK message count/total byte limit exceeded')
        if type(ref) is not dict or type(ref.get('seq')) is not int or ref['seq']!=self._next_seq \
                or type(ref.get('offset')) is not int or ref['offset']!=self._physical \
                or type(ref.get('length')) is not int or ref['length']!=len(data) \
                or ref.get('sha256')!=hashlib.sha256(data).hexdigest() \
                or type(ref.get('host_received_monotonic_ns')) is not int or ref['host_received_monotonic_ns']<0:
            fail('integrity_error','SDK chunk reference gap/reorder/length/hash mismatch',expected_seq=self._next_seq)
        raw_ref={'file':'trace.bin',**ref}
        self._next_seq+=1;self._physical+=len(data);self._active=True
        def events():
            exhausted=False
            try:
                if not data:
                    self._message({'kind':'empty_payload','raw':raw_ref,'meaning':'Not a frame or EOF'})
                elif data.startswith(b'bplist') or data.startswith(STACKSHOT):
                    if self.decoder.partial_record_bytes:
                        fail('unsupported','Control message at a partial record boundary is ambiguous')
                    details=control_kind(data,self.limits) if data.startswith(b'bplist') else stackshot_kind(data,self.limits)
                    if 'embedded_stream' in details:
                        embedded={**details['embedded_stream'],'raw':{'file':'trace.bin',
                            'offset':ref['offset']+details['embedded_stream']['control_payload_offset'],
                            'length':details['embedded_stream']['bytes'],'chunk_seq':ref['seq'],'chunk_sha256':ref['sha256']}}
                        details['embedded_stream']=embedded
                        if len(self._embedded)>=self.limits.diagnostic_samples:
                            fail('budget_exceeded','Unsupported embedded stream evidence limit exceeded')
                        self._embedded.append(embedded)
                    self._message({**details,'raw':raw_ref})
                else:
                    if data.startswith(RAW_VERSION3): fail('unsupported','kdebug v3 message format is not implemented',supported_versions=[2])
                    if self._logical_bytes and data.startswith(RAW_VERSION2) and self.decoder._events_offset is not None:
                        fail('unsupported','Repeated v2 header requires a new explicitly framed stream')
                    segment={'logical_offset':self._logical_bytes,'physical_offset':ref['offset'],'length':len(data),
                             'chunk_seq':ref['seq'],'chunk_sha256':ref['sha256'],
                             'host_received_monotonic_ns':ref['host_received_monotonic_ns']}
                    self._starts.append(self._logical_bytes);self._segments.append(segment)
                    self._logical_bytes+=len(data);self.on_mapping(dict(segment))
                    self._message({'kind':'kdebug_v2_bytes_unverified','raw':raw_ref,'logical':segment})
                    iterator=self.decoder.iter_feed(data)
                    try:
                        for event in iterator:
                            parts=self.raw_fragments(event['raw']['offset'],event['raw']['length'])
                            event['raw'].update(logical_offset=event['raw']['offset'],fragments=parts,
                                                offset_space='logical_kdebug_v2_not_trace_bin')
                            event['host_received_monotonic_ns']=parts[-1]['host_received_monotonic_ns']
                            event['host_time_reason']=None
                            event['host_time_basis']='physical_chunk_completing_logical_record; not device time'
                            yield event
                    finally:
                        iterator.close()
                exhausted=True
            except TraceDecodeError as exc:
                exc.evidence={**exc.evidence,'raw_message_ref':raw_ref}
                try:
                    self._message({'kind':'message_error','raw':raw_ref,'error':exc.as_dict()})
                except Exception as diagnostic_error:
                    exc.evidence['diagnostic_write_error']=type(diagnostic_error).__name__
                raise
            finally:
                self._active=False
                if not exhausted: self._failed=True
        return events()

    def summary(self):
        return {'schema':'frame-trace-message-reassembly-v1','physical_bytes':self._physical,
                'logical_kdebug_bytes':self._logical_bytes,'messages':self._next_seq,'segments':len(self._segments),
                'classifications':dict(self._counts),'diagnostic_samples':list(self._samples),
                'offset_semantics':'Logical offsets require logical-map.jsonl or per-event physical fragments',
                'unknown_messages_skipped':False,'native_message_boundaries':'chunks.jsonl; controls must be complete independent SDK payloads',
                'event_loss':'unknown','app_frame_semantics':'not_proven',
                'unsupported_embedded_streams':list(self._embedded),'format_coverage_complete':not bool(self._embedded)}

    def finish(self):
        if self._active or self._failed or self._finished: fail('integrity_error','Message stream not finishable')
        self._finished=True
        if not self._logical_bytes: fail('unsupported','No kdebug v2 byte stream observed')
        return self.decoder.finish()
