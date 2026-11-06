"""Version dispatch and exclusively tool-owned, USB-bound userspace RSD lifecycle."""
import importlib
import importlib.metadata
import re
from .transport import TransportError

DVT_SERVICE = "com.apple.instruments.dtservicehub"


def version_route(values, policy="auto"):
    if policy not in ("auto", "ios16"):
        raise TransportError("protocol_error", "Unknown version routing policy")
    value = values.get("ProductVersion")
    match = re.fullmatch(r"(\d+)\.(\d+)(?:\.(\d+))?", value) if isinstance(value, str) and len(value) <= 64 else None
    if values.get("DeviceClass") != "iPhone" or match is None:
        raise TransportError("unsupported_version", "Explicit numeric iPhone ProductVersion required; missing/text-suffixed version not guessed")
    major, minor = int(match[1]), int(match[2])
    if major == 16:
        return {"route": "windows_usb_ios16", "version_group": "16.x_legacy_dvt", "transport_owner": "tool_owned_usb"}
    if policy == "ios16":
        raise TransportError("unsupported_version", "Explicit legacy iOS16 factory cannot open this version; select versioned factory")
    if major == 17 and minor < 4:
        raise TransportError("unsupported_version", "iOS17.0-17.3.x lacks USB CoreDeviceProxy; Windows privileged/RemotePairing path is not enabled; no automatic setup",
             evidence={"gate":"unprivileged_usb_route_unavailable", "alternate_route":"privileged_or_remote_pairing_not_enabled",
                       "administrator_action_taken":False})
    groups = {17: "17.4+_coredevice_usb", 18: "18.0-18.1_tcp_usb" if minor < 2 else "18.2+_tcp_only_usb",
              26: "26.x_primary_coredevice_usb"}
    if major not in groups:
        raise TransportError("unsupported_version", "Unreviewed iOS family; enabled groups are 16.x,17.4+,18.x,26.x with service/identity/schema gates")
    return {"route": "windows_usb_rsd_coredevice", "version_group": groups[major],
            "transport_owner": "tool_owned_in_process", "protocol": "TCP", "support_status": "feature_gated_device_unverified"}


def validate_rsd(rsd, serial, usb_values):
    peer = getattr(rsd, "peer_info", None)
    props = peer.get("Properties") if isinstance(peer, dict) else None
    services = peer.get("Services") if isinstance(peer, dict) else None
    if not isinstance(props, dict) or not isinstance(services, dict):
        raise TransportError("protocol_error", "RSD handshake lacks Properties/Services")
    if getattr(rsd, "udid", None) != serial or props.get("UniqueDeviceID") != serial:
        raise TransportError("device_unavailable", "RSD UDID differs from selected USB device")
    for remote_key, usb_key in (("OSVersion", "ProductVersion"), ("BuildVersion", "BuildVersion"), ("ProductType", "ProductType")):
        actual, expected = props.get(remote_key), usb_values.get(usb_key)
        if not isinstance(actual, str) or not actual or actual != expected:
            raise TransportError("device_unavailable", "RSD/USB version/build/product mismatch or missing: " + remote_key)
    entry = services.get(DVT_SERVICE)
    if not isinstance(entry, dict):
        raise TransportError("service_unavailable", "RSD did not advertise DVT dtservicehub; existing DDI/developer services must be prepared")
    try:
        port = int(entry["Port"])
        if not 1 <= port <= 65535: raise ValueError("port")
    except (KeyError, TypeError, ValueError) as exc:
        raise TransportError("protocol_error", "RSD DVT service port invalid") from exc
    if getattr(rsd, "is_in_process_tunnel", False) is not True:
        raise TransportError("protocol_error", "Expected owned in-process USB userspace tunnel")
    return {"identity_verified": True, "properties": {key: props[key] for key in
            ("UniqueDeviceID", "OSVersion", "BuildVersion", "ProductType")}, "required_service": DVT_SERVICE,
            "port": port, "evidence_scope": "required RSD identity/service projection; not full handshake wire bytes",
            "ownership": "tool_owned_in_process; no external daemon adopted"}


class OwnedUsbRsd:
    """Use the already verified USB lockdown; disallow SDK fallback and foreign owners."""
    def __init__(self, client, module, proxy_class):
        self.client, self.module, self.proxy_class = client, module, proxy_class
        self.handle = None
        self.service = None
        self.original = None

    async def aopen(self):
        if getattr(self.module, "_active_tunnel", None) is not None:
            raise TransportError("service_unavailable", "Another userspace tunnel exists; refusing to adopt or close its owner")
        self.original = self.module._create_no_root_tunnel_provider
        async def usb_only(serial, autopair, remotepairing_fallback=True):
            if serial != self.client.udid or autopair is not False or remotepairing_fallback is not False:
                raise TransportError("protocol_error", "Tunnel selector must be exact USB target with pairing/fallback disabled")
            self.service = await self.client.start_lockdown_service(self.proxy_class.SERVICE_NAME)
            return self.proxy_class(self.service, self.client.udid), None  # USB lockdown owned by outer finally.
        self.module._create_no_root_tunnel_provider = usb_only
        try:
            self.handle = self.module.UserspaceRsdTunnel(serial=self.client.udid, autopair=False, remotepairing_fallback=False)
            return await self.handle.aopen()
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
            if self.service is not None:
                service, self.service = self.service, None
                try: await service.close()
                except BaseException as exc: errors.append(type(exc).__name__)
        if errors:
            raise TransportError("cleanup_failed", "Owned userspace tunnel close failed: " + ",".join(errors))


def load_owned_rsd(client, budget):
    # Deferred until USB identity/version/developer-mode gates passed. No CLI fallback.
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
        original_remote = rsd.create_using_remote
        async def existing_remote(*args, **kwargs):
            kwargs["autopair"] = False
            return await original_remote(*args, **kwargs)
        rsd.create_using_remote = existing_remote
        from .rsd_budget import install_rsd_budget, install_rsd_close
        install_rsd_close(rsd.RemoteServiceDiscoveryService)
        install_rsd_budget(userspace, remote, tunnels, budget)
        from .relay_evidence import install_relay_evidence
        install_relay_evidence(userspace, tunnels, budget)
    except (ImportError, OSError, importlib.metadata.PackageNotFoundError) as exc:
        raise TransportError("tool_unavailable", "Optional userspace/PyTCP dependencies unavailable; no install/kernel tunnel fallback") from exc
    owner = OwnedUsbRsd(client, userspace, tunnels.CoreDeviceTunnelProxy)
    owner.dependencies = {"pymobiledevice3": "11.32.0", "pmd-pytcp": pytcp_version}
    return owner
