"""Conservative App attribution and quality evidence for decoded kdebug events."""
from bisect import bisect_right
from dataclasses import dataclass
import json

from .frame_trace_decode import ticks_to_nanoseconds
from .frame_trace_domains import DomainPolicy


@dataclass(frozen=True)
class AttributionLimits:
    snapshots: int = 64
    processes_per_snapshot: int = 4096
    threads_per_process: int = 65536
    duplicate_signatures: int = 4096
    issue_samples: int = 32
    synthetic_rules: int = 64


def _identity(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _issue_samples(limit):
    return {"count": 0, "samples": [], "limit": limit}


def _issue(issues, name, event=None):
    row = issues[name]
    row["count"] += 1
    if event is not None and len(row["samples"]) < row["limit"]:
        row["samples"].append({"record_seq": event.get("record_seq"),
                               "raw": event.get("raw"), "native_ticks": event.get("native_ticks"),
                               "raw_cpuid": event.get('raw_cpuid',event.get('cpuid')),
                               "source_domain": event.get('source_domain'),
                               "pid": event.get("pid"), "tid": event.get("tid")})


class FrameAttributor:
    """Attribution uses the original event order and discrete host-time identity snapshots."""

    ISSUES = ("lost_notifications", "unknown_loss_state", "input_gaps", "duplicate_records",
              "non_monotonic_native_clock", "non_monotonic_host_arrival",
              "missing_thread_mapping", "missing_lifecycle_snapshot",
              "pid_reuse", "tid_reuse", "target_instance_changes", "missing_correlation_evidence",
              "duplicate_tracking_budget_exhausted", "lifecycle_coverage_unknown", "unverified_source_domain")

    def __init__(self, process_map, target, *, event_loss=None, input_complete=True,
                 quality_inputs=None, limits=None, source_domains=None, execution='device_capture'):
        self.limits = limits or AttributionLimits()
        self.source_domains=source_domains or DomainPolicy(execution=execution)
        if not isinstance(self.source_domains,DomainPolicy) or self.source_domains.execution!=execution:
            raise ValueError('Source-domain policy execution must match the capture')
        self.target = target
        self._snapshots = process_map.get("snapshots", []) if isinstance(process_map, dict) else []
        if not isinstance(self._snapshots, list) or len(self._snapshots) > self.limits.snapshots:
            raise ValueError("Invalid or over-budget process snapshots")
        self._times = []
        self._by_pid = []
        self._by_tid = []
        self._pid_identities = {}
        self._tid_identities = {}
        self._ambiguous_pids = set()
        self._ambiguous_tids = set()
        self._target_instances = set()
        self._issues = {name: _issue_samples(self.limits.issue_samples) for name in self.ISSUES}
        previous = None
        for snapshot in self._snapshots:
            if not isinstance(snapshot, dict) or type(snapshot.get("host_monotonic_ns")) is not int:
                raise ValueError("Each snapshot needs integer host_monotonic_ns")
            host_ns = snapshot["host_monotonic_ns"]
            if previous is not None and host_ns < previous:
                raise ValueError("Process snapshots must retain nondecreasing host-time order")
            previous = host_ns
            processes = snapshot.get("processes")
            if not isinstance(processes, list) or len(processes) > self.limits.processes_per_snapshot:
                raise ValueError("Invalid or over-budget process list")
            by_pid, by_tid = {}, {}
            for process in processes:
                if not isinstance(process, dict) or type(process.get("pid")) is not int:
                    continue
                pid = process["pid"]
                identity = (process.get("app_id"), _identity(process.get("process_instance")))
                if pid in self._pid_identities and self._pid_identities[pid] != identity:
                    self._ambiguous_pids.add(pid)
                self._pid_identities[pid] = identity
                if pid == target.get("pid") and process.get("app_id") == target.get("app_id"):
                    self._target_instances.add(_identity(process.get("process_instance")))
                by_pid.setdefault(pid, []).append(process)
                threads = process.get("threads")
                if threads is None:
                    continue
                if not isinstance(threads, list) or len(threads) > self.limits.threads_per_process:
                    raise ValueError("Invalid or over-budget thread list")
                for thread in threads:
                    tid = thread.get("tid") if isinstance(thread, dict) else thread
                    if type(tid) is not int:
                        continue
                    if tid in self._tid_identities and self._tid_identities[tid] != pid:
                        self._ambiguous_tids.add(tid)
                    self._tid_identities[tid] = pid
                    by_tid.setdefault(tid, []).append(process)
            self._times.append(host_ns)
            self._by_pid.append(by_pid)
            self._by_tid.append(by_tid)
        if len(self._target_instances) > 1:
            _issue(self._issues, "target_instance_changes")
        self._previous_ticks = None
        self._seen = set()
        self._counts = {name: 0 for name in
                        ("direct_process", "correlated_render_object", "display_only", "unknown")}
        self._event_loss = event_loss if isinstance(event_loss, dict) else {}
        self._input_complete = input_complete is True
        if self._event_loss.get("status") != "known":
            _issue(self._issues, "unknown_loss_state")
        if not isinstance(process_map, dict) or process_map.get('covers_entire_capture_window') is not True:
            _issue(self._issues, 'lifecycle_coverage_unknown')
        for name, count in (quality_inputs or {}).items():
            if name in self._issues and type(count) is int and count > 0:
                self._issues[name]["count"] += count

    def _snapshot(self, host_ns):
        if type(host_ns) is not int or not self._times:
            return None
        index = bisect_right(self._times, host_ns) - 1
        return index if index >= 0 else None

    def _correlated(self, event):
        evidence = event.get("render_correlation")
        if not isinstance(evidence, dict) or evidence.get("status") != "verified":
            return False
        object_id = evidence.get("render_object_id", evidence.get("transaction_id"))
        if object_id is None or evidence.get("target_pid") != self.target.get("pid"):
            return False
        target_instance = evidence.get("target_process_instance")
        expected_instance = self.target.get("process_instance")
        if target_instance is None or _identity(target_instance) not in self._target_instances:
            return False
        if expected_instance is not None and _identity(target_instance) != _identity(expected_instance):
            return False
        start, end = evidence.get("start_native_ticks"), evidence.get("end_native_ticks")
        return type(start) is type(end) is int and start <= event["native_ticks"] <= end

    def evaluate(self, event):
        ticks = event["native_ticks"]
        if self._previous_ticks is not None and ticks < self._previous_ticks:
            _issue(self._issues, "non_monotonic_native_clock", event)
        self._previous_ticks = ticks
        domain=self.source_domains.classify(event)
        event['source_domain']=domain
        signature = (ticks, event["debugid"], event.get('raw_cpuid',event.get('cpuid')), event["tid"], tuple(event["args"]))
        if signature in self._seen:
            _issue(self._issues, "duplicate_records", event)
        elif len(self._seen) < self.limits.duplicate_signatures:
            self._seen.add(signature)
        else:
            _issue(self._issues, 'duplicate_tracking_budget_exhausted', event)
        if event.get("loss_notification"):
            _issue(self._issues, "lost_notifications", event)
        if event["pid"] in self._ambiguous_pids:
            _issue(self._issues, "pid_reuse", event)
        if event["tid"] in self._ambiguous_tids:
            _issue(self._issues, "tid_reuse", event)
        if domain['threadmap_join_allowed'] is not True:
            _issue(self._issues,'unverified_source_domain',event)
            category,reason='unknown','source_domain_not_reviewed_for_threadmap_join'
        elif len(self._target_instances) > 1:
            category, reason = "unknown", "target_process_instance_changed"
        elif event["pid"] in self._ambiguous_pids or event["tid"] in self._ambiguous_tids:
            category, reason = "unknown", "pid_or_tid_reuse"
        elif self._correlated(event):
            category, reason = "correlated_render_object", "explicit_verified_object_and_time_bounds"
        else:
            index = self._snapshot(event.get("host_received_monotonic_ns"))
            if index is None:
                _issue(self._issues, "missing_lifecycle_snapshot", event)
                category, reason = "unknown", "no_host_time_lifecycle_snapshot"
            else:
                processes = self._by_pid[index].get(event["pid"], [])
                process = processes[0] if len(processes) == 1 else None
                if event["pid"] is None or process is None:
                    _issue(self._issues, "missing_thread_mapping", event)
                    category, reason = "unknown", "process_or_thread_mapping_missing_or_ambiguous"
                elif process.get("app_id") == self.target.get("app_id") \
                        and event["pid"] == self.target.get("pid"):
                    threads = process.get("threads")
                    expected_instance = self.target.get("process_instance")
                    if expected_instance is None or process.get('process_instance') is None:
                        category, reason = 'unknown', 'target_native_instance_unknown'
                    elif expected_instance is not None \
                            and _identity(process.get("process_instance")) != _identity(expected_instance):
                        category, reason = "unknown", "target_process_instance_mismatch"
                    elif threads is None:
                        _issue(self._issues, 'missing_thread_mapping', event)
                        category, reason = 'unknown', 'target_thread_mapping_unavailable'
                    elif isinstance(threads, list) and (len(self._by_tid[index].get(event['tid'], [])) != 1
                            or self._by_tid[index][event['tid']][0] is not process):
                        _issue(self._issues, "missing_thread_mapping", event)
                        category, reason = "unknown", "target_tid_missing_from_lifecycle_snapshot"
                    else:
                        category, reason = "direct_process", "target_app_pid_and_lifecycle_snapshot"
                elif process.get("is_system_service") is True or process.get("process_kind") == "system_service":
                    name = (event.get("candidate_name") or "").casefold()
                    if any(word in name for word in ("display", "present", "hitch")):
                        category, reason = "display_only", "system_display_event_not_app_attributed"
                    else:
                        _issue(self._issues, "missing_correlation_evidence", event)
                        category, reason = "unknown", "system_render_event_requires_object_correlation"
                else:
                    category, reason = "unknown", "non_target_process"
        attribution = {"category": category, "reason": reason,
                       "target_app_id": self.target.get("app_id"), "target_pid": self.target.get("pid"),
                       "mapping_basis": "reviewed_source_domain_then_raw_threadmap_plus_host_time_process_snapshots",
                       "source_domain": domain,
                       "correlation_status": "verified" if category == "correlated_render_object" else "not_proven"}
        event["attribution"] = attribution
        self._counts[category] += 1
        return attribution

    def finish(self, *, decoder=None):
        issues = {name: value for name, value in self._issues.items() if value["count"]}
        blockers = ["frame_event_semantics_unverified", "app_attribution_not_verified_for_frame_pipeline",
                    "native_clock_identity_and_timebase_unverified"]
        if not self._input_complete:
            blockers.append("input_trace_incomplete")
        if issues:
            blockers.append("quality_issues_require_review")
        return {"app_metrics_eligible": False,
                "source_domain_policy": self.source_domains.summary(),
                "app_fps": {"status": "not_proven", "value": None},
                "frame_time": {"status": "not_proven", "value": None},
                "jank": {"status": "not_proven", "value": None},
                "blocking_reasons": blockers, "attribution_counts": self._counts,
                "quality": {"issue_counts": {name: row["count"] for name, row in self._issues.items()},
                            "issues": issues, "original_event_order_retained": True,
                            "decoder": decoder}}


class SyntheticRuleMetrics:
    """Event cadence for explicit synthetic-only rules; never display FPS or App FPS."""

    def __init__(self, rules, timebase, *, execution, limits=None):
        if execution != "synthetic":
            raise ValueError("Verified event cadence is restricted to synthetic fixtures")
        self.limits = limits or AttributionLimits()
        if not isinstance(rules, list) or len(rules) > self.limits.synthetic_rules:
            raise ValueError("Invalid synthetic rules")
        self.timebase = timebase
        self._rules = {}
        for rule in rules:
            if not isinstance(rule, dict) or rule.get("verified") is not True \
                    or rule.get("stage") not in ("submit", "present"):
                raise ValueError("Synthetic rule needs verified submit/present stage")
            debugid = int(rule["debugid_hex"], 16)
            functions = rule.get("function_qualifiers", [0])
            if not isinstance(functions, list) or not functions \
                    or any(type(value) is not int or not 0 <= value <= 3 for value in functions):
                raise ValueError("Invalid synthetic function qualifiers")
            expected = rule.get("expected_interval_ticks")
            if expected is not None and (type(expected) is not int or expected <= 0):
                raise ValueError("Invalid expected interval")
            if debugid in self._rules:
                raise ValueError("Duplicate synthetic debugid rule")
            self._rules[debugid] = {"rule": rule, "functions": set(functions), "count": 0,
                                    "first": None, "last": None, "previous": None,
                                    "min_interval": None, "max_interval": None,
                                    "duplicate_intervals": 0, "missing_intervals": 0,
                                    "non_monotonic_intervals": 0}

    def observe(self, event):
        state = self._rules.get(event["debugid"])
        if state is None or event["function_qualifier"] not in state["functions"]:
            return
        ticks = event["native_ticks"]
        state["count"] += 1
        if state["first"] is None:
            state["first"] = ticks
        previous = state["previous"]
        if previous is not None:
            interval = ticks - previous
            state["min_interval"] = interval if state["min_interval"] is None \
                else min(state["min_interval"], interval)
            state["max_interval"] = interval if state["max_interval"] is None \
                else max(state["max_interval"], interval)
            if interval == 0:
                state["duplicate_intervals"] += 1
            if interval < 0:
                state["non_monotonic_intervals"] += 1
            expected = state["rule"].get("expected_interval_ticks")
            if expected is not None and interval * 2 > expected * 3:
                state["missing_intervals"] += 1
        state["previous"] = ticks
        state["last"] = ticks

    def finish(self):
        result = []
        for state in self._rules.values():
            rule, count = state["rule"], state["count"]
            duration = state["last"] - state["first"] if count > 1 else 0
            rate = None
            if count > 1 and duration > 0 and self.timebase is not None:
                numer, denom = self.timebase
                numerator = (count - 1) * 1_000_000_000 * denom
                denominator = duration * numer
                quotient, remainder = divmod(numerator, denominator)
                rate = {"status": "exact_integer" if remainder == 0 else "exact_rational",
                        "value": quotient if remainder == 0 else None,
                        "rational": {"numerator": numerator, "denominator": denominator}}
            result.append({"debugid_hex": rule["debugid_hex"], "stage": rule["stage"],
                           "metric_name": rule["stage"] + "_event_rate_hz",
                           "scope": "synthetic_event_stream_not_app_or_display",
                           "status": "synthetic_fixture_only", "event_count": count,
                           "function_qualifiers_counted": sorted(state["functions"]),
                           "first_ticks": state["first"], "last_ticks": state["last"],
                           "duration_ticks": duration, "event_rate_hz": rate,
                           "interval_ticks": {"minimum": state["min_interval"],
                                              "maximum": state["max_interval"]},
                           "max_interval_native_time": ticks_to_nanoseconds(state["max_interval"], self.timebase)
                               if state["max_interval"] is not None else None,
                           "duplicate_intervals": state["duplicate_intervals"],
                           "missing_intervals_using_1_5x_expected": state["missing_intervals"],
                           "non_monotonic_intervals": state["non_monotonic_intervals"],
                           "display_fps": "not_proven", "app_attribution": "not_proven"})
        return result
