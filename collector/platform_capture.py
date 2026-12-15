"""Platform event admission and synchronous durable batch storage (draft v0.1)."""
import hashlib
import base64
import json
import math
import os
import zlib

CONTRACT = "perfcollect-adapter-v0.1-draft"
FORMAT = "perfcollect-platform-v1"
STORAGE_ENCODING = 'zlib-base64-event-v1'
MAX_BYTES = 8 * 1024 * 1024
IOS_BOUNDED_PROFILE = 'sdk_standard_paced_bounded'
IOS_STREAM_MAX_POINTS = 120
IOS_STREAM_PROFILE = 'sdk_standard_paced_stream'
IOS_GRAPHICS_PROFILE = 'sdk_graphics_controlled'
IOS_COMBINED_PROFILE = 'sdk_sysmon_graphics_combined_30s'
IOS_NETWORK_PROFILE = 'sdk_sysmon_graphics_network_15s'
IOS_NETWORK30_PROFILE = 'sdk_sysmon_graphics_network_30s'
IOS_APPFPS_PROFILE = 'ios_app_frames_180s'
IOS_RECEIVE_PROFILE = 'ios_app_frames_receive_25s'
IOS_CONTINUOUS_PROFILE = 'continuous_metrics_v1'


def event_capacity(platform, profile=None):
    if profile is None:
        return MAX_BYTES
    if platform == 'ios' and profile == IOS_BOUNDED_PROFILE:
        return 32 * 1024 * 1024
    if platform == 'ios' and profile in (IOS_STREAM_PROFILE,IOS_GRAPHICS_PROFILE,IOS_COMBINED_PROFILE,IOS_NETWORK_PROFILE,IOS_NETWORK30_PROFILE,IOS_APPFPS_PROFILE,IOS_RECEIVE_PROFILE,IOS_CONTINUOUS_PROFILE):
        return 1024 * 1024
    raise ValueError('unsupported event capacity profile')


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def storage_record(value, raw):
    """Independent lossless records: no cross-line dictionary or mutable schema."""
    if value.get('event') != 'sample_batch':
        return raw
    compressed = encoded({'event': 'compressed_event', 'encoding': STORAGE_ENCODING,
                          'size': len(raw), 'data': base64.b64encode(zlib.compress(raw, 3)).decode('ascii')})
    return compressed if len(compressed) < len(raw) else raw


def restore_record(value, limit, permitted):
    if value.get('event') != 'compressed_event':
        return value
    if not permitted or value.get('encoding') != STORAGE_ENCODING:
        raise ValueError('unsupported report storage encoding')
    size = value.get('size')
    if type(size) is not int or not 0 < size <= limit:
        raise ValueError('invalid expanded event size')
    try:
        compressed = base64.b64decode(value['data'], validate=True)
        decoder = zlib.decompressobj()
        raw = decoder.decompress(compressed, size + 1)
        if len(raw) != size or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise ValueError('incomplete or oversized compressed event')
        event = json.loads(raw)
        if not isinstance(event, dict) or event.get('event') != 'sample_batch':
            raise ValueError('invalid compressed event type')
        return event
    except (KeyError, TypeError, zlib.error) as exc:
        raise ValueError('invalid compressed report event') from exc


class BatchReceiver:
    """One caller, one file; whole batch per line, fsync before acknowledgment.

    A failed write poisons this receiver. No automatic retry or successful end.
    Bounded event count bounds the in-memory duplicate ledger.
    """
    def __init__(self, path, session_id, platform, max_events=None, execution="unknown", device_info=None,
                 capacity_profile=None, continuous_request=None):
        if platform not in ("android", "ios", "harmonyos"):
            raise ValueError("unknown platform")
        if device_info is not None and (not isinstance(device_info, dict) or len(encoded(device_info)) > 65536):
            raise ValueError('invalid device display metadata')
        self.session_id, self.platform = session_id, platform
        self.max_bytes = event_capacity(platform, capacity_profile)
        self.capacity_profile = capacity_profile
        self.max_events = 100000 if max_events is None else max_events
        self.continuous_request = None
        self.admission = None
        self.public_file_limit = None
        if capacity_profile == IOS_CONTINUOUS_PROFILE:
            from perfcollect.adapters.ios.ios_continuous_contract import validate_request, public_event_ceiling
            self.continuous_request = validate_request(continuous_request)
            policy = self.continuous_request['continuous']
            if policy['run_id'] != session_id:
                raise ValueError('continuous run/session mismatch')
            ceiling = public_event_ceiling(self.continuous_request)
            self.max_events = ceiling if max_events is None else min(max_events, ceiling)
            # Parent JSONL is budgeted separately from the source-owned archive.
            self.public_file_limit = max(16*1024**2, policy['storage']['max_archive_bytes']//8)
        if capacity_profile in (IOS_APPFPS_PROFILE,IOS_RECEIVE_PROFILE):
            self.max_events=min(self.max_events,4098)
        if capacity_profile in (IOS_COMBINED_PROFILE,IOS_NETWORK_PROFILE,IOS_NETWORK30_PROFILE):
            self.max_events=min(self.max_events,116 if capacity_profile == IOS_NETWORK30_PROFILE else 76 if capacity_profile == IOS_NETWORK_PROFILE else 100)
        self.seq, self.count = 0, 0
        self.events, self.batches, self.samples = {}, set(), set()
        self.ended = self.failed = False
        self.end_status = None
        self.end_reason = None
        self.last_time = None
        self.time_domain = None
        self.target_identity = None
        self.adapter_identity = None
        self.source_clocks = {}
        self.source_sequences = {}
        self.process_binding = None
        self.network_count=0
        self.network_clock=None
        self.temperature_count=0
        self.temperature_clock=None
        self.stream = open(path, "xb")
        try:
            meta = {"event": "meta", "format": FORMAT, "platform": platform,
                         "session_id": session_id, "contract_version": CONTRACT, "execution": execution,
                         "device_info": device_info}
            if capacity_profile is not None:
                meta['event_capacity_profile'] = capacity_profile
            self.compress_batches = platform == 'harmonyos' or self.continuous_request is not None
            if self.compress_batches:
                meta['storage_encoding'] = STORAGE_ENCODING
            if self.continuous_request is not None:
                meta['continuous_request'] = self.continuous_request
                meta['public_report_byte_limit'] = self.public_file_limit
            self._write(meta)
        except BaseException:
            self.stream.close()
            raise

    def _write(self, value, raw=None):
        try:
            if raw is None:
                raw = encoded(value)
            if self.compress_batches:
                raw = storage_record(value, raw)
            raw += b"\n"
            if self.public_file_limit is not None and self.stream.tell()+len(raw)>self.public_file_limit:
                raise ValueError('public report byte budget exceeded')
            self.stream.write(raw)
            self.stream.flush()
            os.fsync(self.stream.fileno())
        except BaseException:
            self.failed = True
            raise

    def emit(self, event):
        if self.failed or self.stream.closed:
            raise RuntimeError("receiver unavailable")
        if not isinstance(event, dict):
            raise ValueError("event must be an object")
        raw = encoded(event)
        if len(raw) > self.max_bytes:
            raise ValueError("event byte budget exceeded")
        if event.get("contract_version") != CONTRACT or event.get("session_id") != self.session_id or event.get("platform") != self.platform:
            raise ValueError("contract/session/platform mismatch")
        seq = event.get("event_seq")
        if type(seq) is not int:
            raise ValueError("invalid event sequence")
        digest = hashlib.sha256(raw).hexdigest()
        if seq in self.events:
            if self.events[seq] != digest:
                raise ValueError("same event ID with different content")
            return {"durable": True, "duplicate": True}
        if self.ended or seq != self.seq or seq >= self.max_events:
            raise ValueError("late/out-of-order event or event budget exceeded")
        adapter = (event.get("adapter_id"), event.get("adapter_version"))
        if not all(isinstance(v, str) and v for v in adapter) or (self.adapter_identity and adapter != self.adapter_identity):
            raise ValueError("adapter identity changed")
        kind, payload = event.get("event"), event.get("payload")
        if not isinstance(payload, dict) or kind not in ("session_info", "diagnostic", "sample_batch", "session_end"):
            raise ValueError("invalid event")
        if (seq == 0) != (kind == "session_info"):
            raise ValueError("session_info must be first and unique")
        pending_admission = None
        if kind=='diagnostic' and payload.get('kind')=='ios_sidecar_status_v1':
            from perfcollect.adapters.ios.ios_continuous_contract import SIDECAR_POINT_LIMITS
            source=payload.get('source')
            observed=self.temperature_count if source=='temperature' else self.network_count
            if (self.platform!='ios' or self.admission is None or
                    not self.continuous_request or self.continuous_request['continuous'].get('stop_policy')!='manual' or
                    not isinstance(source,str) or source not in SIDECAR_POINT_LIMITS or payload.get('availability')!='unavailable' or
                    payload.get('reason')!='point_limit' or type(payload.get('point_count')) is not int or
                    payload['point_count']!=SIDECAR_POINT_LIMITS[source] or observed!=payload['point_count']):
                raise ValueError('Invalid iOS sidecar capacity status')
        network_clock=None
        if kind=='diagnostic' and payload.get('kind')=='ios_network_state_v1':
            from perfcollect.adapters.ios.ios_network_state import validate
            if self.platform!='ios' or self.admission is None:raise ValueError('Network requires a bound iOS session')
            network_clock=validate(payload.get('observation'),self.network_count,self.network_clock)
        temperature_clock=None
        if kind=='diagnostic' and payload.get('kind')=='ios_temperature_point_v1':
            from perfcollect.adapters.ios.ios_temperature import validate_payload
            if self.platform!='ios' or self.admission is None:raise ValueError('Temperature requires a bound iOS session')
            temperature_clock=validate_payload(payload,self.session_id,self.admission.target,
                                               self.temperature_count,self.temperature_clock)
        if kind == 'session_info' and self.continuous_request is not None:
            from perfcollect.adapters.ios.ios_continuous_points import PointAdmission
            if payload.get('target_resolution_failed') is not True:
                pending_admission = PointAdmission(self.continuous_request, payload.get('selected_target') or {})
        if kind == "session_end":
            if payload.get("status") not in ("complete", "failed", "cancelled"):
                raise ValueError("unknown terminal status")
            if self.continuous_request is not None and self.admission is None and payload.get("status") != "failed":
                raise ValueError("unresolved continuous target requires failed terminal")
            batch_count = self.count if self.continuous_request is not None else len(self.batches)
            if payload.get("sample_count") != self.count or payload.get("batch_count") != batch_count:
                raise ValueError("terminal counts do not match durable data")
        ids = []
        last_time, domain, identity = self.last_time, self.time_domain, self.target_identity
        clocks, sequences = dict(self.source_clocks), dict(self.source_sequences)
        process_binding = self.process_binding
        if kind == "sample_batch":
            if payload.get("validation") != "passed":
                raise ValueError("batch has not passed validation")
            batch = payload.get("batch_id")
            samples = payload.get("samples")
            if not isinstance(batch, str) or not batch or batch in self.batches:
                raise ValueError("duplicate/invalid batch ID")
            if not isinstance(samples, list) or not 1 <= len(samples) <= 10:
                raise ValueError("batch sample budget exceeded")
            if self.continuous_request is not None and (len(samples)!=1 or batch!=str(self.count)):
                raise ValueError('continuous requires one ordered point per batch')
            if self.capacity_profile == IOS_BOUNDED_PROFILE and (self.batches or len(samples) != 1):
                raise ValueError('bounded diagnostic requires one batch and one sample')
            if self.capacity_profile == IOS_STREAM_PROFILE and (len(self.batches) >= IOS_STREAM_MAX_POINTS or len(samples) != 1):
                raise ValueError('stream requires single-point batches, at most 120 points')
            if self.capacity_profile == IOS_GRAPHICS_PROFILE and (len(self.batches)>=16 or len(samples)!=1):
                raise ValueError('Graphics requires single-point batches, at most 16 points')
            if self.capacity_profile == IOS_COMBINED_PROFILE and (len(self.batches)>=96 or len(samples)!=1):
                raise ValueError('combined requires single-point batches, at most 96 points')
            if self.capacity_profile == IOS_NETWORK_PROFILE and (len(self.batches)>=72 or len(samples)!=1):
                raise ValueError('network combined requires single-point batches, at most 72 points')
            if self.capacity_profile == IOS_NETWORK30_PROFILE and (len(self.batches)>=112 or len(samples)!=1):
                raise ValueError('network30 requires single-point batches, at most 112 points')
            previous = last_time
            if self.capacity_profile in (IOS_APPFPS_PROFILE,IOS_RECEIVE_PROFILE) and (len(samples)!=1 or len(self.batches)>=4096):
                raise ValueError('App FPS requires one point at a time, at most 4096')
            for index, sample in enumerate(samples):
                if not isinstance(sample, dict):
                    raise ValueError("sample must be an object")
                if sample.get('observation_mode','full_snapshot') not in ('full_snapshot','metric_update'):
                    raise ValueError('unknown metric observation mode')
                sid = sample.get("sample_id")
                expected_index = self.count if self.continuous_request is not None else index
                if not isinstance(sid, str) or not sid or sid in self.samples or sid in ids or sample.get("index") != expected_index:
                    raise ValueError("invalid sample identity/order")
                target = sample.get("target") or {}
                if not target.get("app_id") or type(target.get("target_generation")) is not int:
                    raise ValueError("missing target identity")
                observed = (target.get("device_id"), target.get("app_id"), target.get("target_generation"))
                if identity is not None and observed != identity:
                    raise ValueError("target changed: start a new experimental session")
                identity = observed
                stamp = sample.get("source_timestamp") or {}
                value = stamp.get("value")
                if type(value) not in (int, float) or not math.isfinite(value) or not stamp.get("clock_domain") or not stamp.get("unit"):
                    raise ValueError("invalid source time")
                observed_domain = (stamp.get("unit"), stamp.get("clock_domain"))
                if self.continuous_request is not None:
                    pass  # Atomic source/identity/clock admission immediately before fsync below.
                elif self.capacity_profile in (IOS_APPFPS_PROFILE,IOS_RECEIVE_PROFILE):
                    source=sample.get('observation_source')
                    metrics=sample.get('metrics')
                    pid=target.get('process_id')
                    binding=(pid,encoded(target.get('process_instance')))
                    if (type(pid) is not int or pid<=0 or not isinstance(source,str) or
                            not source.startswith('fps.object_') or not isinstance(metrics,dict) or list(metrics)!=[source] or
                            sample.get('observation_mode')!='metric_update' or
                            observed_domain!=('s','ios.activity.mapped_seconds')):
                        raise ValueError('invalid App FPS source/target/clock')
                    if process_binding is not None and binding!=process_binding:
                        raise ValueError('App FPS process identity changed')
                    metric=metrics[source]
                    if (metric.get('unit'),metric.get('scope'),metric.get('semantic_status'))!=('fps','process','experimental'):
                        raise ValueError('invalid App FPS semantics')
                    if len(clocks)>=64 and source not in clocks:
                        raise ValueError('App FPS object budget exceeded')
                    if source in clocks and value<clocks[source]:
                        raise ValueError('source clock regressed; new session required')
                    process_binding=binding;clocks[source]=value
                elif self.capacity_profile in (IOS_COMBINED_PROFILE,IOS_NETWORK_PROFILE,IOS_NETWORK30_PROFILE):
                    source=sample.get('observation_source')
                    source_limits = {'sysmon':40,'graphics':40,'network':40} if self.capacity_profile == IOS_NETWORK30_PROFILE else {'sysmon':32,'graphics':24,'network':32} if self.capacity_profile == IOS_NETWORK_PROFILE else {'sysmon':64,'graphics':48}
                    if type(source) is not str or source not in source_limits or sample.get('observation_mode') != 'metric_update':
                        raise ValueError('invalid combined observation source/mode')
                    if observed_domain != ('ns','host.monotonic.'+source+'_observation'):
                        raise ValueError('invalid combined source clock')
                    sequence=sample.get('source_observation_seq')
                    if type(sequence) is not int or sequence != sequences.get(source,0):
                        raise ValueError('combined source sequence changed')
                    if sequence >= source_limits[source]:
                        raise ValueError('combined per-source point limit exceeded')
                    pid=target.get('process_id')
                    if (source in ('sysmon','network') and (type(pid) is not int or pid<=0)) or (source == 'graphics' and pid is not None):
                        raise ValueError('invalid combined process/display identity')
                    if self.capacity_profile in (IOS_NETWORK_PROFILE,IOS_NETWORK30_PROFILE) and source in ('sysmon','network'):
                        instance=target.get('process_instance')
                        if self.capacity_profile == IOS_NETWORK30_PROFILE and (not isinstance(instance,dict) or
                                not isinstance(instance.get('value'),str) or not instance['value'].strip() or
                                instance['value'].strip().lower() in ('unknown','none','null') or instance.get('reason')):
                            raise ValueError('network30 requires a known native process instance')
                        binding=(pid,encoded(instance))
                        if source == 'network' and (process_binding is None or binding != process_binding):
                            raise ValueError('network identity requires matching durable Sysmon instance')
                        if source == 'sysmon':
                            if process_binding is not None and binding != process_binding:
                                raise ValueError('combined process identity changed')
                            process_binding=binding
                    metrics=sample.get('metrics')
                    if not isinstance(metrics,dict) or not metrics or any(
                            not (key.startswith(('cpu.','memory.','io.')) if source == 'sysmon' else
                                 key in ('network.process_rx_bytes','network.process_tx_bytes') if source == 'network' else key == 'fps' or key.startswith('gpu.'))
                            for key in metrics):
                        raise ValueError('combined metric source mismatch')
                    if source == 'network' and any(not isinstance(m,dict) or
                            (m.get('unit'),m.get('scope'),m.get('statistic')) != ('bytes','process','cumulative_counter')
                            for m in metrics.values()):
                        raise ValueError('network metrics must be cumulative process bytes')
                    if source in clocks and value < clocks[source]:
                        raise ValueError('source clock regressed; new session required')
                    clocks[source]=value; sequences[source]=sequence+1
                else:
                    if domain is not None and domain != observed_domain:
                        raise ValueError("source clock domain changed")
                    domain = observed_domain
                    if previous is not None and value < previous:
                        raise ValueError("source clock regressed; new session required")
                    previous = last_time = value
                if not isinstance(sample.get("metrics"), dict):
                    raise ValueError("missing metrics")
                for key, metric in sample["metrics"].items():
                    if not isinstance(metric, dict) or any(field not in metric for field in
                            ("value", "unit", "scope", "source", "semantic_status", "quality")):
                        raise ValueError("missing metric semantics")
                    if 'view' in metric:
                        from perfcollect.metrics.metric_registry import validate_view
                        validate_view(metric['view'])
                ids.append(sid)
        if self.continuous_request is not None and kind == 'sample_batch':
            if self.admission is None:raise ValueError('continuous session target is not initialized')
            point = dict(payload.get('continuous_point') or {})
            sequence = point.pop('seq',None)
            point['sample'] = payload['samples'][0]
            self.admission.admit({'seq':sequence,'point':point},
                lambda sample,refs: self._write(event, raw) or {'durable':True})
        else:
            self._write(event, raw)
        if pending_admission is not None:self.admission = pending_admission
        if network_clock is not None:
            self.network_count+=1;self.network_clock=network_clock
        if temperature_clock is not None:
            self.temperature_count+=1;self.temperature_clock=temperature_clock
        self.adapter_identity = adapter
        self.events[seq] = digest
        if self.continuous_request is not None and len(self.events)>64:
            del self.events[next(iter(self.events))]
        self.seq += 1
        if kind == "sample_batch":
            self.last_time, self.time_domain, self.target_identity = last_time, domain, identity
            self.source_clocks, self.source_sequences = clocks, sequences
            self.process_binding = process_binding
            if self.continuous_request is None:
                self.batches.add(payload["batch_id"])
                self.samples.update(ids)
            self.count += len(ids)
        if kind == "session_end":
            self.ended = True
            self.end_status = payload.get("status")
            self.end_reason = payload.get("reason")
        return {"durable": True, "duplicate": False}

    def close(self):
        self.stream.close()


def read_events(path, *, available=None, digest=None):
    """Reject truncated/oversized lines instead of presenting a successful report."""
    for record in read_event_records(path, available=available, digest=digest):
        yield restore_record(*record)


def read_event_records(path, *, available=None, digest=None):
    """Read bounded wire records and their metadata-dependent expansion policy."""
    with open(path, "rb") as stream:
        limit, first, compressed = MAX_BYTES, True, False
        boundary = 0
        while True:
            if available is not None and stream.tell() >= boundary:
                boundary = available(stream.tell())
                if boundary <= stream.tell():
                    return
            line = stream.readline(limit + 2)
            if not line:
                return
            if len(line) > limit + 1 or not line.endswith(b"\n"):
                raise ValueError("incomplete or oversized event line")
            if digest is not None:
                digest.update(line)
            value = json.loads(line)
            if first:
                first = False
                if value.get('event') == 'meta' and value.get('format') == FORMAT:
                    limit = event_capacity(value.get('platform'), value.get('event_capacity_profile'))
                    encoding = value.get('storage_encoding')
                    if encoding is not None and encoding != STORAGE_ENCODING:
                        raise ValueError('unsupported report storage encoding')
                    compressed = encoding == STORAGE_ENCODING and (
                        value.get('platform') == 'harmonyos' or
                        (value.get('platform') == 'ios' and
                         value.get('event_capacity_profile') == IOS_CONTINUOUS_PROFILE))
            yield value, limit, compressed


def history_sample_count(path, session_id):
    """Use the writer-validated terminal count for the history list when available."""
    if session_id:
        with open(path, "rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - 256 * 1024))
            tail = stream.read()
        if tail.endswith(b"\n"):
            _, separator, last = tail[:-1].rpartition(b"\n")
            if separator:
                try:
                    event = json.loads(last)
                except (ValueError, UnicodeError):
                    event = None
                if isinstance(event, dict) and event.get("event") == "session_end" and event.get("session_id") == session_id:
                    payload = event.get("payload")
                    count = payload.get("sample_count") if isinstance(payload, dict) else None
                    if type(count) is int and count >= 0:
                        return count
    count = 0
    try:
        for event in read_events(path):
            if event.get("event") == "sample_batch":
                count += len(event.get("payload", {}).get("samples", []))
    except (TypeError, ValueError):
        pass  # Keep the readable prefix of an incomplete report in the list.
    return count


def read_report_rows(path, *, verify_evidence=True, chart_view=False):
    """Apply persisted event capacity to batch reports; preserve legacy Android parsing."""
    with open(path, encoding='utf-8') as stream:
        first = stream.readline(MAX_BYTES + 2)
        record = json.loads(first) if first.strip() else {}
        if isinstance(record, dict) and record.get('format') == FORMAT:
            compact = chart_view == 'compact' and record.get('platform') in ('ios', 'harmonyos')
            if chart_view:
                if verify_evidence:
                    raise ValueError('完整证据校验需要原始报告行')
                from perfcollect.reports.platform_export import chart_report_rows
                events = read_events(path)
                if record.get('platform') == 'ios':
                    from perfcollect.adapters.ios.ios_history_threads import chart_events
                    events = chart_events(path, events)
                rows = chart_report_rows(events, compact=compact)
            else:
                rows = list(read_events(path))
            if not chart_view and rows[0].get("platform") == "harmonyos":
                from perfcollect.capture.platform_live import harmony_cpu_device
                rows[0]["device_info"] = harmony_cpu_device(rows[0].get("device_info"),
                    (s for row in rows for s in row.get("payload", {}).get("samples", [])))
            if rows[0].get("platform") == "ios":
                from perfcollect.capture.platform_live import device_cpu_observation
                rows[0]["device_info"] = device_cpu_observation(rows[0].get("device_info"),
                    (sample for row in rows for sample in row.get("payload", {}).get("samples", [])),
                    chart_templates=rows[0]['chart_metric_templates'] if compact else None)
            from perfcollect.storage.platform_evidence import pending_chart_verification, requires_archive
            if requires_archive(rows):
                from perfcollect.storage.platform_evidence import evidence_status
                rows[0]['evidence_status'] = (evidence_status(path, rows) if verify_evidence
                                              else pending_chart_verification())
            return rows
        stream.seek(0)
        rows = [json.loads(line) for line in stream if line.strip()]
    from perfcollect.adapters.builtin_platforms import restore_legacy_report_rows
    return restore_legacy_report_rows(path, rows)
