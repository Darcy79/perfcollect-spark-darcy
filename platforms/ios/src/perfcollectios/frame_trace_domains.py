"""Bounded source-domain and relationship evidence; never an App FPS implementation.

No device SDK, network, plist parsing or V3 dependency. CPU-count observations
alone do not certify a CPU-id namespace. Lifecycle interpretations below are
research leads from pinned local pykdebugparser 1.10.0, not a device ABI claim.
"""
from collections import Counter
from dataclasses import dataclass
import copy
import re

SCHEMA='perfcollectios-frame-domains-v1'
FORMAT='kdebug_v2_kd_buf'
HEX64=re.compile(r'^[0-9a-f]{64}$')
RULE_SOURCES={'pykdebugparser.py':'d8fb7c61748da21771a82a085b864019f668c5ff1fe1590f07d8083a5666eb0d',
    'trace_handlers/trace.py':'38234782b03ee4b479b14d11e3eafad81d0cc353cb20bdd8e2251b1f6e3fb81f',
    'kevent.py':'0ee768bc8b844b8406c68b187841499b7016fc55866c92411f591c2e72fb5053'}


class DomainError(ValueError):
    def __init__(self,code,reason):super().__init__(reason);self.code=code


def uint(value,bits=64):return type(value) is int and 0<=value<2**bits


def physical_ref(value):
    if not isinstance(value,dict) or value.get('file')!='trace.bin' or not uint(value.get('offset')) \
            or not uint(value.get('length')) or not value['length'] or value['offset']+value['length']>=2**64 \
            or not isinstance(value.get('sha256'),str) or not HEX64.fullmatch(value['sha256']):
        raise DomainError('integrity_error','Invalid physical evidence reference')
    return {k:value[k] for k in ('file','offset','length','sha256')}


class DomainPolicy:
    """Explicit caller-reviewed policy, scoped to a format and capture context.

    This validates evidence structure, not the truth of a human review. The
    default has no certified domains. A count/list observation stays unverified.
    Synthetic declarations are accepted only for explicit synthetic execution.
    """
    def __init__(self,description=None,*,execution='device_capture',capture_scope=None,reviewed_native_authorized=False):
        self.execution=execution;self.ids=frozenset();self.observed=frozenset();self.rule='no_domain_definition'
        self.native_authorized=reviewed_native_authorized is True
        self.description=None
        if description is None:return
        if not isinstance(description,dict) or description.get('schema')!='frame-cpu-domains-v1':
            raise DomainError('integrity_error','CPU description schema missing')
        ids=description.get('cpu_ids')
        if not isinstance(ids,list) or not 1<=len(ids)<=256 or any(not uint(n,32) for n in ids) or len(set(ids))!=len(ids):
            raise DomainError('integrity_error','CPU ids must be distinct bounded uint32 values')
        count=description.get('physical_cpus')
        if count is not None and (not uint(count,16) or count!=len(ids)):
            raise DomainError('integrity_error','CPU count conflicts with explicitly described ids')
        self.observed=frozenset(ids);self.rule=description.get('rule')
        if self.rule=='synthetic_fixture_cpu_ids_v1':
            if execution!='synthetic' or description.get('format')!=FORMAT:
                raise DomainError('integrity_error','Synthetic CPU definitions cannot certify device data')
            self.ids=self.observed
        elif self.rule in ('observed_cpu_indices_v1','reviewed_native_cpu_ids_v1'):
            refs=description.get('evidence')
            if not isinstance(refs,list) or not 1<=len(refs)<=8:
                raise DomainError('integrity_error','CPU metadata needs bounded original evidence')
            for ref in refs:physical_ref(ref)
            if self.rule=='reviewed_native_cpu_ids_v1':
                if not self.native_authorized:
                    raise DomainError('unsupported','A data-file reviewed label cannot authorize native domain joins')
                definition=description.get('definition',{})
                scope=description.get('capture_scope')
                if description.get('format')!=FORMAT or not isinstance(scope,dict) or not scope \
                        or capture_scope!=scope or definition.get('status')!='reviewed' \
                        or not isinstance(definition.get('source'),str) or not 1<=len(definition['source'])<=512 \
                        or not isinstance(definition.get('sha256'),str) or not HEX64.fullmatch(definition['sha256']):
                    raise DomainError('integrity_error','Native CPU review needs applicable capture scope and source digest')
                self.ids=self.observed
        else:raise DomainError('unsupported','Unknown CPU interpretation rule')
        # Reject arbitrary huge descriptions before copying them into a report.
        import json
        if len(json.dumps(description,allow_nan=False).encode())>16384:
            raise DomainError('budget_exceeded','CPU description output budget exceeded')
        self.description=copy.deepcopy(description)

    @classmethod
    def synthetic(cls,ids=(0,)):
        return cls({'schema':'frame-cpu-domains-v1','format':FORMAT,'cpu_ids':list(ids),
                    'rule':'synthetic_fixture_cpu_ids_v1'},execution='synthetic')

    def classify(self,event):
        cpu=event.get('raw_cpuid',event.get('cpuid'));tid=event.get('raw_tid',event.get('tid'))
        raw=event.get('raw') or {};valid=uint(cpu,32) and uint(tid) and raw.get('format')==FORMAT
        consistent=('raw_cpuid' not in event or event.get('cpuid')==cpu) and ('raw_tid' not in event or event.get('tid')==tid) \
            and ('raw_args' not in event or event['raw_args']==event.get('args'))
        allowed=valid and consistent and cpu in self.ids
        return {'schema':'frame-event-domain-v1','raw_cpuid':cpu,'raw_tid':tid,
                'status':'reviewed_kernel_cpu_domain' if allowed else 'unverified_native_domain',
                'namespace':'kernel_threads' if allowed else f'unverified_cpuid:{cpu}',
                'threadmap_join_allowed':allowed,'rule':self.rule,
                'reason':('explicit_synthetic_fixture_definition' if self.execution=='synthetic' else 'explicit_scoped_native_cpu_definition')
                         if allowed else ('invalid_or_conflicting_raw_fields_or_format' if not valid or not consistent else
                                         'observed_cpu_index_without_reviewed_definition' if cpu in self.observed else 'domain_identity_not_reviewed'),
                'execution':self.execution,'app_frame_semantics':'not_proven'}

    def summary(self):
        return {'schema':'frame-domain-policy-v1','execution':self.execution,'description':self.description,
                'native_authorization_from_explicit_caller':self.native_authorized,
                'reviewed_cpu_ids':sorted(self.ids),'observed_cpu_ids':sorted(self.observed),
                'default_for_unlisted_domains':'unverified_native_domain','cpu_number_does_not_name_a_coprocessor':True}


@dataclass(frozen=True)
class DomainLimits:
    events:int=1_100_000
    keys:int=4096
    lifecycle_states:int=4096
    pending_pairs:int=1024
    argument_groups:int=1024
    samples:int=16
    candidate_values:int=2048
    ledger_records:int=16384
    def __post_init__(self):
        caps={'events':1_100_000,'keys':16384,'lifecycle_states':16384,'pending_pairs':4096,'argument_groups':4096,
              'samples':64,'candidate_values':4096,'ledger_records':65536}
        for key,cap in caps.items():
            n=getattr(self,key)
            if type(n) is not int or not 1<=n<=cap:raise ValueError(key+' outside hard budget')


LIFECYCLE={0x07000004:('newthread','args[0]','args[1]'),
           0x07000008:('exec','raw_tid','args[0]'),
           0x0700000c:('thread_terminate','args[0]',None),
           0x07000010:('thread_terminate_pid','raw_tid','args[0]')}


class DomainAudit:
    """One-event-at-a-time structural audit; no lifecycle result promotes attribution.

    All accepted samples retain raw.fragments. Exact parameter equality and
    start/end pairs remain structural edges, never verified render-object joins.
    """
    def __init__(self,policy=None,*,target_pid=None,candidate_id=0x31800318,anchor_values=(3398,),
                 event_loss=None,input_complete=False,limits=None,on_ledger=None,require_fragments=True):
        self.policy=policy or DomainPolicy();self.target_pid=target_pid;self.candidate_id=candidate_id
        self.limits=limits or DomainLimits();self.on_ledger=on_ledger or (lambda row:None)
        self.require_fragments=require_fragments
        if not uint(candidate_id,32) or not isinstance(anchor_values,(list,tuple)) or len(anchor_values)>16 \
                or any(not uint(n) for n in anchor_values):raise ValueError('Invalid bounded candidate/anchor values')
        self.anchors=tuple(anchor_values);self.count=0;self.ledger_count=0
        self.counts=Counter();self.families=Counter();self.qualifiers=Counter();self.issues=Counter()
        self.candidate_count=0;self.candidate_cpus=Counter();self.slot_counts=[Counter() for _ in range(4)]
        self.previous_candidate=None;self.candidate_steps=Counter();self.samples=[]
        self.states={};self.pending={};self.last_ticks={};self.last_seq=None
        self.anchor_counts=Counter();self.anchor_samples={};self.lifecycle_counts=Counter()
        self.argument_groups={};self.shared_tuple_samples=0
        self.process_generations={};self.lifecycle_matches=0
        self.loss_unknown=not isinstance(event_loss,dict) or event_loss.get('status')!='known'
        self.quality_poisoned=self.loss_unknown or not input_complete
        if self.loss_unknown:self.issues['loss_unknown']+=1
        if not input_complete:self.issues['input_incomplete']+=1

    def _inc(self,counter,key):
        if key not in counter and len(counter)>=self.limits.keys:
            raise DomainError('budget_exceeded','Domain distribution key budget exceeded')
        counter[key]+=1

    def _row(self,kind,event,**fields):
        if self.ledger_count>=self.limits.ledger_records:raise DomainError('budget_exceeded','Domain ledger record budget exceeded')
        row={'schema':'frame-domain-evidence-row-v1','kind':kind,'record_seq':event['record_seq'],
             'debugid':event['debugid'],'eventid':event['debugid']&0xfffffffc,'function_qualifier':event['debugid']&3,
             'native_ticks':event['native_ticks'],'raw_cpuid':event.get('raw_cpuid',event.get('cpuid')),
             'raw_tid':event.get('raw_tid',event.get('tid')),'raw_args':list(event['args']),
             'raw':event['raw'],'source_domain':event['source_domain'],**fields}
        self.on_ledger(row);self.ledger_count+=1

    def observe(self,event):
        if self.count>=self.limits.events:raise DomainError('budget_exceeded','Domain event budget exceeded')
        if not all(uint(event.get(k)) for k in ('record_seq','native_ticks','tid')) or not uint(event.get('debugid'),32) \
                or not isinstance(event.get('args'),list) or len(event['args'])!=4 or any(not uint(x) for x in event['args']):
            raise DomainError('integrity_error','Malformed native event fields')
        if self.require_fragments:
            raw=event.get('raw',{});parts=raw.get('fragments')
            if not isinstance(parts,list) or not 1<=len(parts)<=64 or sum(p.get('length',0) for p in parts)!=64 \
                    or raw.get('length')!=64 or not HEX64.fullmatch(raw.get('sha256','')):
                raise DomainError('integrity_error','Derived evidence needs a full physical record reference')
            for part in parts:
                if part.get('file')!='trace.bin' or not uint(part.get('offset')) or not uint(part.get('length')):
                    raise DomainError('integrity_error','Invalid physical record fragment')
        domain=self.policy.classify(event);event['source_domain']=domain
        namespace=domain['namespace'];cpu=domain['raw_cpuid'];tid=domain['raw_tid'];eventid=event['debugid']&0xfffffffc
        qualifier=event['debugid']&3
        if self.last_seq is not None and event['record_seq']<=self.last_seq:
            self.issues['record_order_regression']+=1;self.quality_poisoned=True;self.states.clear();self.pending.clear()
        self.last_seq=event['record_seq'];previous=self.last_ticks.get(namespace)
        if previous is not None and event['native_ticks']<previous:
            self.issues['native_clock_regression_within_domain']+=1;self.quality_poisoned=True;self.states.clear();self.pending.clear()
        if namespace not in self.last_ticks and len(self.last_ticks)>=self.limits.keys:raise DomainError('budget_exceeded','Clock-domain budget exceeded')
        self.last_ticks[namespace]=event['native_ticks'];self.count+=1
        self._inc(self.counts,(str(cpu),domain['status']));self._inc(self.families,(namespace,tid,eventid))
        self._inc(self.qualifiers,(eventid,qualifier))
        if event.get('loss_notification'):
            self.issues['observed_loss_notification']+=1;self.quality_poisoned=True;self.states.clear();self.pending.clear()
        if eventid>>24==7:self._lifecycle(event,eventid,qualifier)
        if eventid==self.candidate_id:
            self.candidate_count+=1;self._inc(self.candidate_cpus,str(cpu))
            for pos,value in enumerate(event['args']):
                if value not in self.slot_counts[pos] and len(self.slot_counts[pos])>=self.limits.candidate_values:
                    raise DomainError('budget_exceeded','Candidate argument cardinality budget exceeded')
                self.slot_counts[pos][value]+=1
            if self.previous_candidate is not None:
                old=self.previous_candidate
                if namespace==old['source_domain']['namespace'] and tid==old['tid']:
                    self.candidate_steps['adjacent_pairs_same_raw_domain_tid']+=1
                    if event['args'][0]-old['args'][0]==1:self.candidate_steps['arg0_step_one']+=1
                    if event['args'][2]-old['args'][2]==event['native_ticks']-old['native_ticks']:
                        self.candidate_steps['arg2_delta_equals_native_tick_delta']+=1
            self.previous_candidate=event
            if len(self.samples)<self.limits.samples:self.samples.append(event)
        self._anchors(event)
        self._shared_tuple(event)
        if eventid>>24!=7:self._pair(event,eventid,qualifier)

    def _shared_tuple(self,event):
        # Explicit research hypothesis only: class/subclass31/80, slots0+1,
        # slot1 in supplied anchor values. No context/frame/PID naming implied.
        if event['debugid']>>16!=0x3180 or event['args'][1] not in self.anchors:return
        key=tuple(event['args'][:2]);namespace=event['source_domain']['namespace']
        group=self.argument_groups.get(key)
        if group is None:
            if len(self.argument_groups)>=self.limits.argument_groups:
                self.issues['argument_group_tracking_budget_exhausted']+=1;return
            group={};self.argument_groups[key]=group
        other=next((value for source,value in group.items() if source!=namespace),None)
        if other is not None:
            self.issues['shared_argument_tuple_cross_source_observations']+=1
            if self.shared_tuple_samples<self.limits.samples:
                self._row('cross_source_equal_argument_tuple',event,argument_slots=[0,1],raw_tuple=list(key),
                    other_evidence=other,verified_object_edge=False,clock_identity_verified=False,
                    reason='Exact raw parameter equality, possibly repeated; no App binding or object identity definition')
                self.shared_tuple_samples+=1
        if namespace not in group:
            if len(group)>=8:
                self.issues['argument_group_source_budget_exhausted']+=1;return
            group[namespace]={'raw':event['raw'],'record_seq':event['record_seq'],'debugid':event['debugid'],
                'native_ticks':event['native_ticks'],'raw_cpuid':event.get('raw_cpuid',event.get('cpuid')),
                'raw_tid':event['tid'],'source_domain':event['source_domain'],'raw_tuple':list(key)}

    def _lifecycle(self,event,eventid,qualifier):
        self._inc(self.lifecycle_counts,(eventid,qualifier));rule=LIFECYCLE.get(eventid)
        allowed=event['source_domain']['threadmap_join_allowed']
        row={'interpretation':'local_pykdebugparser_1.10.0_research_only','device_abi_certified':False,
             'qualifier':qualifier,'state_transition_applied':False,'quality_poisoned':self.quality_poisoned}
        if not rule or qualifier!=0:
            row.update(status='uninterpreted_string_or_qualifier',reason='No reviewed complete state transition rule')
        elif not allowed:
            row.update(status='unverified_source_domain',transition_candidate=rule[0],
                subject_raw_tid_candidate=event['args'][0] if rule[1]=='args[0]' else event['tid'],
                pid_candidate=None if rule[2] is None else event['args'][int(rule[2][5])],
                reason='Native fields retained; unreviewed domain cannot feed a kernel-thread lifecycle map')
        else:
            kind,tid_field,pid_field=rule
            subject=event['args'][0] if tid_field=='args[0]' else event['tid']
            pid=None if pid_field is None else event['args'][int(pid_field[5])]
            key=(event['source_domain']['namespace'],subject);old=self.states.get(key)
            if old is None and len(self.states)>=self.limits.lifecycle_states:raise DomainError('budget_exceeded','Lifecycle subject budget exceeded')
            state={'pid':pid,'generation':old['generation'] if old else 0,'last_ref':event['raw'],
                   'active':kind in ('newthread','exec'),'trusted_for_attribution':False}
            reason='observed_birth_without_pre_window_history'
            if kind=='newthread' and old:
                if old['active'] and old['pid']!=pid:
                    self.issues['conflicting_active_tid_owner']+=1;reason='conflicting_active_tid_owner'
                else:reason='tid_reuse_or_repeated_birth'
                state['generation']+=1;self.issues['tid_reuse_or_repeated_birth']+=1
            elif kind.startswith('thread_terminate'):
                reason='observed_exit' if old else 'exit_without_observed_birth'
                if old and pid is not None and old['pid']!=pid:
                    self.issues['exit_pid_conflict']+=1;reason='exit_pid_conflict'
                if pid is None and old:state['pid']=old['pid']
            elif kind=='exec':
                if pid not in self.process_generations and len(self.process_generations)>=self.limits.lifecycle_states:
                    raise DomainError('budget_exceeded','Process generation budget exceeded')
                self.process_generations[pid]=self.process_generations.get(pid,0)+1
                self.issues['exec_instance_boundary_unverified']+=1;reason='exec_requires_new_native_instance_evidence'
            self.states[key]=state
            row.update(status='derived_transition_candidate',subject_raw_tid=subject,pid_candidate=pid,
                generation=state['generation'],active=state['active'],state_transition_applied=True,
                transition_candidate=kind,reason=reason,previous_evidence=None if old is None else old['last_ref'],
                eligible_for_attribution=False)
        if self.target_pid in event['args'] or event['tid']==self.target_pid:self.lifecycle_matches+=1
        self._row('lifecycle',event,**row)

    def _anchors(self,event):
        for value in self.anchors:
            slots=[i for i,x in enumerate(event['args']) if x==value]
            if not slots:continue
            role='candidate' if (event['debugid']&0xfffffffc)==self.candidate_id else (
                'header_target_pid_only' if type(self.target_pid) is int and event.get('pid')==self.target_pid else 'other')
            key=(value,event['source_domain']['namespace'],role);self._inc(self.anchor_counts,key)
            examples=self.anchor_samples.setdefault(key,[])
            if len(examples)<self.limits.samples:
                examples.append({'raw':event['raw'],'record_seq':event['record_seq'],'debugid':event['debugid'],
                    'eventid':event['debugid']&0xfffffffc,'argument_slots':slots,
                    'provisional_threadmap_pid':event.get('pid'),
                    'pid_basis':'Uncertified decoder header lookup, not a PID contained in this event record'})
                self._row('equal_raw_argument_value',event,anchor_value=value,argument_slots=slots,role=role,
                    verified_object_edge=False,reason='Numeric equality does not define object identity or PID')

    def _pair(self,event,eventid,qualifier):
        if qualifier not in (1,2):return
        key=(event['source_domain']['namespace'],event['tid'],eventid,tuple(event['args']))
        if qualifier==1:
            if key in self.pending:
                self.issues['ambiguous_repeated_exact_start']+=1
                self.pending[key]=None
            else:
                if len(self.pending)>=self.limits.pending_pairs:
                    self.issues['pair_tracking_budget_exhausted']+=1;return
                self.pending[key]={'raw':event['raw'],'record_seq':event['record_seq'],'native_ticks':event['native_ticks']}
        else:
            old=self.pending.pop(key,None)
            if old is None:self.issues['unmatched_or_ambiguous_exact_end']+=1
            else:
                self.issues['exact_argument_start_end_pairs']+=1
                if self.issues['exact_argument_start_end_pairs']<=self.limits.samples:
                    self._row('exact_argument_start_end_pair',event,start_evidence=old,
                        clock_verified=False,verified_object_edge=False,reason='Structural pair; no App binding/submit/render semantics established')

    def finish(self):
        def rows(counter,names):return [dict(zip(names,key),count=value) for key,value in counter.items()]
        return {'schema':SCHEMA,'events':self.count,'policy':self.policy.summary(),
            'lifecycle_rule_sources':{'package':'pykdebugparser','version':'1.10.0','license':'MIT',
                'source_sha256':RULE_SOURCES,'scope':'Local parser interpretation only; device ABI unverified'},
            'domain_counts':rows(self.counts,('raw_cpuid','status')),
            'event_families':rows(self.families,('namespace','raw_tid','eventid')),
            'qualifiers':rows(self.qualifiers,('eventid','qualifier')),
            'candidate':{'eventid':self.candidate_id,'count':self.candidate_count,'raw_cpuid_counts':dict(self.candidate_cpus),
                'argument_cardinalities':[len(c) for c in self.slot_counts],
                'argument_top_values':[c.most_common(self.limits.samples) for c in self.slot_counts],
                'adjacent_observations':dict(self.candidate_steps),'samples':self.samples,
                'semantics':'raw_structure_only_not_frames_or_objects'},
            'lifecycle':{'counts':rows(self.lifecycle_counts,('eventid','qualifier')),'tracked_subjects':len(self.states),
                'process_exec_boundaries':len(self.process_generations),'target_numeric_value_mentions':self.lifecycle_matches,
                'pre_window_history':'unknown','full_window_coverage':False,'feeds_trusted_mapping':False},
            'argument_relations':[{'anchor_value':key[0],'namespace':key[1],'role':key[2],'count':value,
                'samples':self.anchor_samples[key],'verified_object_edge':False} for key,value in self.anchor_counts.items()],
            'shared_argument_tuple_audit':{'predicate':'raw class/subclass31/80; equal raw args[0:2]; slot1 in explicit anchor values',
                'tracked_groups':len(self.argument_groups),'group_limit':self.limits.argument_groups,'sample_edges':self.shared_tuple_samples,
                'semantic_identity_verified':False,'feeds_trusted_mapping':False},
            'issues':dict(self.issues),'pending_unmatched_or_ambiguous_starts':len(self.pending),
            'quality_poisoned':self.quality_poisoned,'ledger_records':self.ledger_count,
            'verified_app_object_binding_edges':0,'app_metrics_eligible':False,
            'missing_evidence':['Reviewed source-domain definition applicable to this capture',
                'App instance to render-object binding with original event/field definitions',
                'Object submit to candidate-event association in a verified clock domain',
                'Frame stage and loss/lifetime coverage certification'],
            'attempts':['Scoped raw domain/TID classification','Original-order lifecycle candidate transitions',
                'Exact native argument equality against explicit research anchors',
                'Cross-source exact equality of selected raw parameter tuples, with both physical references',
                'Same-domain/TID/eventid/four-argument exact start/end pairing',
                'Candidate argument cardinality and adjacent raw counter deltas'],
            'limitations':['Local parser interpretations are not a reviewed device lifecycle ABI',
                'No promotion from timing, foreground state, argument equality, labels or frequency',
                'Host arrival timestamps are not exact device lifetime boundaries',
                'No generic V3 support or App FPS/Jank output']}
