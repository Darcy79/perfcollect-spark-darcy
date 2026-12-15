"""Version dispatch and tool-owned userspace RSD over a selected usbmux route."""
import importlib
import importlib.metadata
import re
from .transport import TransportError

DVT_SERVICE = "com.apple.instruments.dtservicehub"
LEGACY_USB_ROUTES = frozenset({"windows_usb_ios15", "windows_usb_ios16"})
IOS27_DDI_HINT = ("iOS 27 实验性 USB 路径缺少可用的 DVT 开发服务。请在兼容的 Xcode 中准备与设备系统匹配的"
                  "开发者磁盘映像（DDI），再重新连接。")


def version_route(values, policy="auto", *, connection_type="USB"):
    if connection_type not in ("USB", "Network"):
        raise TransportError("protocol_error", "Connection type must be USB or Network")
    if policy not in ("auto", "ios16"):
        raise TransportError("protocol_error", "Unknown version routing policy")
    value = values.get("ProductVersion")
    match = re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))?", value) if isinstance(value, str) and len(value) <= 64 else None
    device_class = values.get("DeviceClass")
    ipad_usb = device_class == "iPad" and policy == "auto" and connection_type == "USB"
    if (device_class != "iPhone" and not ipad_usb) or match is None:
        raise TransportError("unsupported_version", "Reviewed device class and numeric ProductVersion required for this route")
    major, minor = int(match[1]), int(match[2])
    if connection_type == "Network":
        if policy != "auto" or major not in (17, 18, 26) or (major == 17 and minor < 4):
            raise TransportError("unsupported_version", "Experimental Network CoreDeviceProxy requires iOS 17.4+, 18.x or 26.x")
        return {"route": "windows_network_rsd_coredevice", "version_group": f"{major}.x_coredevice_network",
                "transport_owner": "tool_owned_in_process", "protocol": "TCP",
                "support_status": "experimental_device_unverified"}
    if policy == "ios16":
        if major != 16:
            raise TransportError("unsupported_version", "Explicit legacy iOS16 factory cannot open this version; select versioned factory")
    if major in (15, 16):
        return {"route": f"windows_usb_ios{major}", "version_group": f"{major}.x_legacy_dvt",
                "transport_owner": "tool_owned_usb",
                **({"support_status": "experimental_device_unverified"} if ipad_usb or major == 15 else {})}
    if major == 17 and minor < 4:
        return {"route": "windows_usb_rsd_tunneld", "version_group": "17.0-17.3_usb_tunneld",
                "transport_owner": "external_local_tunneld", "protocol": "not_reported_by_daemon",
                "daemon_setup_protocol": "QUIC",
                "support_status": "experimental_device_unverified"}
    groups = {17: "17.4+_coredevice_usb", 18: "18.0-18.1_tcp_usb" if minor < 2 else "18.2+_tcp_only_usb",
              26: "26.x_primary_coredevice_usb", 27: "27.x_coredevice_usb_experimental"}
    if major not in groups:
        raise TransportError("unsupported_version", "Unreviewed iOS family; USB route groups are 15.x, 16.x, 17.x, 18.x, 26.x and 27.x")
    return {"route": "windows_usb_rsd_coredevice", "version_group": groups[major],
            "transport_owner": "tool_owned_in_process", "protocol": "TCP",
            "support_status": "experimental_device_unverified" if ipad_usb or major == 27 else "feature_gated_device_unverified"}


def validate_rsd_identity(rsd, serial, connection_type, *, usb_interface_index=None):
    peer = getattr(rsd, "peer_info", None)
    props = peer.get("Properties") if isinstance(peer, dict) else None
    services = peer.get("Services") if isinstance(peer, dict) else None
    if not isinstance(props, dict) or not isinstance(services, dict):
        raise TransportError("protocol_error", "RSD handshake lacks Properties/Services")
    if getattr(rsd, "udid", None) != serial or props.get("UniqueDeviceID") != serial:
        raise TransportError("device_unavailable", f"RSD UDID differs from selected {connection_type} device")
    if usb_interface_index is not None:
        if (connection_type != "USB" or type(usb_interface_index) is not int or not 0 < usb_interface_index < 2**32
                or getattr(rsd, "is_in_process_tunnel", None) is not False):
            raise TransportError("protocol_error", "Expected an RSD connection on the verified local USB tunneld route")
    elif getattr(rsd, "is_in_process_tunnel", False) is not True:
        raise TransportError("protocol_error", f"Expected owned in-process {connection_type} userspace tunnel")
    return props, services


def validate_rsd(rsd, serial, lockdown_values, *, connection_type="USB", usb_interface_index=None):
    props, services = validate_rsd_identity(rsd, serial, connection_type, usb_interface_index=usb_interface_index)
    for remote_key, lockdown_key in (("OSVersion", "ProductVersion"), ("BuildVersion", "BuildVersion"), ("ProductType", "ProductType")):
        actual, expected = props.get(remote_key), lockdown_values.get(lockdown_key)
        if not isinstance(actual, str) or not actual or actual != expected:
            raise TransportError("device_unavailable", f"RSD/{connection_type} version/build/product mismatch or missing: " + remote_key)
    if connection_type == "USB" and props["OSVersion"].startswith("27.") and DVT_SERVICE not in services:
        raise TransportError("service_unavailable",
            IOS27_DDI_HINT,
            evidence={"phase": "rsd_service", "required_service": DVT_SERVICE, "ddi_mounted": None})
    port = require_dvt_service(services)
    return {"identity_verified": True, "properties": {key: props[key] for key in
            ("UniqueDeviceID", "OSVersion", "BuildVersion", "ProductType")}, "required_service": DVT_SERVICE,
            "port": port, "evidence_scope": "required RSD identity/service projection; not full handshake wire bytes",
            "ownership": ("borrowed_local_usb_tunneld; worker owns only its RSD client" if usb_interface_index is not None
                          else "tool_owned_in_process; no external daemon adopted"),
            **({"verified_usb_interface_index": usb_interface_index} if usb_interface_index is not None else {})}


def require_dvt_service(services):
    entry = services.get(DVT_SERVICE)
    if not isinstance(entry, dict):
        raise TransportError("service_unavailable", "RSD did not advertise DVT dtservicehub; existing DDI/developer services must be prepared")
    try:
        port = int(entry["Port"])
        if not 1 <= port <= 65535: raise ValueError("port")
    except (KeyError, TypeError, ValueError) as exc:
        raise TransportError("protocol_error", "RSD DVT service port invalid") from exc
    return port


class OwnedUserspaceRsd:
    """One explicit provider in the dedicated worker's userspace tunnel."""
    def __init__(self, serial, module, *, rsd_factory=None):
        self.serial, self.module = serial, module
        self.rsd_factory = rsd_factory
        self.handle = None
        self.service = None
        self.original = None

    async def aopen(self):
        if (getattr(self.module, "_active_tunnel", None) is not None
                or getattr(self.module, "_perfcollect_rsd_owner", None) is not None):
            raise TransportError("service_unavailable", "Another userspace tunnel exists; refusing to adopt or close its owner")
        self.original = self.module._create_no_root_tunnel_provider
        self.module._perfcollect_rsd_owner = self
        async def selected_provider(serial, autopair, remotepairing_fallback=True):
            if serial != self.serial or autopair is not False or remotepairing_fallback is not False:
                raise TransportError("protocol_error", "Tunnel selector must use the selected device with pairing/fallback disabled")
            return await self.open_provider(), None
        self.module._create_no_root_tunnel_provider = selected_provider
        try:
            self.handle = self.module.UserspaceRsdTunnel(serial=self.serial, autopair=False, remotepairing_fallback=False)
            if self.rsd_factory is None:
                return await self.handle.aopen()
            original_factory = self.module.RemoteServiceDiscoveryService
            self.module.RemoteServiceDiscoveryService = self.rsd_factory
            try:
                return await self.handle.aopen()
            finally:
                self.module.RemoteServiceDiscoveryService = original_factory
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self):
        errors = []
        try:
            if self.handle is not None:
                handle, self.handle = self.handle, None
                try: await handle.aclose()
                except BaseException as exc: errors.append(type(exc).__name__)
        finally:
            if self.original is not None:
                self.module._create_no_root_tunnel_provider = self.original
                self.original = None
                self.module._perfcollect_rsd_owner = None
            if self.service is not None:
                service, self.service = self.service, None
                try: await service.close()
                except BaseException as exc: errors.append(type(exc).__name__)
        if errors:
            raise TransportError("cleanup_failed", "Owned userspace tunnel close failed: " + ",".join(errors))


class OwnedUsbRsd(OwnedUserspaceRsd):
    """Use the selected lockdown, owned by the outer worker."""
    def __init__(self, client, module, proxy_class, *, connection_type="USB"):
        super().__init__(getattr(client, "udid", None), module)
        self.client, self.proxy_class = client, proxy_class
        self.connection_type = connection_type

    async def open_provider(self):
        self.service = await self.client.start_lockdown_service(self.proxy_class.SERVICE_NAME)
        values = getattr(self.client, "all_values", {})
        version = values.get("ProductVersion")
        if (self.connection_type == "Network" or values.get("DeviceClass") == "iPad"
                or (isinstance(version, str) and version.startswith("27."))):
            mux_device = getattr(self.service, "mux_device", None)
            if (getattr(mux_device, "connection_type", None) != self.connection_type
                    or getattr(mux_device, "serial", None) != self.serial):
                raise TransportError("device_unavailable", f"CoreDeviceProxy connection differs from the selected {self.connection_type} device")
        return self.proxy_class(self.service, self.serial)


def load_rsd_bindings():
    from .sdk_contract import verify_sources
    try:
        pytcp_version = importlib.metadata.version("pmd-pytcp")
        parsed = re.fullmatch(r"0\.3\.(\d+)", pytcp_version)
        if parsed is None or int(parsed[1]) < 7:
            raise TransportError("unsupported_version", "Reviewed userspace dependency requires pmd-pytcp>=0.3.7,<0.4")
        verify_sources(manifest_name="sdk_contract_rsd_11_32_0.json")
        userspace = importlib.import_module("pymobiledevice3.remote.userspace_tunnel")
        tunnels = importlib.import_module("pymobiledevice3.remote.tunnel_service")
        remote = importlib.import_module("pymobiledevice3.remote.remotexpc")
        rsd = importlib.import_module("pymobiledevice3.remote.remote_service_discovery")
    except (ImportError, OSError, importlib.metadata.PackageNotFoundError) as exc:
        raise TransportError("tool_unavailable", "Optional userspace/PyTCP dependencies unavailable; no install/kernel tunnel fallback") from exc
    return userspace, tunnels, remote, rsd, {"pymobiledevice3": "11.32.0", "pmd-pytcp": pytcp_version}


def install_rsd_guards(userspace, tunnels, remote, rsd, budget):
    from .rsd_budget import install_rsd_budget, install_rsd_close
    from .relay_evidence import install_relay_evidence
    original_remote = rsd.create_using_remote

    async def existing_remote(*args, **kwargs):
        kwargs["autopair"] = False
        return await original_remote(*args, **kwargs)

    rsd.create_using_remote = existing_remote
    install_rsd_close(rsd.RemoteServiceDiscoveryService)
    install_rsd_budget(userspace, remote, tunnels, budget)
    install_relay_evidence(userspace, tunnels, budget)


def load_owned_rsd(client, budget, *, connection_type="USB"):
    bindings = load_rsd_bindings()
    userspace, tunnels, _, _, dependencies = bindings
    install_rsd_guards(*bindings[:-1], budget)
    owner = OwnedUsbRsd(client, userspace, tunnels.CoreDeviceTunnelProxy, connection_type=connection_type)
    owner.dependencies = dependencies
    return owner


def rsd_handshake_only_type(base):
    class HandshakeRsd(base):
        async def connect(self):
            # The owner registers close() before connect(). Read the peer
            # advertisement before opening any additional device service.
            await self.service.connect()
            await self.service.send_device_handshake(self.handshake_uuid)
            self.peer_info = await self.service.receive_response()
            properties = self.peer_info["Properties"]
            self.udid = properties["UniqueDeviceID"]
            self.product_type = properties["ProductType"]

    return HandshakeRsd


def load_borrowed_usb_rsd(serial, budget):
    from .tunneld_usb import BorrowedUsbTunneldRsd
    bindings = load_rsd_bindings()
    install_rsd_guards(*bindings[:-1], budget)
    owner = BorrowedUsbTunneldRsd(serial, rsd_handshake_only_type(bindings[3].RemoteServiceDiscoveryService))
    owner.dependencies = bindings[-1]
    return owner
