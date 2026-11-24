"""Pinned SDK calls, executed only inside the isolated worker.

No SDK import or device I/O at module import. Fake SDKs exercise the same call path.
Workspace preparation can confirm device network state once on paired USB before app Lookup.
"""
import asyncio
import importlib.metadata
import time

from .transport import TransportError
from .mux_budget import install_mux_budget
from .projection import device_info, prepare_screen

SDK_VERSION = "11.32.0"
MAX_IPC_BYTES = 1024 * 1024
APP_ATTRIBUTES = ("CFBundleIdentifier", "CFBundleDisplayName", "CFBundleName", "CFBundleVersion")
WORKSPACE_APPS_TIMEOUT_S = 10


def classify_error(exc):
    if isinstance(exc, TransportError):
        return exc.code
    if isinstance(exc, (TimeoutError,)):
        return "timeout"
    if isinstance(exc, PermissionError):
        return "permission_denied"
    # Actual pinned SDK exception names; match hierarchy, never guess from message text.
    groups = {
        "unauthorized": {"NotPairedError", "NotTrustedError", "InvalidHostIDError", "PairingError",
                         "PasscodeRequiredError", "PasswordRequiredError", "UserDeniedPairingError"},
        "device_unavailable": {"DeviceNotFoundError", "NoDeviceConnectedError", "ConnectionFailedError",
                               "ConnectionTerminatedError", "NotConnectedError", "MuxException"},
        "target_disappeared": {"AppNotInstalledError"},
        "service_unavailable": {"StartServiceError", "InvalidServiceError", "DeviceFeatureNotSupportedError", "NotMountedError", "DeveloperDiskImageNotFoundError", "UserspaceTunnelUnavailableError"},
        "permission_denied": {"AccessDeniedError", "GetProhibitedError", "MCProtectedError", "DeveloperModeIsNotEnabledError", "DeveloperModeError"},
        "protocol_error": {"ProtocolError", "BinaryDataError", "AppInstallError", "DTXProtocolError"},
    }
    hierarchy = {cls.__name__ for cls in type(exc).__mro__}
    for code, names in groups.items():
        if hierarchy & names:
            return code
    if isinstance(exc, (ConnectionError, OSError)):
        return "device_unavailable"
    return "internal_error"


class PmdSDK:
    execution = "device_capture"
    source_version = "pymobiledevice3/" + SDK_VERSION

    def __init__(self):
        try:
            installed = importlib.metadata.version("pymobiledevice3")
        except importlib.metadata.PackageNotFoundError as exc:
            raise TransportError("tool_unavailable", "Optional pymobiledevice3 is not installed") from exc
        if installed != SDK_VERSION:
            raise TransportError("unsupported_version", f"Reviewed SDK is {SDK_VERSION}; installed version is {installed}")
        try:
            from pymobiledevice3.usbmux import list_devices
            from pymobiledevice3.usbmux import MuxConnection
            from pymobiledevice3.lockdown import create_using_usbmux
            from pymobiledevice3.services.installation_proxy import InstallationProxyService
            from pymobiledevice3.service_connection import ServiceConnection
        except ImportError as exc:
            raise TransportError("tool_unavailable", "Optional SDK or one of its dependencies cannot import") from exc
        # The worker is a dedicated process. This never mutates a caller's SDK globals.
        # Covers lockdown/service frames; usbmux's own packets have a separate upstream parser.
        ServiceConnection.max_frame_size = MAX_IPC_BYTES
        install_mux_budget(MuxConnection)
        self.list_devices = list_devices
        self.connect = create_using_usbmux
        self.proxy = InstallationProxyService

    def diagnostics(self,client):
        from pymobiledevice3.services.diagnostics import DiagnosticsService
        return DiagnosticsService(client)


def _identifier(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 1024


def _app_map(value):
    if not isinstance(value, dict):
        raise TransportError("protocol_error", "LookupResult must be a mapping; missing is not an empty app list")
    for bundle, info in value.items():
        if not _identifier(bundle) or not isinstance(info, dict):
            raise TransportError("protocol_error", "Invalid app identity/object")
        if info.get("CFBundleIdentifier", bundle) != bundle:
            raise TransportError("protocol_error", "Bundle key and CFBundleIdentifier disagree")
        for key in APP_ATTRIBUTES:
            if key in info and not isinstance(info[key], str) and not (key != "CFBundleIdentifier" and info[key] is None):
                raise TransportError("protocol_error", "Unexpected type in requested application attribute")
    return value


async def _user_catalog(service):
    await service.connect()
    started = time.monotonic_ns()
    lookup = _app_map(await service.lookup(options={"ApplicationType": "User",
                                                    "ReturnAttributes": list(APP_ATTRIBUTES)}))
    return {"lookup_result": lookup,
            "lookup_options": {"ApplicationType": "User", "ReturnAttributes": list(APP_ATTRIBUTES)},
            "query_host_started_monotonic_ns": started, "query_host_received_monotonic_ns": time.monotonic_ns(),
            "developer_services_required": False, "developer_mode": "not queried/not required by this route",
            "evidence_kind": "SDK decoded LookupResult; not original plist wire bytes"}


async def _workspace_catalog(client, sdk):
    service = None
    error = None
    catalog = None
    try:
        async with asyncio.timeout(WORKSPACE_APPS_TIMEOUT_S):
            service = sdk.proxy(client)
            catalog = await _user_catalog(service)
    except Exception as exc:
        error = {"code": classify_error(exc), "reason": str(exc)[:512] or type(exc).__name__}
    finally:
        if service is not None:
            try:
                async with asyncio.timeout(2):
                    await service.close()
            except Exception as exc:
                error = error or {"code": "cleanup_failed", "reason": "InstallationProxy close failed"}
                error["cleanup_error_type"] = type(exc).__name__
    return {"apps_error": error} if error is not None else {"app_catalog": catalog}


def _wifi_unassociated(network):
    if network.get('cleanup') == 'unconfirmed':
        return False
    value = network['value']
    association = network.get('wifi_association_indicators', {}).get('association_status')
    return value == 'wifi_not_associated' or (
        value == 'wifi_link_inactive' and association == 'wifi_not_associated')


async def _confirm_workspace_cellular(client, diagnostics, wifi):
    if not _wifi_unassociated(wifi):
        return wifi
    from .device_network import prepare_network
    from .network_state_sidecar import CELLULAR_BASIS, CELLULAR_SOURCE, _probe_cellular
    try:
        unsettled = []
        outcome, _ = await _probe_cellular(client, None, unsettled, prioritize=True)
        if outcome != 'cellular_observed' or unsettled:
            return wifi
        checked = await prepare_network(client, diagnostics)
    except Exception:
        return wifi
    if not _wifi_unassociated(checked):
        return wifi
    return {**checked, 'value': 'cellular', 'source': CELLULAR_SOURCE, 'semantics': CELLULAR_BASIS,
            'availability': 'supported', 'reason': None,
            'observed_at': {'value': time.perf_counter_ns(), 'unit': 'ns', 'clock_domain': 'host.perf_counter'}}


def validate_selected_lockdown(client, serial, connection_type):
    if client.udid != serial:
        raise TransportError("device_unavailable", "Connected identity differs from explicitly selected device")
    if client.paired is not True:
        raise TransportError("unauthorized", "Existing pairing is unavailable; pairing will not be initiated",
            evidence={"gate":"existing_trust","paired":client.paired if type(client.paired) is bool else None,"pairing_attempted":False})
    mux_device = getattr(getattr(client, "service", None), "mux_device", None)
    if getattr(mux_device, "connection_type", None) != connection_type:
        raise TransportError("device_unavailable", "Observed transport differs from explicitly selected USB/Network route")
    if connection_type == "Network" and getattr(mux_device, "serial", None) != serial:
        raise TransportError("device_unavailable", "Observed Network usbmux serial differs from explicitly selected device")


async def perform_operation(request, sdk):
    """One SDK context per operation. All open resources close even on Lookup failure."""
    operation = request.get("operation")
    connection_type = request.get("connection_type", "USB")
    if connection_type not in ("USB", "Network"):
        raise TransportError("protocol_error", "Connection type must be explicit USB or Network")
    if operation not in ("discover", "trust_status", "prepare_device", "prepare_workspace", "preflight", "apps", "sample"):
        raise TransportError("protocol_error", "Unknown worker operation")
    if operation == "discover":
        devices = await sdk.list_devices()
        rows = []
        for device in devices:
            if device.connection_type != connection_type:
                continue
            if not _identifier(device.serial):
                raise TransportError("protocol_error", "Invalid USB serial")
            rows.append({"device_id": device.serial, "serial": device.serial,
                         "device_id_source": "usbmux.serial", "device_id_stability": "SDK reported identifier; persistence unverified",
                         "platform": "ios", "state": "discovered", "transport": connection_type.lower(),
                         "model": None, "model_missing_reason": "ProductType not queried by usbmux discovery; use preflight",
                         "os_version": None, "os_version_missing_reason": "ProductVersion not queried by usbmux discovery; use preflight",
                         "paired": "unknown", "execution": sdk.execution})
        if len({row["serial"] for row in rows}) != len(rows):
            raise TransportError("protocol_error", "Ambiguous duplicate USB device identity")
        return {"devices": rows}
    serial = request.get("device_id")
    app_id = request.get("app_id")
    if not _identifier(serial) or (app_id is not None and not _identifier(app_id)):
        raise TransportError("protocol_error", "Explicit device ID and valid optional app ID required")
    if operation == "prepare_workspace" and app_id is not None:
        raise TransportError("protocol_error", "Workspace preparation only accepts a device target")
    if operation == "sample" and app_id is None:
        raise TransportError("target_disappeared", "Sample requires explicit selected application")
    client = service = None
    try:
        client = await sdk.connect(serial=serial, connection_type=connection_type, autopair=False, pair_timeout=0)
        validate_selected_lockdown(client, serial, connection_type)
        connection_confirmed = time.perf_counter_ns()
        values = client.all_values
        if not isinstance(values, dict):
            raise TransportError("protocol_error", "Lockdown device values are not a mapping")
        device = device_info(serial, values, connection_type)
        if operation in ("prepare_device", "prepare_workspace"):
            from .device_ram import prepare_ram
            from .device_network import prepare_network
            ram=await prepare_ram(client,sdk.diagnostics)
            device['ram_total_bytes']=ram['value']
            device['fields']['ram_total_bytes']=ram
            if connection_type == "Network":
                network = {'value': 'wifi', 'source': 'pymobiledevice3.usbmux.connection_type',
                           'scope': 'device', 'availability': 'supported', 'reason': None,
                           'semantics': 'paired_usbmux_network_transport',
                           'observed_at': {'value': connection_confirmed, 'unit': 'ns',
                                           'clock_domain': 'host.perf_counter'}}
            else:
                network = await prepare_network(client, sdk.diagnostics)
                if operation == "prepare_workspace":
                    network = await _confirm_workspace_cellular(client, sdk.diagnostics, network)
            device['network_status']=network['value']
            device['fields']['network_status']=network
            await prepare_screen(client, device)
        if operation in ("trust_status", "prepare_device", "prepare_workspace"):
            prepared = {"device": device, "paired": True, "pairing_action": "none",
                        "developer_mode": "not queried", "performance_ready": False,
                        "evidence_kind": "existing lockdown identity/trust snapshot, not performance readiness"}
            if operation == "prepare_workspace":
                prepared.update(await _workspace_catalog(client, sdk))
            return prepared
        service = sdk.proxy(client)
        # The outer finally closes even a partially connected service.
        catalog = await _user_catalog(service)
        if app_id is not None and app_id not in catalog["lookup_result"]:
            raise TransportError("target_disappeared", "Selected app is absent from visible User application LookupResult")
        return {"device": device, **catalog}
    finally:
        cleanup_errors = []
        try:
            if service is not None:
                try:
                    await service.close()
                except Exception as exc:
                    cleanup_errors.append(type(exc).__name__)
        finally:
            if client is not None:
                try:
                    await client.close()
                except Exception as exc:
                    cleanup_errors.append(type(exc).__name__)
        if cleanup_errors:
            raise TransportError("cleanup_failed", "SDK close failed: " + ",".join(cleanup_errors))

