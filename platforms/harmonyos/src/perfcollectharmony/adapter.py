"""Explicit draft-v0.1 mapping, without importing the public project's API."""
from __future__ import annotations

from dataclasses import asdict, replace
from copy import deepcopy
import json
import threading
import time

from . import __version__
from .core import CaptureRequest, CaptureHooks, collect_core, parse_complete_chunk, read_chunk
from .frame_jank import frame_interval_fields
from .metrics import SCALAR_FIELDS
from .provenance import CONTRACT_VERSION, METRIC_CONTRACT, TIMING_CONTRACT
from .failures import FAILURE_CODES, classify_failure, stop_state
from .hdc import HdcClient, HdcError, HdcTarget, app_snapshot_results
from .app_discovery import parse_running_apps
from .observability import CURRENT_OBSERVATION, ObservedStop
from .device_info import OPTIONAL_METADATA_FIELDS, network_state_from_netsys, resolve_metadata, target_metadata
from .app_labels import label_projection, diagnose_label_response
from .sampling_rates import metric_timing
from .process_disk_io import CPU_CAPACITY_KEY, cpu_capacity_metric, disk_descriptions
from .battery_power import chip_power_capability
from .label_evidence import label_query_record, LABEL_QUERY_CONTRACT
from .metric_assurance import metric_assurance_catalog
from .hosted_target import hosted_capabilities

ADAPTER_ID = 'perfcollectharmony.hdc.sp_daemon'
ADAPTER_CONTRACT = 'perfcollect-adapter-v0.1-draft'


def _metric(item, key):
    value = item.get('value')
    reasons = [item.get(field) for field in ('source_version_reason','scope_reason',
               'normalization_reason','reliability_reason') if item.get(field)]
    return {**deepcopy(item), 'key':key, 'display_name':item.get('display_name', key),
            'statistic':item.get('statistic','raw_reported_value'),
            'window':item.get('window',{'value':None,'unit':None,'reason':'source_window_unconfirmed'}),
            'availability':'supported' if value is not None else 'unknown',
            'availability_reason':'observed_this_batch_only' if value is not None else item.get('reason_code') or 'not_observed',
            'semantic_status':'unverified','reason':reasons or ['no_independent_accuracy_or_ownership_confirmation'],
            'quality':{'status':'raw_value' if value is not None else 'missing','reason':item.get('reason_code')}}


def _target(request, sample=None, identity=None):
    proc = (sample or {}).get('proc') or {}
    identity = identity or proc.get('instance') or {}
    return {'device_id':{'value':request.connect_key,'source':'caller_selected_hdc_connect_key',
                         'stability':'unknown'},
            'app_id':request.package,'process_id':proc.get('pid') or identity.get('pid'),
            'process_instance':{'value':identity.get('token'),'status':identity.get('status','unknown'),
                'reason':identity.get('reason') or ('not_observed' if not identity.get('token') else None),
                'coverage':identity.get('coverage','post_batch_only; not continuous'),
                'binding_at_sample_time':'not_proven'},
            'target_generation':0,'native':{'proc':deepcopy(proc)}}


class HarmonyAdapter:
    stop_status = staticmethod(stop_state)
    def __init__(self, client, *, hooks: CaptureHooks | None = None):
        self.client = client
        self.hooks = hooks
        self._recording_snapshot_lock = threading.Lock()
        self._recording_snapshot = None
        self._wechat_submitter_lock = threading.Lock()
        self._wechat_submitter = None
        self._wechat_prepared = None

    @classmethod
    def bounded(cls, executable, *, output_budget_bytes=2 * 1024 * 1024):
        """Explicit transport selection; does not run HDC or discover a phone."""
        return cls(HdcClient(executable, output_budget_bytes=output_budget_bytes))

    def discover(self, stop_event=None):
        if stop_event is not None and stop_event.is_set():
            return {'status': 'cancelled', 'devices': [], 'stop': stop_state(stop_event), 'evidence': {}}
        try:
            result, targets = self.client.list_targets()
            if not result.ok:
                return {'status': 'failed', 'devices': [], 'failure': classify_failure(result=result),
                        'evidence': {'targets': asdict(result)}}
            if stop_event is not None and stop_event.is_set():
                return {'status': 'cancelled', 'devices': [], 'stop': stop_state(stop_event),
                        'evidence': {'targets': asdict(result)}}
            return {'status': 'complete', 'devices': [{**asdict(t), 'usable': t.usable,
                        'auto_selectable': t.auto_selectable, 'metadata': target_metadata(t)} for t in targets],
                    'evidence': {'targets': asdict(result)}}
        except (OSError, HdcError) as exc:
            return {'status': 'failed', 'devices': [], 'failure': classify_failure(exception=exc),
                    'evidence': {}, 'evidence_unavailable_reason': 'command_did_not_return_a_result'}

    def preflight(self, connect_key, stop_event=None, *, include_metadata=False,
                  metadata_cache=None, connection_scope=None):
        if metadata_cache is not None and (not isinstance(connection_scope, str) or not connection_scope):
            raise ValueError('connection_scope required when metadata cache is selected')
        discovery = self.discover(stop_event)
        if discovery['status'] != 'complete':
            if metadata_cache is not None and discovery['status'] == 'failed':
                metadata_cache.invalidate(connection_scope)
            return discovery
        target = next((t for t in discovery['devices'] if t['connect_key'] == connect_key), None)
        if target is None or target['state'] in ('offline', 'unauthorized', 'unknown'):
            if metadata_cache is not None:
                metadata_cache.invalidate(connection_scope)
            return {'status': 'failed', 'failure': classify_failure(
                state=target['state'] if target else 'offline', reason='explicit selected device is unavailable'),
                'evidence': discovery['evidence']}
        evidence = discovery['evidence']
        metadata = target['metadata']
        if include_metadata:
            native_target = HdcTarget(**{k: target[k] for k in ('connect_key', 'state', 'transport', 'raw')})
            cached = metadata_cache.get(connection_scope, native_target) if metadata_cache else None
            if cached is not None:
                metadata = cached
            elif not hasattr(self.client, 'device_metadata'):
                for name in OPTIONAL_METADATA_FIELDS:
                    metadata[name]['reason'] = 'client_metadata_unavailable'
            else:
                try:
                    responses = self.client.device_metadata(connect_key, stop_event)
                    metadata = resolve_metadata(metadata, responses)
                    evidence.update({'metadata.' + name: asdict(result) for name, result in responses.items()})
                    metadata['cache'] = {'status': 'fresh', 'scope': connection_scope, 'readiness_is_cached': False}
                    if (metadata_cache and all(name in responses for name in ('model', 'os'))
                            and all(result.ok for name, result in responses.items() if name != 'ram_nominal_gb')
                            and all(metadata[name]['value'] is not None for name in ('model', 'os'))):
                        metadata_cache.put(connection_scope, native_target, metadata)
                except (OSError, HdcError) as exc:
                    failure = classify_failure(exception=exc)
                    for name in OPTIONAL_METADATA_FIELDS:
                        metadata[name]['reason'] = failure['code']
                    metadata['warning'] = failure
            # Static display metadata can be cached. The network snapshot describes this preparation.
            if (native_target.transport == 'usb' and hasattr(self.client, 'device_network_snapshot')
                    and (stop_event is None or not stop_event.is_set())):
                network = self.client.device_network_snapshot(connect_key)
                if network.ok and (stop_event is None or not stop_event.is_set()):
                    network_state = network_state_from_netsys(network.stdout)
                    if network_state is not None:
                        metadata['network_state'] = network_state
        if stop_event is not None and stop_event.is_set():
            return {'status': 'cancelled', 'target': {**target, 'metadata': metadata},
                    'evidence': evidence, 'stop': stop_state(stop_event)}
        return {'status': 'ready', 'target': {**target, 'metadata': metadata}, 'evidence': evidence,
                'capture_capability': 'unknown_until_current_complete_batch',
                'metrics': self.describe()['metrics']}

    def apps(self, connect_key, stop_event=None, *, include_labels=False, label_cache=None,
             connection_scope=None, language_scope=None, user_scope=None,include_installed=False):
        if type(include_installed) is not bool or (include_installed and include_labels is not True):
            raise ValueError('include_installed must be boolean and requires include_labels=True')
        if (include_labels or label_cache is not None) and not all(isinstance(v, str) and v for v in (connection_scope, language_scope, user_scope)):
            raise ValueError('explicit connection/language/user scope required for labels')
        query_state = 'skipped' if include_labels else 'not_requested'
        query_response = query_exception = query_started = query_finished = cache_origin = None
        label_diagnostics = None
        def query_record(cancelled=False):
            return label_query_record(connect_key=connect_key, state=query_state,
                diagnostics=label_diagnostics, response=query_response, exception=query_exception,
                started=query_started, finished=query_finished, connection_scope=connection_scope,
                language_scope=language_scope, user_scope=user_scope, cache_origin=cache_origin,
                cancelled=cancelled, output_budget_bytes=getattr(self.client, 'output_budget_bytes', None))
        def finish(payload):
            if include_installed and payload.get('status')!='complete':
                payload={**payload,'listing_scope':'unavailable','catalog_status':'unavailable',
                    'catalog_reason':'running_apps_query_not_complete','catalog_count':None,
                    'running_count':None,'listed_count':None}
            return {**payload, 'label_query': query_record(payload.get('status') == 'cancelled')}
        ready = self.preflight(connect_key, stop_event)
        if ready['status'] != 'ready':
            if label_cache is not None and ready['status'] == 'failed':
                label_cache.invalidate(connection_scope)
            return finish({**ready, 'apps': []})
        evidence = dict(ready['evidence'])
        try:
            snapshot = app_snapshot_results(self.client, connect_key, stop_event)
            evidence.update({name: asdict(receipt) for name, receipt in snapshot.items()
                             if not isinstance(receipt, Exception)})
            if stop_event is not None and stop_event.is_set():
                return finish({'status': 'cancelled', 'apps': [], 'evidence': evidence, 'stop': stop_state(stop_event)})
            processes, abilities = snapshot['processes'], snapshot['abilities']
            if isinstance(processes, Exception):
                raise processes
            if not processes.ok:
                return finish({'status': 'failed', 'apps': [], 'failure': classify_failure(result=processes),
                               'evidence': evidence})
            if isinstance(abilities, Exception):
                warning = {**classify_failure(exception=abilities), 'stage': 'abilities',
                           'evidence_unavailable_reason': 'command_did_not_return_a_result'}
                ability_text = ''
            else:
                warning = None if abilities.ok else classify_failure(result=abilities)
                ability_text = abilities.stdout if abilities.ok else ''
            apps = parse_running_apps(processes.stdout, ability_text)
            labels = None; digest = None; reason = 'label_query_not_requested'; cache_status = 'disabled'
            if include_labels:
                cached = label_cache.get(connection_scope, connect_key, language_scope, user_scope) if label_cache else None
                if cached is not None:
                    labels, digest, reason = cached['labels'], cached['digest'], cached['reason']
                    label_diagnostics = cached.get('diagnostics') or {
                        'status': 'unavailable', 'reason': 'cached_label_diagnostics_not_available'}
                    cache_status = 'hit'
                    query_state = 'cache_hit'
                    cache_origin = cached.get('query')
                elif stop_event is not None and stop_event.is_set():
                    return finish({'status': 'cancelled', 'apps': [], 'evidence': evidence, 'stop': stop_state(stop_event)})
                else:
                    cache_status = 'fresh'
                    try:
                        query_state = 'no_result'
                        query_started = time.monotonic_ns()
                        try:
                            response = self.client.app_labels(connect_key)
                        finally:
                            query_finished = time.monotonic_ns()
                        query_response = response
                        query_state = 'returned'
                        evidence['labels'] = asdict(response)
                        label_diagnostics = diagnose_label_response(response)
                        labels = label_diagnostics['labels']
                        digest = label_diagnostics['response_sha256']
                        reason = label_diagnostics['legacy_reason']
                    except (OSError, HdcError, AttributeError) as exc:
                        query_exception = exc
                        reason = classify_failure(exception=exc)['code']
                        label_diagnostics = {'status': 'unavailable', 'reason': 'label_command_did_not_return_a_result',
                                             'failure': classify_failure(exception=exc)}
                    if label_cache is not None:
                        # Cache failures too, to bound repeated unsupported-command storms.
                        label_cache.put(connection_scope, connect_key, language_scope, user_scope,
                                        {'labels': labels, 'digest': digest, 'reason': reason,
                                         'diagnostics': label_diagnostics, 'query': query_record()})
            if stop_event is not None and stop_event.is_set():
                return finish({'status': 'cancelled', 'apps': [], 'evidence': evidence, 'stop': stop_state(stop_event)})
            catalog={}
            if include_installed:
                from .app_catalog import merge_label_catalog
                catalog=merge_label_catalog(apps,labels,label_diagnostics)
                apps=catalog.pop('apps')
            return finish({'status': 'complete', 'apps': label_projection(apps, labels, language=language_scope, reason=reason,
                         digest=digest, diagnostics=label_diagnostics),
                    **catalog,
                    'label_diagnostics': ({k: v for k, v in label_diagnostics.items() if k not in ('labels', 'issues')}
                                          if label_diagnostics else {'status': 'not_requested', 'reason': reason}),
                    'device_metadata': ready['target']['metadata'], 'label_cache_status': cache_status,
                    'warning': warning, 'evidence': evidence, 'connect_key': connect_key})
        except (OSError, HdcError) as exc:
            return finish({'status': 'failed', 'apps': [], 'failure': classify_failure(exception=exc),
                    'evidence': evidence, 'evidence_unavailable_reason': 'current_command_did_not_return_a_result'})

    def describe(self):
        metrics = []
        for key,(source,unit,scope) in SCALAR_FIELDS.items():
            metrics.append(_metric({'value':None,'unit':unit,'scope':scope,'source':'SP_daemon.'+source,
                                    'source_version':'unknown','reason_code':'preflight_required'},key))
        metrics.append(_metric({'value':None,'unit':'ns','scope':'unknown','source':'SP_daemon.fpsJitters',
                                'source_version':'unknown','reason_code':'preflight_required'},'frame_intervals_ns'))
        metrics.extend(_metric(item, item['key']) for item in disk_descriptions())
        metrics.append(_metric(cpu_capacity_metric('preflight_required'), CPU_CAPACITY_KEY))
        return {'adapter_id':ADAPTER_ID,'adapter_version':__version__,'contract_version':ADAPTER_CONTRACT,
            'platform':'harmonyos','native_contract_version':CONTRACT_VERSION,'mode':'batch',
            'batch_limit':10,'expected_source_period_ms':{'value':None,'reason':'current_device_not_probed'},
            'capabilities': {'discovery': 'discover', 'preflight': 'preflight', 'applications': 'apps',
                'acquisition': 'collect', 'transport': 'hdc', 'wireless': 'not_enabled_by_adapter',
                'native_stream_acquisition':'collect_stream','native_stream_probe':'probe_stream',
                'native_stream_default_readiness':'probe_required',
                'process_candidates':'process_candidates', 'process_snapshot':'probe_process_snapshot',
                'process_selection':'select_user_process', 'selected_stream_request':'prepare_user_stream',
                'candidate_observation':'observe_process_candidates',
                'app_window_preparation':'prepare_app_window','app_window_validation':'collect_app_window',
                'controlled_app_preparation':'prepare_app_owned','controlled_app_acquisition':'collect_app_owned',
                'controlled_app_device_qualification':'probe_required',
                'manual_recording_plan':'plan_manual_recording','manual_recording_execution':'probe_required',
                'app_recording_process_disk':'optional_permission_dependent_procfs_storage_counters',
                'device_capture': 'unknown_until_current_complete_batch',
                'failure_codes': list(FAILURE_CODES),
                'source_semantics': 'per_metric; unverified unless independently evidenced'},
            'preparation_contract': {'evidence': 'map of command-name to CommandResult fields',
                'labels': {'contract_version': LABEL_QUERY_CONTRACT, 'envelope': 'label_query',
                           'original_command_response': 'evidence.labels; caller owns persistence'},
                'no_result': 'empty evidence map plus evidence_unavailable_reason/failure',
                'metadata': 'optional preflight include_metadata; display-only cache requires explicit connection_scope',
                'stop_observation': 'optional collect observation=CaptureObservation; caller owns request and durable-end times'},
            'refresh': {'mode': 'whole_batch', 'source_period_ms': None,
                'host_refresh_period_ms': None, 'reason': 'batch duration and HDC overhead are device dependent'},
            'sampling': {'default_requested_interval_ms': None, 'maximum_declared_live_hz': None,
                'requested_frequency_control': 'not_implemented',
                'effective': 'per-sample metric_timing: reported source spacing only',
                'source_probe_frequency': 'unknown_per_metric',
                'batch_send_period': 'whole batch plus transport overhead; not continuous realtime'},
            'chip_power': chip_power_capability(),
            'transport_limits': {'output_budget_bytes': getattr(self.client, 'output_budget_bytes', None),
                'bounded_transport_enabled': getattr(self.client, 'output_budget_bytes', None) is not None,
                'max_event_json_bytes': 8 * 1024 * 1024,
                'command_timeout_seconds': 'max(60, rounds*2+30)',
                'timeout_is_stop_latency_bound': False},
            'publish_policy':'only complete validated batches, synchronous emit with caller backpressure',
            'stop':{'mechanism':'cooperative before commands and between batches',
                    'normal_upper_bound_seconds':None,'exception_upper_bound_seconds':None,
                    'reason':'inflight synchronous HDC command may wait for timeout; remote cleanup unverified'},
            'metrics':metrics,'dynamic_metrics':'core/firmware fields preserved per sample',
            'metric_contract':deepcopy(METRIC_CONTRACT),
            'metric_assurance': metric_assurance_catalog(),
            'hosted_target': hosted_capabilities(),
            'timing_contract':{**deepcopy(TIMING_CONTRACT),
                              'publish_time':'caller-owned; core does not provide storage-durable or presentation timestamps'}}

    def collect(self, request: CaptureRequest, emit, stop_event=None, *, observation=None, **kwargs):
        if observation is None:
            return self._collect(request, emit, stop_event, **kwargs)
        observation.begin(stop_event, session_id=request.session_id)
        token = CURRENT_OBSERVATION.set(observation)
        hooks = self.hooks or CaptureHooks()
        original_cleanup = hooks.cleanup
        hooks = replace(hooks, cleanup=lambda: observation.cleanup(original_cleanup))
        try:
            result = self._collect(request, emit, ObservedStop(observation), hooks_override=hooks,
                                   observation=observation, **kwargs)
        except BaseException as exc:
            observation.finish(exception=exc)
            raise
        else:
            observation.finish(outcome=result.status)
            return result
        finally:
            CURRENT_OBSERVATION.reset(token)

    def observe_wagame_surface(self, connect_key, *, layer_name=None, previous=None, stop_event=None):
        """Explicit RenderService diagnostics with unverified timestamp semantics."""
        from .render_surface import observe_wagame_surface
        return observe_wagame_surface(self.client, connect_key, layer_name=layer_name,
                                      previous=previous, stop_event=stop_event)

    def stream_readiness(self, request, apps_response, help_response):
        from .stream_capture import stream_readiness
        return stream_readiness(request, apps_response, help_response)

    def prepare_app_window(self, apps_response, session_id, connect_key, package, **kwargs):
        from .app_window import prepare_app_window
        return prepare_app_window(apps_response,session_id,connect_key,package,**kwargs)

    @staticmethod
    def app_recording_limits():
        """Return the same internal budgets used by formal app recording."""
        from .recording_lifecycle import APP_RECORDING_LIMITS
        return asdict(APP_RECORDING_LIMITS)

    def plan_manual_recording(self, request, limits=None):
        from .recording_lifecycle import manual_recording_plan
        return manual_recording_plan(request,limits)

    def recording_target_snapshot(self, connect_key, stop_event=None):
        """Fresh exact-process evidence for ordinary App recording on the selected device."""
        if not isinstance(connect_key, str) or not connect_key.strip():
            raise ValueError('explicit device connection key required')
        snapshot = {'connect_key': connect_key, 'apps': [], 'evidence': {}}
        # Every new attempt invalidates the previous receipt, even on failure.
        with self._recording_snapshot_lock:
            self._recording_snapshot = (snapshot, None, None)
        if stop_event is not None and stop_event.is_set():
            return {**snapshot, 'status': 'cancelled', 'stop': stop_state(stop_event)}
        try:
            result = self.client.shell(connect_key, 'ps -ef', timeout_s=10)
        except (OSError, HdcError) as exc:
            return {**snapshot, 'status': 'failed', 'failure': classify_failure(exception=exc)}
        snapshot['evidence']['processes'] = asdict(result)
        if stop_event is not None and stop_event.is_set():
            return {**snapshot, 'status': 'cancelled', 'stop': stop_state(stop_event)}
        if not result.ok:
            return {**snapshot, 'status': 'failed', 'failure': classify_failure(result=result)}
        if tuple(result.argv[1:]) != ('-t', connect_key, 'shell', 'ps -ef'):
            failure = classify_failure(reason='process response does not match the explicit device query')
            return {**snapshot, 'status': 'failed', 'failure': failure}
        apps = parse_running_apps(result.stdout, '')
        snapshot.update(status='complete', apps=[{**app, 'source': 'ps -ef'} for app in apps])
        with self._recording_snapshot_lock:
            if self._recording_snapshot is not None and self._recording_snapshot[0] is snapshot:
                self._recording_snapshot = (snapshot, result, stop_event)
        return snapshot

    def _consume_recording_target_snapshot(self, snapshot, connect_key, stop_event):
        with self._recording_snapshot_lock:
            entry = self._recording_snapshot
            if entry is None or entry[0] is not snapshot:
                return None
            self._recording_snapshot = None
        _, result, snapshot_stop = entry
        if (result is None or (snapshot_stop is not None and (snapshot_stop is not stop_event or snapshot_stop.is_set()))
                or (stop_event is not None and stop_event.is_set())
                or snapshot.get('connect_key') != connect_key
                or (snapshot.get('evidence') or {}).get('processes') != asdict(result)):
            return None
        if tuple(result.argv) != (self.client.executable, '-t', connect_key, 'shell', 'ps -ef'):
            return None
        return result

    def open_app_help_session(self, connect_key):
        from .app_help import AppHelpSession
        return AppHelpSession(self.client, connect_key)

    def bind_wechat_render_submitter(self, connect_key, *, stop_event=None, trace_capture=None):
        from .wechat_submitter import bind_wechat_render_submitter
        with self._wechat_submitter_lock:
            self._wechat_submitter = None
            binding, reason = bind_wechat_render_submitter(
                self, connect_key, stop_event=stop_event, trace_capture=trace_capture)
            if binding is None:
                return {'status': 'unverified', 'reason': reason}
            self._wechat_submitter = binding
        return {'status': 'verified', 'pid': binding.pid, 'scope': binding.scope, 'source': binding.source}

    def _consume_wechat_preparation(self, preparation):
        with self._wechat_submitter_lock:
            pending = self._wechat_prepared
            if pending is None or pending[0] is not preparation:
                return None
            self._wechat_prepared = None
            return pending[1]

    def prepare_app_recording(self, apps_response, session_id, connect_key, package, *,
                              stop_event=None, selected_start_ticks=None, **kwargs):
        from .app_recording import prepare_app_recording
        from .wechat_submitter import (WECHAT_PACKAGE, bind_wechat_render_submitter, manual_runtime_binding,
                                       runtime_candidates)
        manual_runtime = selected_start_ticks is not None
        selected_pid = kwargs.get('selected_pid')
        if kwargs.get('wechat_game') is not True or package != WECHAT_PACKAGE or (selected_pid is not None and not manual_runtime):
            if manual_runtime:
                raise ValueError('selected_start_ticks requires WeChat runtime candidate selection')
            return prepare_app_recording(self, apps_response, session_id, connect_key, package, **kwargs)
        if stop_event is None:
            with self._recording_snapshot_lock:
                snapshot_receipt = self._recording_snapshot
                if snapshot_receipt is not None and snapshot_receipt[0] is apps_response:
                    stop_event = snapshot_receipt[2]
        with self._wechat_submitter_lock:
            runtime_evidence = {}
            binding, self._wechat_submitter = self._wechat_submitter, None
            self._wechat_prepared = None
            screening = {}
            candidates = None
            if manual_runtime:
                binding = manual_runtime_binding(self.client, connect_key, apps_response, selected_pid,
                                                 selected_start_ticks, stop_event)
            elif binding is None or binding.key != connect_key or not binding.fresh():
                binding, reason = bind_wechat_render_submitter(self, connect_key, stop_event=stop_event,
                    prepared_apps=apps_response, screen_diagnostic=screening, runtime_evidence=runtime_evidence)
                if reason is not None and not screening:
                    screening.update(candidate_count=0, elapsed_ms=0, reason=reason)
            if not manual_runtime and (binding is None or not binding.verified or binding.name == WECHAT_PACKAGE):
                candidates = runtime_candidates(self.client, connect_key, apps_response, runtime_evidence, stop_event)
            result = prepare_app_recording(self, apps_response, session_id, connect_key, package,
                                           _binding=binding, _screening=screening or None,
                                           _runtime_candidates=candidates or None, **kwargs)
            if binding is not None and result.get('recording_process_locked'):
                self._wechat_prepared = (result, binding)
            return result

    def collect_app_recording(self, preparation, emit, stop_event=None, **kwargs):
        from .app_recording import collect_app_recording
        return collect_app_recording(self, preparation, emit, stop_event, **kwargs)

    def prepare_app_owned(self, apps_response, session_id, connect_key, package, **kwargs):
        from .app_owned import prepare_app_owned
        return prepare_app_owned(self,apps_response,session_id,connect_key,package,**kwargs)

    def collect_app_owned(self, preparation, emit, stop_event=None, **kwargs):
        from .app_owned import collect_app_owned
        return collect_app_owned(self,preparation,emit,stop_event,**kwargs)

    def collect_app_window(self, request, emit, stop_event=None, **kwargs):
        from .app_window import collect_app_window
        return collect_app_window(self,request,emit,stop_event,**kwargs)

    def process_candidates(self, apps_response, package, **kwargs):
        from .process_selection import process_candidates
        return process_candidates(apps_response,package,**kwargs)

    def observe_process_candidates(self, apps_response, package, help_response, **kwargs):
        from .process_selection import observe_process_candidates
        return observe_process_candidates(self,apps_response,package,help_response,**kwargs)

    def probe_process_snapshot(self, apps_response, package, pid, process_name, help_response, **kwargs):
        from .process_selection import probe_process_snapshot
        return probe_process_snapshot(self,apps_response,package,pid,process_name,help_response,**kwargs)

    def select_user_process(self, apps_response, package, pid, process_name, **kwargs):
        from .process_selection import select_user_process
        return select_user_process(apps_response,package,pid,process_name,**kwargs)

    def prepare_user_stream(self, selection, session_id, apps_response, **kwargs):
        from .process_selection import prepare_user_stream
        return prepare_user_stream(selection,session_id,apps_response,**kwargs)

    def probe_stream(self, request, emit, stop_event=None, **kwargs):
        from .stream_capture import probe_stream
        return probe_stream(self, request, emit, stop_event, **kwargs)

    def collect_stream(self, request, emit, stop_event=None, **kwargs):
        from .stream_capture import collect_stream
        return collect_stream(self, request, emit, stop_event, **kwargs)

    def _collect(self, request, emit, stop_event=None, *, hooks_override=None, observation=None, **kwargs):
        hooks = hooks_override or self.hooks or CaptureHooks()
        try:
            request.validate()
            if not 1 <= request.chunk_rounds <= 10:
                raise ValueError('adapter batch limit is 1..10; legacy one-shot mode is not this API')
        except BaseException:
            if hooks.cleanup is not None:
                hooks.cleanup()
            raise
        seq = 0
        terminal = None
        last_failure = None
        last_metric_seen = {}
        live_capture = (isinstance(self.client, HdcClient)
                        and hooks.read_chunk is read_chunk and hooks.parse is parse_complete_chunk)
        def send(kind, payload):
            nonlocal seq
            event = {'contract_version':ADAPTER_CONTRACT,'session_id':request.session_id,
                'platform':'harmonyos','adapter_id':ADAPTER_ID,'adapter_version':__version__,
                'event_seq':seq,'event':kind,'payload':payload}
            size = 0
            for chunk in json.JSONEncoder(ensure_ascii=False, sort_keys=True, allow_nan=False,
                                          separators=(',', ':')).iterencode(event):
                size += len(chunk.encode('utf-8'))
                if size > 8 * 1024 * 1024:
                    raise ValueError('adapter event byte budget exceeded; no evidence or samples clipped')
            if emit(event) is False:
                raise RuntimeError('emit rejected adapter event; capture terminated')
            seq += 1
        def consume(event):
            nonlocal terminal, last_failure
            p = event.payload
            if event.kind == 'session_end':
                terminal = {**asdict(p['result']),'ended_at':p['ended_at'],'remote_cleanup':'unverified'}
                if p['result'].status == 'failed':
                    terminal['failure'] = deepcopy(last_failure) or classify_failure(reason=p['result'].reason)
            elif event.kind == 'session_info':
                send('diagnostic',{'stage':'preflight_resolved','native_meta':p['meta'],
                                  'target':_target(request,identity=p['meta']['target_identity'])})
            elif event.kind == 'diagnostic':
                payload = deepcopy(p)
                if p.get('failure') is not None:
                    last_failure = deepcopy(p['failure'])
                elif p.get('status') == 'failed' or (p.get('result') is not None and not p['result'].ok):
                    payload['failure'] = classify_failure(result=p.get('result'), reason=p.get('reason', ''))
                    if payload['failure']['code'] == 'unknown_failure' and last_failure:
                        payload['failure'] = deepcopy(last_failure)
                    else:
                        last_failure = deepcopy(payload['failure'])
                if payload.get('target_resolution') is not None and payload.get('failure') is not None:
                    payload['failure']['target_resolution'] = deepcopy(payload['target_resolution'])
                    last_failure = deepcopy(payload['failure'])
                if payload.get('result') is not None:
                    payload['result'] = asdict(payload['result'])
                payload['target'] = _target(request, identity=p.get('identity'))
                payload['batch_id'] = f'{request.session_id}:batch:{p["chunk"]}' if 'chunk' in p else None
                send('diagnostic',payload)
            elif event.kind == 'sample_batch':
                batch_id = f'{request.session_id}:batch:{p["chunk"]}'
                samples=[]
                for index,sample in enumerate(p['samples']):
                    public_sample = {'sample_id':f'{batch_id}:sample:{index}','seq':sample['round'],'index':index,
                        'target':_target(request,sample,p['identity']),
                        'source_timestamp':{'value':sample['ts'],'unit':'ms',
                            'clock_domain':'SP_daemon_timestamp_epoch_unverified','reason':'no_device_host_clock_mapping'},
                        'metrics':{key:_metric(item,key) for key,item in sample['metrics'].items()},
                        'metric_timing': metric_timing(sample['metrics'], sample['ts'], last_metric_seen),
                        'native':sample}
                    if live_capture:
                        public_sample.update(frame_interval_fields(public_sample['metrics']))
                    samples.append(public_sample)
                send('sample_batch',{'batch_id':batch_id,'samples':samples,'validation':p['validation'],
                    'target':_target(request,identity=p['identity']),
                    'source_origin':{'value':p['source_origin'],'unit':'ms','clock_domain':'SP_daemon_timestamp_epoch_unverified'},
                    'host_received_monotonic_ns':p['result'].received_host_monotonic_ns,
                    'host_received_utc':p['result'].received_host_utc,
                    'host_received_time_status':'observed_command_return' if p['result'].received_host_monotonic_ns is not None else 'unknown',
                    'host_received_time_reason':None if p['result'].received_host_monotonic_ns is not None else 'transport_did_not_supply_observation',
                    'raw_evidence':{'command':p['command'],'result':asdict(p['result']),
                                    'policy':'complete returned text; caller owns persistence and byte budget'},
                    'delivery':'synchronous emit return; durability is caller-owned'})
        # Initial envelope does not probe the device. Core owns acquisition only.
        # Use its finally hook even if this first emit fails.
        try:
            send('session_info',{'description':self.describe(),'target':_target(request),
                                 'capture_request': asdict(request)})
        except BaseException:
            if hooks.cleanup is not None:
                hooks.cleanup()
            raise
        result = collect_core(self.client, request, consume, stop_event, hooks=hooks, **kwargs)
        # A success end cannot be delivered before the core finally hook completes.
        send('session_end',{**terminal,'local_core_finally_completed':True,
                            **({'backend_observation': observation.snapshot()} if observation else {}),
                            'platform_storage_completed':'unknown; caller-owned'})
        return result
