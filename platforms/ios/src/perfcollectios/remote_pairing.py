"""Explicit, existing-pairing TCP endpoint for a worker-owned iOS RSD tunnel."""
import asyncio
from contextlib import asynccontextmanager, suppress
from importlib.metadata import PackageNotFoundError, version
import ipaddress
import platform
import plistlib
import re
import ssl
import sys

from .pmd_api import PmdSDK, _workspace_catalog
from .timeouts import bounded_cleanup, host_gate
from .projection import device_info
from .rsd_route import OwnedUserspaceRsd, install_rsd_guards, load_rsd_bindings, validate_rsd_identity
from .transport import TransportError

CONNECTION_TYPE = "RemotePairing"
TRANSPORT_KIND = "remote_pairing"
INSTALLATION_PROXY = "com.apple.mobile.installation_proxy.shim.remote"


def validate_endpoint(serial, endpoint):
    if not isinstance(serial, str) or re.fullmatch(r"[A-Za-z0-9-]{1,128}", serial) is None:
        raise TransportError("protocol_error", "RemotePairing requires an explicit valid UDID")
    if not isinstance(endpoint, dict) or set(endpoint) != {"host", "port"}:
        raise TransportError("protocol_error", "RemotePairing requires one endpoint with host and port")
    host, port = endpoint["host"], endpoint["port"]
    if type(port) is not int or not 1 <= port <= 65535 or type(host) is not str or not 1 <= len(host) <= 253:
        raise TransportError("protocol_error", "RemotePairing host or port is invalid")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        labels = host.removesuffix(".").split(".")
        if any(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label) is None
               for label in labels):
            raise TransportError("protocol_error", "RemotePairing requires an IP address or DNS hostname") from None
    else:
        if "%" in host and re.fullmatch(r"[A-Za-z0-9_.-]+", host.partition("%")[2]) is None:
            raise TransportError("protocol_error", "Invalid IPv6 scope")
    return host, port


def _psk_context(tunnels, key):
    try:
        if sys.version_info >= (3, 13):
            if not getattr(ssl, "HAS_PSK", False) or not callable(getattr(ssl.SSLContext, "set_psk_client_callback", None)):
                raise RuntimeError("Native TLS-PSK callback unavailable")
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.maximum_version = ssl.TLSVersion.TLSv1_2
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            ctx.set_psk_client_callback(lambda hint: (None, key))
        else:
            if tunnels.SSLPSKContext is None:
                raise RuntimeError("SDK SSLPSKContext import unavailable")
            ctx = tunnels.SSLPSKContext(ssl.PROTOCOL_TLSv1_2)
            ctx.psk = key
        tunnels.RemotePairingProtocol._set_psk_ciphers(ctx)
    except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError, ssl.SSLError) as exc:
        raise TransportError("tool_unavailable", "RemotePairing TCP requires a working TLS-PSK runtime",
                             evidence={"gate": "remote_pairing_tls_psk", "error_type": type(exc).__name__}) from exc
    return ctx


def _check_runtime(tunnels, dependencies):
    from .pmd_api import SDK_VERSION
    try:
        installed = version("pymobiledevice3")
    except PackageNotFoundError as exc:
        raise TransportError("tool_unavailable", "RemotePairing requires the pinned pymobiledevice3 SDK") from exc
    if installed != SDK_VERSION:
        raise TransportError("unsupported_version", "RemotePairing requires the pinned pymobiledevice3 version")
    _psk_context(tunnels, bytes(32))
    return {"ready": True, "tls_psk": "native" if sys.version_info >= (3, 13) else "sslpsk_pmd3",
            "python_version": list(sys.version_info[:3]), "openssl": ssl.OPENSSL_VERSION,
            "dependencies": dependencies}


def remote_pairing_runtime():
    """Check fixed sources and construct the required TLS context without an endpoint."""
    _, tunnels, _, _, dependencies = load_rsd_bindings()
    return _check_runtime(tunnels, dependencies)


def _existing_service_type(tunnels):
    class ExistingRemotePairing(tunnels.RemotePairingTunnelService):
        @property
        def pair_record(self):
            try:
                record = super().pair_record
            except (OSError, ValueError, plistlib.InvalidFileException):
                raise TransportError("unauthorized", "Existing RemotePairing record is unreadable") from None
            key = record.get("private_key") if isinstance(record, dict) else None
            if type(key) is not bytes or len(key) != 32 or key == bytes(32):
                raise TransportError("unauthorized", "Existing RemotePairing record for this UDID is required")
            return record

        @asynccontextmanager
        async def start_tcp_tunnel(self):
            # Keep both the authenticated listener request and TCP/TLS dial inside the stage deadline.
            tls = _psk_context(tunnels, self.encryption_key)
            listener = await self.create_tcp_listener()
            port = listener.get("port") if isinstance(listener, dict) else None
            if type(port) is not int or not 1 <= port <= 65535:
                raise TransportError("protocol_error", "RemotePairing TCP listener returned an invalid port")
            reader, writer = await asyncio.open_connection(self.hostname, port, ssl=tls, server_hostname="")
            tunnel = None
            try:
                tunnels.OSUTIL.set_keepalive(writer.get_extra_info("socket"))
                tunnel = tunnels.RemotePairingTcpTunnel(reader, writer)
                reply = await tunnel.request_tunnel_establish()
                config = reply["clientParameters"]
                await tunnel.start_tunnel(config["address"], config["mtu"],
                                          interface_name=f"{tunnels.DEFAULT_INTERFACE_NAME}-{self.remote_identifier}")
                yield tunnels.TunnelResult(tunnel.tun.name, reply["serverAddress"], reply["serverRSDPort"],
                                           tunnels.TunnelProtocol.TCP, tunnel, self.auxiliary_metadata)
            finally:
                try:
                    if tunnel is not None:
                        await tunnel.stop_tunnel()
                finally:
                    writer.close()
                    with suppress(OSError):
                        await writer.wait_closed()

    return ExistingRemotePairing


class OwnedRemotePairingRsd(OwnedUserspaceRsd):
    def __init__(self, serial, host, port, userspace, service_type, *, rsd_factory=None):
        super().__init__(serial, userspace, rsd_factory=rsd_factory)
        self.host, self.port, self.service_type = host, port, service_type

    async def open_provider(self):
        service = self.service_type(self.serial, self.host, self.port)
        # Check before dialing. The SDK reads this guarded property again during pair verification.
        _ = service.pair_record
        self.service = service
        await service.connect(autopair=False)
        self.service = None  # The SDK exit stack now owns the authenticated provider.
        return service


def _preparation_rsd_type(base):
    class PreparationRsd(base):
        async def connect(self):
            # This instance only consumes RSD properties and advertised services.
            # UserspaceRsdTunnel already owns close() before invoking connect().
            await self.service.connect()
            await self.service.send_device_handshake(self.handshake_uuid)
            self.peer_info = await self.service.receive_response()
            properties = self.peer_info["Properties"]
            self.udid = properties["UniqueDeviceID"]
            self.product_type = properties["ProductType"]

    return PreparationRsd


def load_remote_pairing_owner(serial, endpoint, budget, *, identity_only=False):
    host, port = validate_endpoint(serial, endpoint)
    bindings = load_rsd_bindings()
    userspace, tunnels, _, rsd, dependencies = bindings
    _check_runtime(tunnels, dependencies)
    install_rsd_guards(*bindings[:-1], budget)
    rsd_factory = _preparation_rsd_type(rsd.RemoteServiceDiscoveryService) if identity_only else None
    return OwnedRemotePairingRsd(serial, host, port, userspace, _existing_service_type(tunnels),
                                 rsd_factory=rsd_factory)


class RemotePairingPreparationSDK(PmdSDK):
    """One-shot metadata and catalog worker without DVT bindings."""

    def __init__(self, *, identity_only):
        from .dtx_budget import BudgetState

        host_gate(platform.system(), sys.getwindowsversion().build if hasattr(sys, "getwindowsversion") else None)
        super().__init__()
        self.budget = BudgetState()
        self.identity_only = identity_only

    def remote_pairing_owner(self, serial, endpoint):
        return load_remote_pairing_owner(serial, endpoint, self.budget, identity_only=self.identity_only)


async def open_remote_pairing_rsd(sdk, *, serial, endpoint, call, resources, set_stage):
    set_stage("remote_pairing_endpoint")
    host, port = validate_endpoint(serial, endpoint)
    set_stage("remote_pairing_runtime")
    owner = sdk.remote_pairing_owner(serial, {"host": host, "port": port})
    resources.append(("rsd", owner.aclose))
    set_stage("remote_pairing_rsd_open")
    rsd = await call(owner.aopen(), "remote_pairing_rsd_open")
    set_stage("rsd_identity")
    properties, services = validate_rsd_identity(rsd, serial, CONNECTION_TYPE)
    route = {"route": "windows_remote_pairing_rsd", "transport_owner": "tool_owned_in_process",
             "protocol": "TCP", "support_status": "experimental", "identity_verified": True,
             "identity_basis": "RSD.Properties.UniqueDeviceID"}
    return rsd, properties, services, route


async def prepare_remote_pairing(sdk, *, serial, endpoint, with_apps):
    """Prepare device and optional User catalog in one validated RSD session."""
    from .frame_trace_source import bounded

    resources, unsettled = [], []

    async def call(coro, stage):
        return await bounded(sdk.budget.guard(coro), 20, stage=stage, unsettled=unsettled)

    try:
        rsd, properties, services, route = await open_remote_pairing_rsd(
            sdk, serial=serial, endpoint=endpoint, call=call, resources=resources, set_stage=lambda _: None)
        device = device_info(serial, {"ProductType": properties.get("ProductType"),
                                     "ProductVersion": properties.get("OSVersion"),
                                     "BuildVersion": properties.get("BuildVersion")}, TRANSPORT_KIND)
        device["device_id_source"] = "RSD.Properties.UniqueDeviceID"
        for field, name in (("product_type", "ProductType"), ("os_version", "OSVersion"), ("os_build", "BuildVersion")):
            device["fields"][field]["source"] = "RSD.Properties." + name
        result = {"device": device, "paired": True, "pairing_action": "none", "route": route,
                  "developer_mode": "not queried", "performance_ready": False,
                  "evidence_kind": "existing RemotePairing session and verified RSD identity"}
        if with_apps:
            if isinstance(services.get(INSTALLATION_PROXY), dict):
                result.update(await call(_workspace_catalog(rsd, sdk), "remote_pairing_catalog"))
                if "app_catalog" in result:
                    result["app_catalog"]["source"] = "RSD." + INSTALLATION_PROXY + ".Lookup"
                    result["app_catalog"]["developer_mode"] = "not queried"
            else:
                result["apps_error"] = {"code": "service_unavailable",
                                        "reason": "Verified RSD did not advertise InstallationProxy"}
        if unsettled:
            raise TransportError("cleanup_failed", "RemotePairing preparation has unsettled operations")
        return result
    finally:
        primary = sys.exception()
        for _, close in reversed(resources):
            try:
                await bounded_cleanup(close, 3)
            except Exception as exc:
                if primary is None:
                    raise TransportError("cleanup_failed", "RemotePairing tunnel close failed") from exc
                primary.add_note("RemotePairing tunnel close failed: " + type(exc).__name__)
