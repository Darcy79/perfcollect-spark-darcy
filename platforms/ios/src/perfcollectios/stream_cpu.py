"""Source-defined process CPU: one core=100; no inferred timebase or calibration."""
from fractions import Fraction
import math
from .transport import TransportError

CPU_KEY="cpu.process_percent_of_core"
SCALE="percent_of_one_core"
COUNTER_DELTA_METHOD="sysmon_process_counter_delta_v1"
COUNTER_KEYS=("process_age_ns","cpu_total_user_ns","cpu_total_system_ns")
COUNTER_MAX_INTERVAL_NS=5_000_000_000


class CpuCounterContinuity:
    """One selected process in one owned Sysmon stream."""

    def __init__(self):
        self.previous=None
        self.clock_ratio=None
        self.matches=0

    def observe(self,cpu,entry,instance,cpu_count,*,missing_snapshots):
        counters=tuple(cpu[key] for key in COUNTER_KEYS)
        tick=cpu['native_window']['end']
        stamp=entry['observed_host_perf_ns']
        usable=(instance and tick is not None and
                all(value is not None for value in counters) and
                type(cpu_count) is int and 0<cpu_count<=4096)
        previous=self.previous
        self.previous=(dict(instance),counters,tick,stamp,cpu_count,entry['native_ref'],
                       cpu['status']=='available') if usable else None
        if not usable or previous is None or previous[0]!=instance or previous[4]!=cpu_count:
            self.clock_ratio=None
            self.matches=0
            return None

        _,old_counters,old_tick,old_stamp,_,old_ref,old_native_available=previous
        age,user,system=(new-old for new,old in zip(counters,old_counters))
        ticks=tick-old_tick
        elapsed=stamp-old_stamp
        if (not 0<age<=COUNTER_MAX_INTERVAL_NS or not 0<elapsed<=COUNTER_MAX_INTERVAL_NS or
                ticks<=0 or min(user,system)<0 or user+system>age*cpu_count or
                not elapsed<=4*age<=16*elapsed):
            self.clock_ratio=None
            self.matches=0
            return None

        if self.clock_ratio is not None:
            ref_age,ref_ticks=self.clock_ratio
            if 100*abs(age*ref_ticks-ref_age*ticks)>2*ref_age*ticks:
                self.clock_ratio=None
                self.matches=0
                return None

        value=100*(user+system)/age
        if not missing_snapshots and cpu['status']=='available':
            # Calibrate on consecutive reported intervals in this connection.
            if abs(value-cpu['native_value'])<=1 and (self.matches==2 or min(value,cpu['native_value'])>=5):
                self.clock_ratio=(age,ticks)
                self.matches=min(self.matches+1,2)
            else:
                self.clock_ratio=None
                self.matches=0
            return None

        if (self.matches<2 or not old_native_available or cpu['native_value'] is not None or
                cpu['native_python_type']!='NoneType' or cpu['status']!='temporarily_unavailable'):
            return None
        return {
            'method':COUNTER_DELTA_METHOD,'percent_of_one_core':value,
            'begin_ref':old_ref,'end_ref':entry['native_ref'],'process_instance':dict(instance),
            'process_age_begin_ns':old_counters[0],'process_age_end_ns':counters[0],
            'window_ns':age,'user_delta_ns':user,'system_delta_ns':system,
            'device_end_begin_ticks':old_tick,'device_end_end_ticks':tick,
        }

def valid_cpu(value):
    try: return type(value) in (int,float) and math.isfinite(value) and value>=0
    except OverflowError: return False

def cpu_observation(decoded,native,*,first_snapshot):
    present="cpuUsage" in decoded; value=decoded.get("cpuUsage")
    if not present: status,reason="unsupported","Native process schema has no cpuUsage"
    elif value is None: status,reason=("warming_up","First native CPU snapshot is uninitialized") if first_snapshot else ("temporarily_unavailable","Native CPU value is null after warmup")
    elif not valid_cpu(value): status,reason="invalid_native_value","Native CPU value is negative, non-finite, or non-numeric"
    elif first_snapshot: status,reason="warming_up","First CPU snapshot is not used, per pinned SDK warmup contract"
    else: status,reason="available","Native percent of one core; accuracy and exact averaging window unverified"
    # Preserve all original values in the independently hashed packet. Never
    # copy arbitrary containers/large strings into the small projection frame.
    scalar=value if value is None or type(value) in (bool,int,float,str) else None
    if type(scalar) is float and not math.isfinite(scalar): scalar={"$type":"nonfinite_float","value":str(scalar)}
    if type(scalar) is str and len(scalar)>256: scalar=None
    if type(scalar) is int and not valid_cpu(scalar) and not -(2**64)<=scalar<2**64: scalar=None
    def counter(key,source=decoded):
        number=source.get(key)
        return number if type(number) is int and 0<=number<2**64 else None
    return {"field":"cpuUsage","native_value":scalar,"status":status,"reason":reason,"scale":SCALE,
        "native_python_type":type(value).__name__,"original_value_storage":"complete_native_packet_reference",
        "cpu_total_user_ns":counter("cpuTotalUser"),"cpu_total_system_ns":counter("cpuTotalSystem"),
        "process_age_ns":counter("procAge"),"native_window":{"clock_domain":"device.mach_absolute_time",
            "start":counter("StartMachAbsTime",native),"end":counter("EndMachAbsTime",native),"unit":"ticks",
            "timebase":None,"cpu_window_equivalence":"unverified"}}

def cpu_metric(observation,*,synthetic,source_version,timing):
    if observation is None:
        observation={"status":"unknown","reason":"Worker predates optional CPU observation; CPU unavailable",
                     "scale":SCALE,"native_value":None,"native_window":None}
    if not isinstance(observation,dict) or observation.get("scale")!=SCALE:
        raise TransportError("protocol_error","Invalid optional CPU observation scale")
    status=observation.get("status"); value=observation.get("native_value")
    availability={"available":"supported","warming_up":"temporarily_unavailable",
        "temporarily_unavailable":"temporarily_unavailable","unsupported":"unsupported",
        "invalid_native_value":"unknown","unknown":"unknown"}.get(status)
    if availability is None or not isinstance(observation.get("reason"),str) or not observation["reason"]:
        raise TransportError("protocol_error","Invalid optional CPU observation status")
    if status=="available" and not valid_cpu(value):
        raise TransportError("protocol_error","Available CPU observation has invalid value")
    present=status=="available"
    return {"value":value if present else None,"display_name":"Process CPU (one core = 100%)","unit":"%","scope":"process",
        "source":"synthetic_fixture" if synthetic else "pymobiledevice3.sysmontap.cpuUsage","source_version":source_version,
        "statistic":"source_interval_average","window":{"value":None,"unit":"s","reason":"Exact native CPU averaging window and timebase unverified"},
        "availability":availability,"semantic_status":"synthetic_only" if synthetic else "source_defined_unverified",
        "quality":("synthetic" if synthetic else "unverified") if present else "missing","reason":observation["reason"],
        "sampling":timing,"scale":SCALE,"native_observation":observation}


def _mach_window(start, end):
    return type(start) is int and type(end) is int and 0 <= start < end < 2**64


def _window_overlap(start, end, proc_start, proc_end):
    return min(end, proc_end) - max(start, proc_start)


def _qualified_overlap(system, process):
    start, end = system
    proc_start, proc_end = process
    return 2*_window_overlap(start, end, proc_start, proc_end) >= max(end-start, proc_end-proc_start)


def _row_window(row):
    start, end = row.get("StartMachAbsTime"), row.get("EndMachAbsTime")
    return (start, end) if _mach_window(start, end) else (None, None)


def system_cpu_metric(row, process_window, last_end, *, first_window=False, missing_reason=None):
    """Normalize aggregate single-core loads only with corroborating per-core data."""
    metric = {"value": None, "display_name": "Device CPU utilization", "unit": "%", "scope": "device",
              "source": "pymobiledevice3.sysmontap.SystemCPUUsage.CPU_TotalLoad",
              "source_version": "pymobiledevice3/11.32.0", "statistic": "source_interval_average",
              "availability": "temporarily_unavailable", "semantic_status": "source_defined_unverified",
              "quality": "missing"}

    def missing(reason):
        return {**metric, "reason": reason}

    if row is None:
        return missing(missing_reason or "No system CPU window paired in the recent Sysmon data")
    start, end = row.get("StartMachAbsTime"), row.get("EndMachAbsTime")
    if first_window:
        if _mach_window(start, end):
            metric["native_window"] = {"clock_domain": "device.mach_absolute_time", "start": start,
                                       "end": end, "unit": "ticks", "timebase": None}
        return missing("First system CPU window is warm-up")
    if not _mach_window(start, end):
        return missing("Invalid system CPU native window")
    if last_end is not None and start < last_end:
        return missing("System CPU window repeats or overlaps a previous window")
    if process_window is not None:
        proc_start, proc_end = process_window["start"], process_window["end"]
        if not _mach_window(proc_start, proc_end):
            return missing("No valid process window to align with system CPU")
        if not _qualified_overlap((start, end), (proc_start, proc_end)):
            return missing("System CPU window does not sufficiently overlap the current process window")
    metric["native_window"] = {"clock_domain": "device.mach_absolute_time", "start": start,
                               "end": end, "unit": "ticks", "timebase": None}
    count = row.get("CPUCount")
    cores = row.get("PerCPUUsage")
    usage = row.get("SystemCPUUsage")
    if (type(count) is not int or not 1 <= count <= 4096 or not isinstance(cores, list)
            or len(cores) != count or not isinstance(usage, dict)):
        return missing("System CPU load lacks a complete advertised per-core breakdown")
    total = usage.get("CPU_TotalLoad")
    loads = [core.get("CPU_TotalLoad") if isinstance(core, dict) else None for core in cores]
    if not valid_cpu(total) or total > 100*count or any(not valid_cpu(load) or load > 100 for load in loads):
        return missing("System CPU aggregate or per-core load is outside its native range")
    if not math.isclose(total, math.fsum(loads), rel_tol=0, abs_tol=.01):
        return missing("System CPU aggregate disagrees with the sum of per-core loads")
    return {**metric, "value": total / count, "availability": "supported", "quality": "unverified",
            "reason": "Native total agrees with the sum of all advertised per-core percentages",
            "native_observation": {"CPU_TotalLoad": total, "CPUCount": count,
                                   "per_cpu_total_load": loads, "formula": "CPU_TotalLoad / CPUCount"}}


class SystemCpuWindows:
    """Match one-use Mach windows from the current and previous Sysmon data packet."""

    def __init__(self, *, wait_ns=2_000_000_000):
        self.target = None
        self.wait_ns = wait_ns
        self.reset()

    def reset(self):
        self.current = {}
        self.recent = {}
        self.warmup = None
        self.warmup_consumed = False
        self.last_end = None
        self.last_process = None
        self.invalid_window = False
        self.waiting = {}
        self.packet_process_windows = []
        self.previous_process_windows = []

    def stage(self, rows, entry, target):
        if self.target != target:
            self.reset()
            self.target = target
        if not any("Processes" in row or "SystemCPUUsage" in row for row in rows):
            return False  # Heartbeats do not count as data packets.
        self.recent = dict(sorted(self.current.items())[-8:])
        self.current = {}
        self.previous_process_windows = self.packet_process_windows
        self.packet_process_windows = [_row_window(row) for row in rows if "Processes" in row]
        self.invalid_window = False
        windows = []
        for index, row in enumerate(rows):
            if "SystemCPUUsage" in row:
                start, end = _row_window(row)
                if start is not None:
                    windows.append(((start, end), index, row))
                else:
                    self.invalid_window = True
        if self.warmup is None and windows:
            self.warmup = min(window for window, _, _ in windows)
        for window, index, row in windows:
            if window == self.warmup and self.warmup_consumed:
                continue
            if self.last_end is not None and window[0] < self.last_end:
                continue
            metric = system_cpu_metric(row, None, None, first_window=window == self.warmup)
            previous = self.current.get(window) or self.recent.get(window)
            ref = entry["native_ref"]
            if previous is None:
                self.current[window] = metric, ref, index, None
                continue
            first, first_ref, first_index, conflict = previous
            if conflict is None and first != metric:
                first = system_cpu_metric(None, None, None,
                    missing_reason="Conflicting system CPU rows for the same Mach window")
                first["native_window"] = metric["native_window"]
                conflict = ref, index
            self.current[window] = first, first_ref, first_index, conflict
        return True

    def _settlement(self, process, pending, metric):
        ref, observed = pending
        return {**metric, "matched_process_ref": ref,
            "matched_process_window": {"clock_domain": "device.mach_absolute_time",
                                       "start": process[0], "end": process[1], "unit": "ticks"},
            "display_timestamp": {"clock_domain": "host.perf_counter", "value": observed, "unit": "ns"}}

    @staticmethod
    def _system_evidence(candidate):
        metric, ref, index, conflict = candidate
        result = {**metric, "native_ref": ref, "native_row_index": index}
        if conflict is not None:
            result["conflicting_native_ref"], result["conflicting_native_row_index"] = conflict
        return result

    def expire(self, now, *, reason=None):
        result = []
        for process, pending in list(self.waiting.items()):
            if reason is not None or now >= pending[1] + self.wait_ns:
                del self.waiting[process]
                metric = system_cpu_metric(None, None, None,
                    missing_reason=reason or "System CPU pairing deadline expired")
                result.append(self._settlement(process, pending, metric))
        return result

    def resolve_waiting(self, observed):
        expired = self.expire(observed)
        waiting, self.waiting = self.waiting, {}
        if not waiting:
            return expired
        # A regressed or unknown process clock cannot establish exclusivity.
        process_clock_invalid = any(not _mach_window(*window) or window[1] <= self.last_process
                                    for window in self.packet_process_windows)
        process_windows = self.previous_process_windows + self.packet_process_windows
        claims = {}
        candidates = self.current if not process_clock_invalid and all(_mach_window(*p) for p in process_windows) else {}
        for window, candidate in candidates.items():
            if self.last_end is not None and window[0] < self.last_end:
                continue
            matching = [process for process in process_windows if _qualified_overlap(window, process)]
            for process in set(matching).intersection(waiting):
                exclusive = len(matching) == 1
                claims.setdefault(process, []).append((window, candidate, exclusive))
        resolutions = expired
        for process, pending in sorted(waiting.items()):
            choices = claims.get(process, ())
            metric = None
            if len(choices) == 1:
                window, candidate, exclusive = choices[0]
                if exclusive and (self.last_end is None or window[0] >= self.last_end):
                    self.current.pop(window, None)
                    self.recent.pop(window, None)
                    self.last_end = window[1]
                    metric = self._system_evidence(candidate)
            if metric is None:
                metric = system_cpu_metric(None, None, None,
                    missing_reason="No unique eligible system CPU window in the next Sysmon data packet")
            resolutions.append(self._settlement(process, pending, metric))
        return resolutions

    def clock_reset_due(self, process_window):
        start, end = process_window["start"], process_window["end"]
        return not _mach_window(start, end) or (self.last_process is not None and end < self.last_process)

    def match(self, process_window, *, process_ref=None, observed_ns=None):
        start, end = process_window["start"], process_window["end"]
        if not _mach_window(start, end):
            self.reset()
            return system_cpu_metric(None, None, None,
                missing_reason="No valid process window to align with system CPU")
        if self.last_process is not None and end < self.last_process:
            self.reset()
            self.last_process = end
            return system_cpu_metric(None, None, None, missing_reason="Process Mach clock regressed")
        if end == self.last_process:
            return system_cpu_metric(None, None, None, missing_reason="Process Mach window repeats")
        self.last_process = end
        best = None
        for window, candidate in (self.recent | self.current).items():
            begin, finish = window
            if self.last_end is not None and begin < self.last_end:
                continue
            overlap = _window_overlap(begin, finish, start, end)
            qualifies = _qualified_overlap(window, (start, end))
            if overlap <= 0 or (window != self.warmup and not qualifies):
                continue
            score = (candidate[0]["value"] is not None,
                     Fraction(overlap, max(finish, end)-min(begin, start)), -abs(finish-end), -finish)
            if best is None or score > best[0]:
                best = score, window, candidate, qualifies
        if best is None:
            if process_ref is not None and observed_ns is not None and len(self.waiting) < 8:
                self.waiting[start, end] = process_ref, observed_ns
                return None
            reason = "Invalid system CPU native window" if self.invalid_window else "No eligible overlapping system CPU window"
            return system_cpu_metric(None, None, None, missing_reason=reason)
        _, window, candidate, qualifies = best
        for candidates in (self.recent, self.current):
            candidates.pop(window, None)
        if window == self.warmup:
            self.warmup_consumed = True
        # A weakly overlapping warm-up point is diagnostic evidence only.
        if qualifies:
            self.last_end = window[1]
        return self._system_evidence(candidate)
