"""Desktop-invoked USB preparation. Normal discovery/capture never calls this."""
import argparse
import asyncio
from contextlib import AsyncExitStack, redirect_stdout
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import subprocess
import sys
import tempfile
import threading

from . import prepare_usb_device_win as win
from .dvt_api import PmdDvtSDK, _connect_versioned_dvt, open_continuous_dvt
from .pmd_api import validate_selected_lockdown
from .rsd_route import DVT_SERVICE, validate_rsd_identity, version_route
from .timeouts import bounded_cleanup
from .transport import TransportError
from .tunneld_usb import HOST, PORT, _windows_usb_interfaces, usb_scope_index

TOTAL_S = 600
START_TUNNEL_S = 55
PORT_RELEASE_S = 5
DETACHED_CHECKS = 3
USB_CHECK_INTERVAL_S = 1
INACTIVE_TUNNEL_GRACE_S = 5
SERIAL = re.compile(r"[A-Za-z0-9-]{1,128}")
TOKEN = re.compile(r"[a-f0-9]{32}")
DDI_MANUAL = "请在兼容的 Xcode 中准备匹配的开发者磁盘映像（DDI），再重新连接。"
SDK_TUNNELD = ("tunneld/server.py", 50695, "276bb40be24bdf43987dc8ce578c029aa0002810648addadf6de2445f9055008")
SDK_DDI = (
    ("services/cryptexd.py", 32919, "ad5b6bb5ff097c480eb0a02928747556dd9c34963bf99aa7c54fd561046af30b"),
    ("services/mobile_image_mounter.py", 31335, "34e4331660238633f254387b8022fd6881eb8768ff5e3cb7daaf968b53c6c5de"),
)


def _error(message, *, code="service_unavailable"):
    return TransportError(code, message)


def _verify_sdk(*sources):
    package = importlib.metadata.distribution("pymobiledevice3")
    if package.version == "11.32.0":
        for name, length, digest in sources:
            with Path(package.locate_file(f"pymobiledevice3/{name}")).open("rb") as stream:
                data = stream.read(length + 1)
            if len(data) != length or hashlib.sha256(data).hexdigest() != digest:
                break
        else:
            return
    raise _error("本机 iOS SDK 与已审核的依赖不一致，无法准备设备。", code="unsupported_version")


async def _close(action):
    await bounded_cleanup(action, 2)


async def _selected_usb(sdk, serial, resources):
    async with asyncio.timeout(8):
        client = await sdk.connect(serial=serial, connection_type="USB", autopair=False, pair_timeout=0)
    resources.push_async_callback(_close, client.close)
    validate_selected_lockdown(client, serial, "USB")
    if getattr(client.service.mux_device, "serial", None) != serial:
        raise _error("USB 设备身份已变化，请重新选择。", code="device_unavailable")
    return client


def _identity(client):
    fields = tuple(client.all_values.get(key) for key in ("ProductType", "ProductVersion", "BuildVersion"))
    if any(not isinstance(value, str) or not value or len(value) > 128 for value in fields):
        raise _error("无法从选定 USB 设备核实型号、系统版本和构建号。")
    return fields


async def _probe(sdk, serial, identity):
    resources = []
    async def call(action, stage):
        async with asyncio.timeout(8):
            return await action
    try:
        _, client, _ = await open_continuous_dvt(sdk, serial=serial, call=call,
            resources=resources, set_stage=lambda stage: None)
        if _identity(client) != identity:
            raise _error("USB 设备身份已变化，请重新选择。", code="device_unavailable")
    finally:
        async with AsyncExitStack() as cleanup:
            for _, action in resources:
                cleanup.push_async_callback(_close, action)


def _can_start_tunnel(exc):
    evidence = exc.evidence or {}
    return exc.code == "service_unavailable" and (evidence.get("phase") == "tunneld_list" or
        (evidence.get("phase") == "tunneld_usb_selection" and evidence.get("verified_candidates") == 0))


async def _wait_for_free_port():
    deadline = asyncio.get_running_loop().time() + PORT_RELEASE_S
    while True:
        try:
            win.exclusive_listener().close()
            return
        except OSError as exc:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0 or getattr(exc, "winerror", None) not in (10013, 10048):
                raise _error("本机 tunneld 端口已被占用，且该实例没有这台设备可验证的 USB 隧道。"
                             "若正在换机，请先拔掉上一台设备再重试；否则请检查已有实例。") from exc
            await asyncio.sleep(min(.25, remaining))


async def _prepare_17(sdk, serial, identity, parent_pid, parent_created, handles):
    try:
        await _probe(sdk, serial, identity)
        return "existing_tunneld"
    except TransportError as exc:
        if not _can_start_tunnel(exc):
            raise

    await _wait_for_free_port()

    _verify_sdk(SDK_TUNNELD)
    token = secrets.token_hex(16)
    launch_created = win.process_started(os.getpid())
    if launch_created is None:
        raise _error("无法核实 USB 准备进程。")
    arguments = ["--udid", serial, "--parent-pid", str(parent_pid), "--daemon-token", token,
                 "--parent-created", str(parent_created), "--launch-pid", str(os.getpid()),
                 "--launch-created", str(launch_created)]
    with handles.signals(token, create=True) as signals:
        committed = False
        try:
            # Includes the consent and child readiness deadlines. A late
            # elevated process cannot reopen these one-shot events.
            async with asyncio.timeout(120):
                await win.request_elevation(arguments)
                async with asyncio.timeout(START_TUNNEL_S):
                    while not signals.is_set("ready"):
                        if signals.is_set("closed"):
                            raise _error("本机专用 USB 隧道启动失败，请检查端口和 Apple USB 网卡。")
                        await asyncio.sleep(.15)
                    while True:
                        try:
                            await _probe(sdk, serial, identity)
                            break
                        except TransportError as exc:
                            if not _can_start_tunnel(exc):
                                raise
                        if signals.is_set("closed"):
                            raise _error("本机专用 USB 隧道已退出。")
                        await asyncio.sleep(.5)
            signals.set("commit")
            committed = True
            return "owned_tunneld"
        except TimeoutError as exc:
            raise _error("等待管理员授权或这台设备的本机 USB 隧道超时。", code="timeout") from exc
        finally:
            if not committed:
                signals.set("abort")


async def _dev_image_absent(rsd, cryptex, mounter_type, ddi_identifier):
    installed = await cryptex.invoke("copy-installed", {})
    entries = installed.get("remote-cryptex-array") if isinstance(installed, dict) else None
    if not isinstance(entries, list) or any(not isinstance(row, dict) or
            not isinstance(row.get("remote-cryptex-identifier"), str) for row in entries):
        raise _error("无法核实设备已有的 DDI Cryptex，已停止自动准备。" + DDI_MANUAL)
    if any(row["remote-cryptex-identifier"] == ddi_identifier for row in entries):
        return False
    # LookupImage alone may falsely report absent on iOS 27. An unsupported
    # or malformed CopyDevices cannot prove absence.
    async with mounter_type(lockdown=rsd) as mounter:
        if await mounter.is_image_mounted("Personalized"):
            return False
        entries = await mounter.copy_devices()
    if not isinstance(entries, list) or any(not isinstance(row, dict) or
            not isinstance(row.get("DiskImageType"), str) for row in entries):
        raise _error("无法核实设备已挂载的开发者映像，已停止自动准备。" + DDI_MANUAL)
    return not any(row["DiskImageType"] in ("Developer", "Personalized") for row in entries)


def _fetch_ddi_in_workspace(folder):
    from pymobiledevice3.services import cryptexd
    restore = Path(folder).resolve()
    manifest_path = restore / "BuildManifest.plist"
    # Use the SDK repository but never refresh its shared DDI cache.
    image = cryptexd.DeveloperDiskImageRepository.create().get_cryptex_disk_image()
    manifest = plistlib.loads(image.build_manifest)
    if manifest.get("ProductBuildVersion") != cryptexd.LATEST_DDI_BUILD_ID:
        raise _error("下载的 DDI 与锁定 SDK 约定的构建不一致，已停止安装。" + DDI_MANUAL)
    selection = cryptexd._cryptex_build_identity(manifest, manifest_path)
    paths = {}
    for key, field in cryptexd.CRYPTEX1_PAYLOAD_KEYS.items():
        payload = (restore / selection["Manifest"][key]["Info"]["Path"]).resolve()
        if not payload.is_relative_to(restore) or payload in paths or payload in (restore, manifest_path):
            raise _error("下载的 DDI 包内路径无效，已停止安装。")
        paths[payload] = field
    for path, field in paths.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(getattr(image, field))
    manifest_path.write_bytes(image.build_manifest)
    return restore


def _dvt_reported_missing_image(exc):
    evidence = exc.evidence or {}
    return (exc.code == "service_unavailable" and evidence.get("phase") == "dvt_open" and
            evidence.get("sdk_error_type") in ("NotMountedError", "DeveloperDiskImageNotFoundError"))


async def _install_missing_ddi(sdk, serial, identity, *, explicit_not_mounted=False):
    from pymobiledevice3.exceptions import AlreadyMountedError
    from pymobiledevice3.services.cryptexd import CryptexdService, DDI_CRYPTEX_IDENTIFIER
    from pymobiledevice3.services.mobile_image_mounter import PersonalizedImageMounter, uses_cryptex_image

    async with AsyncExitStack() as cleanup:
        client = await _selected_usb(sdk, serial, cleanup)
        if _identity(client) != identity:
            raise _error("USB 设备身份已变化，请重新选择。", code="device_unavailable")
        async with asyncio.timeout(4):
            if await client.get_developer_mode_status() is not True:
                raise _error("请先在选定设备上启用开发者模式。", code="permission_denied")
        owner = sdk.rsd_owner(client)
        cleanup.push_async_callback(_close, owner.aclose)
        async with asyncio.timeout(12):
            rsd = await owner.aopen()
            props, services = validate_rsd_identity(rsd, serial, "USB")
            if (props.get("ProductType"), props.get("OSVersion"), props.get("BuildVersion")) != identity:
                raise _error("RSD 设备型号、系统版本或构建号与所选 USB 设备不一致。", code="device_unavailable")
            if DVT_SERVICE in services:
                if not explicit_not_mounted:
                    return False  # A fresh DVT probe decides. Do not mount.
                async with AsyncExitStack() as dvt_cleanup:
                    dvt = sdk.dvt(rsd)
                    dvt_cleanup.push_async_callback(_close, dvt.close)
                    try:
                        await _connect_versioned_dvt(dvt, version_route(client.all_values))
                        return False
                    except TransportError as exc:
                        if not _dvt_reported_missing_image(exc):
                            raise
            if not uses_cryptex_image(rsd):
                raise _error("设备未提供锁定 SDK 所需的 Cryptex DDI 安装能力。" + DDI_MANUAL)
            cryptex = CryptexdService(rsd)
            if not await _dev_image_absent(rsd, cryptex, PersonalizedImageMounter, DDI_CRYPTEX_IDENTIFIER):
                raise _error("设备已有开发者映像，但 DVT 尚不可用。请检查已有映像和开发者服务。")
        try:
            # SDK checks both installation types again before installing.
            with tempfile.TemporaryDirectory(prefix="perfcollect-ddi-") as folder:
                restore = await asyncio.to_thread(_fetch_ddi_in_workspace, folder)
                await cryptex.auto_install_ddi(restore_dir=restore)
        except AlreadyMountedError:
            return False  # A concurrent installer won. Verify fresh DVT.
    return True


async def _prepare_27(sdk, serial, identity):
    try:
        await _probe(sdk, serial, identity)
        return "existing_dvt"
    except TransportError as exc:
        e = exc.evidence or {}
        explicit_not_mounted = _dvt_reported_missing_image(exc)
        missing_advertisement = (exc.code == "service_unavailable" and e.get("phase") == "rsd_service" and
                                 e.get("required_service") == DVT_SERVICE)
        if not (explicit_not_mounted or missing_advertisement):
            raise
    _verify_sdk(*SDK_DDI)
    installed = await _install_missing_ddi(sdk, serial, identity, explicit_not_mounted=explicit_not_mounted)
    # Reopen USB/RSD after the mount; the original advertisement is stale.
    async with asyncio.timeout(22):
        for attempt in range(3):
            try:
                await _probe(sdk, serial, identity)
                return "prepared_ddi" if installed else "existing_dvt"
            except TransportError as exc:
                if (exc.evidence or {}).get("phase") != "rsd_service" or attempt == 2:
                    raise
                await asyncio.sleep(1)


async def prepare(serial, parent_pid, parent_created, handles):
    sdk = PmdDvtSDK()
    async with AsyncExitStack() as cleanup:
        client = await _selected_usb(sdk, serial, cleanup)
        identity = _identity(client)
        route = version_route(client.all_values)["version_group"]
    if route == "17.0-17.3_usb_tunneld":
        result = await _prepare_17(sdk, serial, identity, parent_pid, parent_created, handles)
    elif route == "27.x_coredevice_usb_experimental":
        result = await _prepare_27(sdk, serial, identity)
    else:
        raise _error("此入口仅用于 iOS 17.0–17.3.x 或 iOS 27.x 的 USB 设备准备。", code="unsupported_version")
    return {"ok": True, "udid": serial, "model": identity[0], "version": identity[1], "preparation": result}


def _daemon_live(args):
    return win.process_started(args.parent_pid) == args.parent_created


async def _selected_usb_attached(serial):
    from pymobiledevice3.usbmux import list_devices
    try:
        async with asyncio.timeout(1):
            devices = await list_devices()
    except Exception:
        # A failed inventory is unknown, not evidence of a disconnect.
        return None
    return any(device.serial == serial and device.connection_type == "USB" for device in devices)


async def _daemon(args, signals):
    _verify_sdk(SDK_TUNNELD)
    from pymobiledevice3.exceptions import InvalidServiceError
    from pymobiledevice3.remote.common import TunnelProtocol
    from pymobiledevice3.tunneld import server as sdk
    import uvicorn

    # Atomic exclusive bind. Never use the SDK's public shutdown/cancel or
    # acquire an existing listener. The helper serves the read-only listing.
    with win.exclusive_listener() as sock:
        runner = sdk.TunneldRunner(HOST, PORT, protocol=TunnelProtocol.QUIC,
            usb_monitor=True, wifi_monitor=False, usbmux_monitor=False, mobdev2_monitor=False)
        app = runner._app
        app.router.routes[:] = [r for r in app.router.routes
                                if getattr(r, "path", None) == "/" and getattr(r, "methods", None) == {"GET"}]
        original_handler = runner._tunneld_core.handle_new_potential_usb_cdc_ncm_interface_task
        original_provider = sdk.create_core_device_tunnel_service_using_rsd
        async def usb_interface(ip):
            index = usb_scope_index(ip)
            try:
                validated = index is not None and index in await asyncio.to_thread(_windows_usb_interfaces, {index})
            except (OSError, KeyError, subprocess.SubprocessError):
                validated = False
            if validated:
                await original_handler(ip)
            else:
                runner._tunneld_core.tunnel_tasks.pop(ip, None)
        async def selected_provider(rsd):
            if rsd.udid != args.udid or not re.fullmatch(r"17\.[0-3](?:\.[0-9]+)?", rsd.product_version):
                raise InvalidServiceError("This helper serves only the selected iOS 17 USB device", rsd.udid, rsd.product_version)
            return await original_provider(rsd)
        runner._tunneld_core.handle_new_potential_usb_cdc_ncm_interface_task = usb_interface
        sdk.create_core_device_tunnel_service_using_rsd = selected_provider
        server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=PORT, loop="asyncio", ws="none",
            log_level="warning", access_log=False, timeout_graceful_shutdown=2))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        committed = announced = False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 120
        inactive_since = None
        try:
            while not task.done():
                if signals.is_set("abort") or not _daemon_live(args):
                    break
                committed = committed or signals.is_set("commit")
                if not committed and (win.process_started(args.launch_pid) != args.launch_created or
                                      loop.time() >= deadline):
                    break
                if server.started and not announced:
                    signals.set("ready")
                    announced = True
                if committed:
                    # This is an in-memory SDK lookup. Healthy captures never
                    # enumerate usbmux for the helper's lifetime tracking.
                    if runner._tunneld_core.get_tunnel(args.udid) is not None:
                        inactive_since = None
                    elif inactive_since is None:
                        inactive_since = next_usb_check = loop.time()
                        detached = checks = 0
                    elif loop.time() - inactive_since >= INACTIVE_TUNNEL_GRACE_S:
                        break
                    elif checks < DETACHED_CHECKS and loop.time() >= next_usb_check:
                        attached = await _selected_usb_attached(args.udid)
                        checks += 1
                        detached = detached + 1 if attached is False else 0
                        if detached >= DETACHED_CHECKS and runner._tunneld_core.get_tunnel(args.udid) is None:
                            break
                        next_usb_check = loop.time() + USB_CHECK_INTERVAL_S
                await asyncio.sleep(.15)
        finally:
            server.should_exit = True
            if not (await asyncio.wait((task,), timeout=5))[0]:
                os._exit(1)  # This process alone owns the daemon and its socket.
            sdk.create_core_device_tunnel_service_using_rsd = original_provider
        await task


def main(argv=None):
    class Parser(argparse.ArgumentParser):
        def error(self, message):
            raise _error("iOS USB 准备参数无效。需要选定设备 UDID 和有效的桌面进程 ID。", code="protocol_error")
    parser = Parser()
    parser.add_argument("--udid", required=True)
    parser.add_argument("--parent-pid", required=True, type=int)
    parser.add_argument("--daemon-token")
    parser.add_argument("--parent-created", type=float)
    parser.add_argument("--launch-pid", type=int)
    parser.add_argument("--launch-created", type=float)
    output = sys.stdout
    def emit(result):
        output.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8") + b"\n")
        output.buffer.flush()
    timer = None
    try:
        args = parser.parse_args(argv)
        if os.name != "nt" or not SERIAL.fullmatch(args.udid) or not 0 < args.parent_pid < 2**32:
            raise _error("需要 Windows 和明确选定的 USB 设备。", code="protocol_error")
        # The dedicated process is restricted to the Windows local usbmux
        # service even if its launching environment uses a remote override.
        os.environ.pop("USBMUXD_SOCKET_ADDRESS", None)
        handles = win.Handles()
        if args.daemon_token is not None:
            if (not TOKEN.fullmatch(args.daemon_token) or args.parent_created is None or
                    not win.is_elevated() or not _daemon_live(args) or args.launch_created is None or
                    not args.launch_pid or win.process_started(args.launch_pid) != args.launch_created):
                return 1
            with handles.signals(args.daemon_token, create=False) as signals:
                try:
                    if not signals.is_set("abort"):
                        asyncio.run(_daemon(args, signals))
                finally:
                    signals.set("closed")
            return 0
        if (started := win.desktop_parent_started(args.parent_pid)) is None:
            raise _error("无法核实发起准备的桌面进程。", code="protocol_error")
        # SDK image fetching is synchronous and may outlive an asyncio
        # cancellation. The final bound releases this worker's OS handles.
        def expired():
            emit({"ok": False, "error": "iOS USB 准备超过 600 秒。请重新检查设备的开发者服务状态。"})
            os._exit(1)
        timer = threading.Timer(TOTAL_S, expired)
        timer.daemon = True
        timer.start()
        async def run():
            async with asyncio.timeout(TOTAL_S - 5):
                return await prepare(args.udid, args.parent_pid, started, handles)
        with redirect_stdout(sys.stderr), handles.lock():
            result = asyncio.run(run())
        timer.cancel()
        emit(result)
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        if timer is not None:
            timer.cancel()
        if isinstance(exc, TransportError) and any("\u4e00" <= char <= "\u9fff" for char in str(exc)):
            message = str(exc)
        else:
            print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
            message = ("iOS USB 设备准备超时，请重试。" if isinstance(exc, TimeoutError) else
                       "iOS USB 设备准备失败，请检查 USB 信任、开发者模式和设备开发服务，并查看准备日志。")
        emit({"ok": False, "error": message})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
