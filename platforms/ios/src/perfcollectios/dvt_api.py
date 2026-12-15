"""Production SDK paths: version-gated Windows USB legacy DVT or owned userspace RSD.

No automatic pairing, DDI mount, daemon startup, app launch, escalation or settings.
SDK objects are created exclusively inside one bounded worker per operation/batch.
"""
import asyncio
from datetime import datetime, timezone
import importlib
import json
import platform
import re
import sys
import time
from types import SimpleNamespace

from .dtx_budget import BudgetState, install_dtx_budget, configure_dtx_capacity
from .capacity import capacity
from .pmd_api import PmdSDK, validate_selected_lockdown
from .projection import device_info
from .transport import TransportError
from .timeouts import bounded_cleanup, host_gate
from .sdk_contract import verify_sources
from .rsd_route import LEGACY_USB_ROUTES, IOS27_DDI_HINT, version_route, validate_rsd, load_owned_rsd, load_borrowed_usb_rsd, require_dvt_service
from .remote_pairing import CONNECTION_TYPE, load_remote_pairing_owner, open_remote_pairing_rsd
from .failure_evidence import exception_evidence
from .sysmon_profiles import validate_profile, schema_names, standard_tap_schema, STANDARD_PROFILES, PACED_PROFILES
from .native_packets import NativePackets, install_packet_hook, iter_packet_rows


async def open_continuous_dvt(sdk, *, serial, call, resources, set_stage, connection_type="USB",
                              remote_pairing_endpoint=None, validate_lockdown=None):
    """Open the exact paired route with the worker's bounds and cleanup stack.

    The worker must verify the SDK source contract before calling and close
    registered resources in reverse order, including after an incomplete open.
    """
    if connection_type == CONNECTION_TYPE:
        provider, _, services, route = await open_remote_pairing_rsd(
            sdk, serial=serial, endpoint=remote_pairing_endpoint, call=call,
            resources=resources, set_stage=set_stage)
        set_stage("rsd_service")
        require_dvt_service(services)
        client = None
    elif connection_type in ("USB", "Network") and remote_pairing_endpoint is None:
        provider, client, route = await _open_usbmux_dvt_provider(sdk, serial=serial, call=call,
            resources=resources, set_stage=set_stage, connection_type=connection_type, validate_lockdown=validate_lockdown)
    else:
        raise TransportError("protocol_error", "Connection type and endpoint do not select one iOS route")
    set_stage("dvt_open")
    dvt = sdk.dvt(provider)
    resources.append(("dvt", dvt.close))
    await call(_connect_versioned_dvt(dvt,route), "dvt_open")
    return dvt, client, route


async def _open_usbmux_dvt_provider(sdk, *, serial, call, resources, set_stage, connection_type, validate_lockdown=None):
    if not isinstance(serial, str) or not serial.strip() or len(serial) > 1024:
        raise TransportError("protocol_error", "An explicit device UDID is required")
    stage = connection_type.lower() + "_connect"
    set_stage(stage)
    client = await call(sdk.connect(serial=serial, connection_type=connection_type,
                                   autopair=False, pair_timeout=0), stage)
    resources.append(("lockdown", client.close))
    set_stage(connection_type.lower() + "_identity")
    validate_selected_lockdown(client, serial, connection_type)
    if validate_lockdown is not None:
        validate_lockdown(client)
    set_stage("version_route")
    route = version_route(client.all_values, connection_type=connection_type)
    _validate_expanded_usb_mux(client, route)
    if route["route"] != "windows_usb_ios15":
        set_stage("developer_mode")
        if await call(client.get_developer_mode_status(), "developer_mode") is not True:
            raise TransportError("permission_denied", "Developer mode is not enabled")
    provider = client
    if route["route"] not in LEGACY_USB_ROUTES:
        set_stage("rsd_open")
        owner = _versioned_rsd_owner(sdk, client, route, connection_type)
        resources.append(("rsd", owner.aclose))
        provider = await call(owner.aopen(), "rsd_open")
        set_stage("rsd_identity")
        _validate_versioned_rsd(provider, owner, client, route, connection_type)
    return provider, client, route


def _validate_expanded_usb_mux(client, route):
    if route["route"] == "windows_usb_ios15" or client.all_values.get("DeviceClass") == "iPad":
        if getattr(client.service.mux_device, "serial", None) != client.udid:
            raise TransportError("device_unavailable", "USB mux serial differs from the selected device")


def _versioned_rsd_owner(sdk, client, route, connection_type):
    if route["route"] == "windows_usb_rsd_tunneld" or route["version_group"] == "27.x_coredevice_usb_experimental":
        if getattr(client.service.mux_device, "serial", None) != client.udid:
            raise TransportError("device_unavailable", "USB mux serial differs from the selected device")
    if route["route"] == "windows_usb_rsd_tunneld":
        return sdk.borrowed_usb_rsd_owner(client.udid)
    return sdk.rsd_owner(client) if connection_type == "USB" else sdk.rsd_owner(client, connection_type=connection_type)


def _validate_versioned_rsd(provider, owner, client, route, connection_type):
    if route["route"] == "windows_usb_rsd_tunneld":
        interface = getattr(owner, "usb_interface_index", None)
        if interface is None:
            raise TransportError("service_unavailable", "USB tunneld interface was not verified")
        return validate_rsd(provider, client.udid, client.all_values, usb_interface_index=interface)
    return validate_rsd(provider, client.udid, client.all_values, connection_type=connection_type)


async def _connect_versioned_dvt(dvt, route):
    try:
        await dvt.connect()
    except Exception as exc:
        from pymobiledevice3.exceptions import DeveloperDiskImageNotFoundError, InvalidServiceError, NotMountedError
        if route["route"] in LEGACY_USB_ROUTES and isinstance(
                exc, (InvalidServiceError, NotMountedError, DeveloperDiskImageNotFoundError)):
            raise TransportError("service_unavailable", "USB DVT developer service is unavailable",
                evidence={"phase": "dvt_open", "legacy_service_missing": True}) from exc
        if (route.get("version_group") == "27.x_coredevice_usb_experimental" and
                any(cls.__name__ in ("InvalidServiceError", "NotMountedError", "DeveloperDiskImageNotFoundError")
                    for cls in type(exc).__mro__)):
            raise TransportError("service_unavailable", IOS27_DDI_HINT,
                evidence={"phase": "dvt_open", "sdk_error_type": type(exc).__name__}) from exc
        raise


def device_gate(values):
    version = values.get("ProductVersion")
    if values.get("DeviceClass") != "iPhone" or not isinstance(version, str) or not re.fullmatch(r"16\.\d+(?:\.\d+)?", version):
        raise TransportError("unsupported_version", "Production route is iPhone iOS 16.x USB only; iOS 17+ RSD and other routes are not enabled")


def owned_dvt_class(base, connection_class):
    """Own service connections even if TLS/DTX setup fails before base._dtx is set."""
    class OwnedDvt(base):
        def __init__(self, *args, **kwargs):
            self._owned_services = []
            super().__init__(*args, **kwargs)

        async def _open_dtx_connection(self, service_name, *, strip_ssl=False):
            if strip_ssl:
                raise TransportError("unsupported_version", "Legacy SSL stripping is not enabled")
            lockdown = self.lockdown
            attributes = await lockdown.get_service_connection_attributes(service_name, False)
            service = await lockdown.create_service_connection(attributes["Port"])
            self._owned_services.append(service)
            if attributes.get("EnableServiceSSL", False):
                await service._ensure_started()
                with lockdown.ssl_file() as certificate:
                    await service.ssl_start(str(certificate))
            reader, writer = await service._ensure_started()
            return connection_class(reader, writer)

        async def close(self):
            errors = []
            try:
                await super().close()
            except BaseException as exc:
                errors.append(type(exc).__name__)
            finally:
                services, self._owned_services = self._owned_services, []
                for service in services:
                    try:
                        await service.close()
                    except BaseException as exc:
                        errors.append(type(exc).__name__)
            if errors:
                raise TransportError("cleanup_failed", "Owned DVT service close failed: " + ",".join(errors))
    return OwnedDvt


class PmdDvtSDK(PmdSDK):
    def prepare_network(self):
        self.network_contract=verify_sources(manifest_name="sdk_contract_network_11_32_0.json")
        from .network_source import _default_factory
        self.network_factory=_default_factory
    def prepare_graphics(self):
        # Verify the optional source before USB/service I/O. All monkeypatches
        # remain inside this isolated worker; DVT still owns channel lifetime.
        self.graphics_contract=verify_sources(manifest_name="sdk_contract_graphics_11_32_0.json")
        module=importlib.import_module("pymobiledevice3.services.dvt.instruments.graphics")
        original=module.GraphicsService.__init__; queue_type=self.dtx_bindings.bounded_queue_cls
        def bounded_init(service,ctx):
            original(service,ctx)
            service.events=queue_type(maxsize=8)
            service.events.owner_channel=ctx.get("channel")
        module.GraphicsService.__init__=bounded_init
        self.graphics_factory=module.Graphics
    def configure_capacity(self, profile):
        self.budget.capacity = capacity(profile)
        configure_dtx_capacity(self.dtx_bindings,self.budget)

    def bind_native_packets(self, service, recorder):
        mutable_array = getattr(self,"mutable_array_class",None)
        if mutable_array is not None:
            recorder.sequence_types = (list,tuple,mutable_array)
        service._perfcollect_native_packets = recorder

    def iter_native_rows(self, tap, recorder):
        return iter_packet_rows(tap, recorder)

    async def standard_sysmon(self, dvt, interval_ms):
        # Exactly the factory used by the pinned SDK CLI; no CLI process/fallback.
        return await self.sysmon.create(dvt, interval=interval_ms)

    def rsd_owner(self, client, *, connection_type="USB"):
        return load_owned_rsd(client, self.budget, connection_type=connection_type)

    def borrowed_usb_rsd_owner(self, serial):
        return load_borrowed_usb_rsd(serial, self.budget)

    def remote_pairing_owner(self, serial, endpoint):
        return load_remote_pairing_owner(serial, endpoint, self.budget)

    def __init__(self):
        host_gate(platform.system(), sys.getwindowsversion().build if hasattr(sys, "getwindowsversion") else None)
        super().__init__()
        try:
            self.source_contract = verify_sources()
            modules = {key: importlib.import_module("pymobiledevice3.dtx." + key) for key in
                       ("fragment", "channel", "connection", "fragmenter", "structs")}
            modules["reader"] = importlib.import_module("pymobiledevice3.dtx._reader")
            modules["tap"] = importlib.import_module("pymobiledevice3.services.dvt.instruments.tap")
            modules["queue_cls"] = importlib.import_module("pymobiledevice3.dtx").DTXQueue
            self.dvt = importlib.import_module("pymobiledevice3.services.dvt.instruments.dvt_provider").DvtProvider
            self.device_info = importlib.import_module("pymobiledevice3.services.dvt.instruments.device_info").DeviceInfo
            self.process_control = importlib.import_module("pymobiledevice3.services.dvt.instruments.process_control").ProcessControl
            self.sysmon = importlib.import_module("pymobiledevice3.services.dvt.instruments.sysmontap").Sysmontap
            self.mutable_array_class = importlib.import_module("pymobiledevice3.dtx.ns_types").NSMutableArray
            if not issubclass(self.mutable_array_class,list):
                raise TransportError("unsupported_version", "Pinned NSMutableArray is not a list subclass")
            self.budget = BudgetState()
            self.dtx_bindings = SimpleNamespace(**modules)
            install_dtx_budget(self.dtx_bindings, self.budget)
            install_packet_hook(modules["tap"])
            self.dvt = owned_dvt_class(self.dvt, modules["connection"].DTXConnection)
        except (ImportError, AttributeError) as exc:
            raise TransportError("unsupported_version", "Pinned DVT API/guard hooks missing; no device opened") from exc


def _config(request):
    if type(request.get("native_cpu_probe", False)) is not bool:
        raise TransportError("protocol_error", "native_cpu_probe must be bool")
    from .target_capabilities import TARGET_POLICIES
    if request.get("target_policy", "debuggable_memory") not in TARGET_POLICIES:
        raise TransportError("protocol_error", "Unknown target policy")
    if request.get("connection_type", "USB") != "USB":
        raise TransportError("unsupported_version", "Only USB input is enabled; versioned RSD runs over that USB, not Network; no fallback")
    interval, size = request.get("interval_ms", 1000), request.get("batch_size", 1)
    if type(interval) is not int or not 100 <= interval <= 60000 or type(size) is not int or not 1 <= size <= 10:
        raise TransportError("protocol_error", "DVT interval/batch request out of bounds")
    try:
        validate_profile(request.get("sysmon_profile", "minimal"), batch_size=size,
                         native_cpu_probe=request.get("native_cpu_probe", False))
    except ValueError as exc:
        raise TransportError("protocol_error", str(exc)) from exc
    serial, app = request.get("device_id"), request.get("app_id")
    if not isinstance(serial, str) or not serial.strip() or len(serial) > 1024:
        raise TransportError("protocol_error", "Explicit device ID required")
    if app is not None and (not isinstance(app, str) or not app.strip() or len(app) > 1024):
        raise TransportError("protocol_error", "Invalid bundle identifier")
    if request["operation"] == "dvt_sample" and app is None:
        raise TransportError("target_disappeared", "Explicit bundle identifier required for memory sample")
    return interval, size, serial, app


async def perform_dvt_operation(request, sdk, *, stream=None):
    if request.get("operation") not in ("dvt_preflight", "dvt_sample", "dvt_graphics"):
        raise TransportError("protocol_error", "Unknown DVT operation")
    interval, size, serial, app = _config(request)
    target_policy = request.get("target_policy", "debuggable_memory")
    sysmon_profile = request.get("sysmon_profile", "minimal")
    from .timeouts import Stages
    stages = Stages(request)
    budget = sdk.budget
    limits = capacity(sysmon_profile)
    budget.capacity = limits
    if hasattr(sdk,"configure_capacity"): sdk.configure_capacity(sysmon_profile)
    client = dvt = info = control = tap_service = rsd_owner = None
    cleanup = []
    tap_start_attempted = False
    primary_error = None
    result = None
    tap_config = None
    native_packets = stream.recorder if stream is not None else NativePackets(sysmon_profile)
    async def guarded(awaitable):
        if hasattr(stream,"guard_source"): awaitable=stream.guard_source(awaitable)
        if stream is not None and stream.deadline is not None:
            async with asyncio.timeout(max(0,stream.deadline-time.monotonic())):
                return await stages.run(budget.guard(awaitable))
        return await stages.run(budget.guard(awaitable))
    try:
        client = await guarded(sdk.connect(serial=serial, connection_type="USB", autopair=False, pair_timeout=0))
        if client.udid != serial or getattr(getattr(client.service, "mux_device", None), "connection_type", None) != "USB":
            raise TransportError("device_unavailable", "Connected USB identity differs from selected target")
        if client.paired is not True:
            raise TransportError("unauthorized", "Existing trusted pairing required; no pairing attempted")
        route = version_route(client.all_values, request.get("route_policy", "ios16"))
        _validate_expanded_usb_mux(client, route)
        developer_mode_required = route["route"] != "windows_usb_ios15"
        if developer_mode_required and await guarded(client.get_developer_mode_status()) is not True:
            raise TransportError("permission_denied", "Developer Mode must already be enabled; no settings changed",
                                 evidence={"gate":"developer_mode", "observed":False, "settings_changed":False})
        device = device_info(serial, client.all_values, "USB")
        service_provider = client
        rsd_evidence = None
        if route["route"] not in LEGACY_USB_ROUTES:
            stages.enter("rsd")
            rsd_owner = _versioned_rsd_owner(sdk, client, route, "USB")
            service_provider = await guarded(rsd_owner.aopen())
            rsd_evidence = _validate_versioned_rsd(service_provider, rsd_owner, client, route, "USB")
            rsd_evidence["dependencies"] = getattr(rsd_owner, "dependencies", {"reason": "synthetic or unreported dependency metadata"})
        stages.enter("dvt")
        dvt = sdk.dvt(service_provider)
        await guarded(_connect_versioned_dvt(dvt,route))  # Existing DDI/DVT service only; no mount/download.
        if request["operation"]=="dvt_graphics":
            if stream is None: raise TransportError("protocol_error","Graphics requires controlled stream session")
            result=await budget.guard(stream.run_graphics(dvt))
            result["cleanup"]=cleanup
            return result
        info, control = sdk.device_info(dvt), sdk.process_control(dvt)
        await guarded(info.connect())
        await guarded(control.connect())
        attributes = schema_names(list(await guarded(info.sysmon_process_attributes())), "process")
        if not {"pid", "physFootprint"} <= set(attributes):
            raise TransportError("source_semantics_unknown", "Device does not report pid and physFootprint attributes",
                evidence={"gate":"sysmon_schema", "advertised_process_attributes":attributes,
                          "required":["pid","physFootprint"], "missing":sorted({"pid","physFootprint"}-set(attributes))})
        selected = [a for a in ("pid", "physFootprint", "uniqueID", "startAbsTime") if a in attributes]
        if sysmon_profile in STANDARD_PROFILES: selected = list(attributes)
        cpu_probe = request.get("native_cpu_probe", False) and "cpuUsage" in attributes
        if cpu_probe: selected.append("cpuUsage")
        pid = None
        async def bound_pid():
            value = await guarded(control.process_identifier_for_bundle_identifier(app))
            if type(value) is not int or value <= 0:
                raise TransportError("target_disappeared", "Selected bundle has no running process; app will not be launched")
            return value
        target_permissions = {"debuggable": None, "status": "not_checked_no_target"}
        if app is not None:
            pid = await bound_pid()
        if app is not None and target_policy == "sysmon_observe":
            target_permissions = {"debuggable": None, "status": "not_required_for_sysmon_request",
                                  "source": "no_debuggability_query", "entitlements_inspected": False,
                                  "authorization": "remote service decides; visibility requires actual native row"}
        if app is not None and target_policy == "debuggable_memory":
            debuggable = await guarded(control.is_debuggable(pid))
            target_permissions = {"debuggable": debuggable if type(debuggable) is bool else None,
                                  "status": "passed" if debuggable is True else "blocked",
                                  "source": "ProcessControl.is_debuggable", "entitlements_inspected": False}
            if debuggable is not True:
                from .target_capabilities import attribution
                raise TransportError("permission_denied", "Current memory provider requires is_debuggable=True; store-host sysmon visibility is unverified",
                    evidence={"phase": "target_permission", "device_id": serial, "app_id": app,
                              "process_id": pid, "target_permissions": target_permissions,
                              "target_attribution": attribution(app), "performance_available": False,
                              "reason": "Provider policy gate; no sysmon sample attempted, not proof that every device sysmon field is inaccessible"})
        readiness = {"device": device, **route, "rsd": rsd_evidence, "developer_mode": True if developer_mode_required else None,
                     "sysmon_profile":sysmon_profile,
                     "sysmon_construction":"Sysmontap.create: full advertised process/system schema" if sysmon_profile in STANDARD_PROFILES else "Sysmontap constructor: selected process schema and empty system schema",
                     "target_policy": target_policy, "metric_visibility": "not_tested_until_native_sample",
                     "dvt_service_opened": True, "ddi": "existing service opened; no image mounted/downloaded",
                     "process_attributes": selected, "app_id": app, "process_id": pid,
                     "advertised_process_attributes":attributes,
                     "native_cpu_candidate":{"requested":request.get("native_cpu_probe", False),
                         "advertised":"cpuUsage" in attributes, "normalized_metric":False,
                         "reason":"Native evidence only; device values/window/WeChat availability require first-test validation"},
                     "target_preflight": "passed_snapshot" if app is not None else "pending_app_selection",
                     "target_permissions": target_permissions,
                     "target_instance": "not established until native sysmon observation",
                     "real_device_validation": "unverified; successful preflight is not accuracy/stability acceptance"}
        from .target_capabilities import attribution
        readiness["target_attribution"] = attribution(app)
        readiness["profile_capacity"] = limits.describe()
        if request["operation"] == "dvt_preflight":
            result = {"readiness": readiness, "cleanup": cleanup}
            return result
        stages.enter("tap_start")
        if sysmon_profile in STANDARD_PROFILES:
            tap = await guarded(sdk.standard_sysmon(dvt, interval))
            if sysmon_profile in PACED_PROFILES:
                # Explicit single-variable comparison, never an automatic retry.
                # Verify the untouched factory before changing only output rate.
                standard_tap_schema(tap, attributes, interval)
                tap._config = {**tap._config, "ur":interval}
        else:
            tap = sdk.sysmon(dvt, process_attributes=selected, system_attributes=[], interval_ms=interval)
            # Apply the upstream output-rate correction to the production
            # minimal path too; sdk_standard remains the explicit baseline.
            standard_tap_schema(tap, selected, interval)
            if tap._config["sysAttrs"]:
                raise TransportError("protocol_error", "Minimal sysmon unexpectedly enables system attributes")
            tap._config = {**tap._config, "ur":interval}
            standard_tap_schema(tap, selected, interval, update_rate_ms=interval)
        # Plain configuration built by the pinned SDK, not native wire/acceptance evidence.
        tap_config = getattr(tap, "_config", None)
        if sysmon_profile in STANDARD_PROFILES:
            selected, system_attributes = standard_tap_schema(tap, attributes, interval,
                update_rate_ms=interval if sysmon_profile in PACED_PROFILES else 1)
            readiness["system_attributes"] = system_attributes
        else:
            readiness["system_attributes"] = []
        readiness["process_attributes"] = selected
        readiness["tap_config"] = tap_config
        # Pre-acquire the known channel: cleanup can stop it without opening/reconnecting a channel.
        tap_service = await guarded(tap._service_ref())
        packet_stream = hasattr(sdk, "bind_native_packets") and hasattr(sdk,"iter_native_rows")
        if packet_stream: sdk.bind_native_packets(tap_service, native_packets)
        tap_start_attempted = True
        await guarded(tap.__aenter__())  # Start + consume SDK's first acknowledgment.
        if hasattr(stream,"bind_network_target"): stream.bind_network_target(pid,readiness,bound_pid)
        if stream is not None: stream.start_acquisition()
        if hasattr(stream,"start_sources"): await stream.start_sources(dvt)
        iterator = sdk.iter_native_rows(tap,native_packets) if packet_stream else tap.__aiter__()
        observations = []
        warmup_observations = []
        non_null_values = 0
        inspected = 0
        stages.enter("first_sample")
        native_packets.phase = "first_sample"
        stream_points=0
        while (stream_points if stream is not None else len(observations)) < (stream.max_points if stream is not None else size):
            native = await guarded(anext(iterator))
            if not packet_stream: native_packets.record("native_item",native)
            observed_ns = time.monotonic_ns()
            inspected += 1
            if inspected > 64:
                raise TransportError("budget_exceeded", "More than 64 native rows without filling requested batch")
            if not isinstance(native, dict):
                raise TransportError("protocol_error", "sysmontap row is not a mapping")
            if "Processes" not in native:
                continue  # Not a process sample; not counted or fabricated as zero memory.
            processes = native["Processes"]
            if not isinstance(processes, dict):
                raise TransportError("protocol_error", "Native Processes is not a mapping")
            if await bound_pid() != pid:
                raise TransportError("target_disappeared", "Bundle→PID mapping changed during batch; new session required")
            # JSON makes integer map keys strings; reject ambiguity instead of choosing one.
            matches = [v for k, v in processes.items() if k == pid or k == str(pid)]
            # Observed Type=5 process telemetry can explicitly report lifecycle
            # removals. A stale bundle lookup must not override that evidence.
            # This identifies source-reported termination, not its OS cause.
            dead=native.get("DeadProcesses")
            if type(native.get("Type")) is int and native["Type"]==5 and dead is not None:
                if not isinstance(dead,list) or any(type(value) is not int or value<=0 for value in dead):
                    raise TransportError("protocol_error","Malformed native DeadProcesses lifecycle list")
                if pid in dead:
                    evidence={"gate":"target_process_lifecycle","bound_pid":pid,"binding_recheck":"same_pid",
                        "native_event_type":5,"lifecycle_field":"DeadProcesses","lifecycle_status":"source_reported_dead",
                        "native_process_entries":len(processes),"target_present":bool(matches),
                        "authorization":"unconfirmed","termination_cause":"unknown"}
                    if matches:
                        raise TransportError("protocol_error","Native target appears in both Processes and DeadProcesses",evidence=evidence)
                    raise TransportError("target_disappeared","Native Type=5 DeadProcesses reports bound PID ended; new session required",evidence=evidence)
            if not matches:
                # The binding was just rechecked above. An omitted telemetry
                # row does not prove process exit or a remote permission denial.
                raise TransportError("source_semantics_unknown", "Bound PID still resolves but is absent from native Processes; visibility cause unknown",
                    evidence={"gate":"target_row_visibility", "bound_pid":pid,
                              "binding_recheck":"same_pid", "native_process_entries":len(processes),
                              "authorization":"unconfirmed"})
            if len(matches) != 1:
                raise TransportError("protocol_error", "Ambiguous integer/string PID keys in native Processes",
                    evidence={"gate":"target_row_identity", "bound_pid":pid, "matching_keys":len(matches)})
            values = matches[0]
            if not isinstance(values, (list, tuple)) or len(values) != len(selected):
                raise TransportError("protocol_error", "Native process attribute array does not match requested schema")
            decoded = dict(zip(selected, values))
            if type(decoded.get("pid")) is not int or decoded["pid"] != pid:
                raise TransportError("protocol_error", "Native PID does not agree with bundle binding")
            value = decoded.get("physFootprint")
            if value is not None and (type(value) is not int or value < 0):
                raise TransportError("protocol_error", "physFootprint is not an integer byte count")
            if cpu_probe and not warmup_observations:
                warmup_observations.append({"host_observed_monotonic_ns":observed_ns, "row":native,
                    "reason":"First CPU snapshot uninitialized according to fixed SDK CLI; retained, not published"})
                try:
                    warmup_size = len(json.dumps(warmup_observations, allow_nan=False).encode("utf-8"))
                except (ValueError, TypeError, UnicodeError) as exc:
                    raise TransportError("protocol_error", "CPU warmup native row is not strict JSON-compatible") from exc
                if warmup_size > 512*1024:
                    raise TransportError("budget_exceeded", "CPU warmup evidence exceeds native budget")
                continue
            if value is not None:
                non_null_values += 1
            if stream is not None:
                if not await stream.publish(readiness,pid,selected,native,observed_ns):
                    continue
                stream_points+=1
                inspected=0  # finite rows between durable progress; session recorder remains bounded
                stages.enter("next_sample")
                native_packets.phase="next_sample"
                continue
            stages.enter("next_sample")
            native_packets.phase = "next_sample"
            observations.append({"host_observed_monotonic_ns": observed_ns, "row": native})
            # Check the complete retained native evidence; never clip other PIDs/raw values to fit.
            try:
                raw_size = len(json.dumps([native_packets.snapshot(), warmup_observations, observations], ensure_ascii=False, allow_nan=False).encode("utf-8"))
            except (ValueError, TypeError, UnicodeError) as exc:
                raise TransportError("protocol_error", "Native row is not strict JSON-compatible; explicit codec review required") from exc
            if raw_size > limits.native:
                raise TransportError("budget_exceeded", f"Complete native batch evidence exceeds {limits.native} bytes")
        if stream is not None:
            result={"stream_points":stream_points,"cleanup":cleanup}
            return result
        if await bound_pid() != pid:
            raise TransportError("target_disappeared", "Bundle→PID changed at batch boundary")
        envelope = {"format": "perfcollectios-sysmon-envelope-v1", "provenance": sdk.execution,
                    "process_attributes": selected, "binding": {"device_id": serial, "app_id": app, "pid": pid,
                    "method": "ProcessControl.bundle_to_pid_snapshot", "checks": "before, after each native row, batch end",
                    "reason": "Native binding snapshots; no claim of continuous observation between checks"},
                    "observations": observations, "host_received_monotonic_ns": time.monotonic_ns(),
                    "warmup_observations":warmup_observations,
                    "native_packets":native_packets.snapshot(),
                    "host_received_utc": datetime.now(timezone.utc).isoformat(), "readiness": readiness,
                    "cleanup": cleanup,
                    "evidence_kind": "SDK decoded native rows; integer mapping keys JSON-normalized; not wire plist bytes"}
        readiness["metric_visibility"] = "native_target_rows_observed"
        readiness["metric_observation"] = {"key": "memory.phys_footprint_bytes",
                                           "native_rows": len(observations), "non_null_rows": non_null_values}
        result = {"envelope": envelope}
        return result
    except BaseException as exc:
        from .pmd_api import classify_error
        failure_evidence = {"phase": stages.phase, "primary_error": exception_evidence(exc),
                            "dtx": budget.snapshot(), "tap_config": tap_config,
                            "sysmon_profile":sysmon_profile,
                            "native_packets":native_packets.snapshot(),
                            "cause_status": "unconfirmed; queue closure alone does not establish remote authorization failure"}
        if isinstance(exc, Exception) and not isinstance(exc, TransportError) and classify_error(exc) == "permission_denied":
            primary_error = TransportError("permission_denied", "Remote service denied operation; no fallback",
                evidence={**failure_evidence, "target_policy": target_policy, "app_id": app,
                          "remote_error_type": type(exc).__name__, "authorization": "remote_denied"})
            raise primary_error from exc
        if stream is not None and isinstance(exc,(EOFError,StopAsyncIteration)):
            primary_error=TransportError("service_unavailable","Native sysmontap source closed before session limit",
                evidence={**failure_evidence,"termination_category":"source_closed"})
            raise primary_error from exc
        if type(exc).__name__ == "QueueShutDown":
            primary_error = TransportError("service_unavailable", "DTX tap queue closed before requested batch completed; cause unconfirmed",
                                          evidence=failure_evidence)
            raise primary_error from exc
        if isinstance(exc, TransportError):
            exc.evidence = {**failure_evidence, **(exc.evidence or {})}
        else:
            exc.dvt_evidence = failure_evidence
        primary_error = exc
        raise
    finally:
        if hasattr(stream,"close_sources"):
            try:
                await stream.close_sources(primary_error)
                cleanup.append({"action":"combined_sources_close","status":"local_call_returned"})
            except BaseException as exc:
                cleanup.append({"action":"combined_sources_close","status":"failed","error":exception_evidence(exc)})
        for name, action in (("tap_stop", tap_service.stop if tap_start_attempted and tap_service else None),
                             ("process_control_close", control.close if control else None),
                             ("device_info_close", info.close if info else None),
                             ("dvt_close", dvt.close if dvt else None), ("owned_rsd_close", rsd_owner.aclose if rsd_owner else None),
                             ("lockdown_close", client.close if client else None)):
            if action is not None:
                # Fixed SDK close_stream_writer gives wait_closed 1s and then
                # aborts locally. The old .25s wrapper preempted that fallback.
                timeout=2 if name=="owned_rsd_close" else (1.25 if name=="lockdown_close" else .25)
                started=time.monotonic()
                service=getattr(client,"service",None) if name=="lockdown_close" else None
                writer=getattr(service,"writer",None); sock=getattr(service,"socket",None)
                try:
                    await bounded_cleanup(action,timeout)
                    cleanup.append({"action": name, "status": "local_call_returned","timeout_s":timeout,
                                    "elapsed_s":round(time.monotonic()-started,6)})
                except BaseException as exc:
                    fallback=[]
                    # SDK ServiceConnection clears writer/socket references in
                    # finally even when cancelled. Retain owned refs beforehand
                    # so an outer timeout cannot skip local abort/socket close.
                    for resource,method in ((getattr(writer,"transport",None),"abort"),(sock,"close")):
                        if resource is not None:
                            try:
                                getattr(resource,method)(); fallback.append({"action":method,"status":"local_call_returned"})
                            except BaseException as error:
                                fallback.append({"action":method,"status":"failed","error_type":type(error).__name__})
                    cleanup.append({"action": name, "status": "failed", "error_type": type(exc).__name__,
                                    "error": exception_evidence(exc),"timeout_s":timeout,
                                    "elapsed_s":round(time.monotonic()-started,6),"local_fallback":fallback})
        cleanup_failed = any(item["status"] == "failed" for item in cleanup)
        if cleanup_failed and primary_error is None:
            raise TransportError("cleanup_failed", "DVT worker cleanup failed; remote cleanup unknown",
                                 evidence={"cleanup": cleanup, "primary_error_type": None, "cleanup_failed":True,
                                           "dtx":budget.snapshot(), "tap_config":tap_config,
                                           "native_packets":native_packets.snapshot(), "remote_cleanup":"unknown"})
        if primary_error is None and budget.error is not None:
            # A bounded put may expire while stop/close is running. A successful
            # final row must not hide a worker budget failure before return.
            budget.error.evidence = {**(budget.error.evidence or {}),"phase":stages.phase,
                "budget_observed_during_cleanup":True,"dtx":budget.snapshot(),
                "native_packets":native_packets.snapshot(),"tap_config":tap_config,
                "cleanup":cleanup,"remote_cleanup":"unknown"}
            raise budget.error
        if primary_error is not None:
            final_evidence = {"cleanup": cleanup, "cleanup_failed": cleanup_failed,
                              "primary_error_type": (primary_error.evidence or {}).get("primary_error", {}).get(
                                  "exception_type", type(primary_error).__name__) if isinstance(primary_error, TransportError)
                                  else type(primary_error).__name__, "remote_cleanup": "unknown"}
            if isinstance(primary_error, TransportError):
                primary_error.evidence = {**(primary_error.evidence or {}), **final_evidence}
            else:
                primary_error.dvt_evidence = {**getattr(primary_error, "dvt_evidence", {}), **final_evidence}
            if isinstance(primary_error, asyncio.CancelledError):
                primary_error.cleanup_evidence = primary_error.dvt_evidence
        if result is not None and "envelope" in result:
            result["envelope"]["host_received_monotonic_ns"] = time.monotonic_ns()
            result["envelope"]["host_received_utc"] = datetime.now(timezone.utc).isoformat()
