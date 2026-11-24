"""Explicit SDK import check for a dedicated child process, without device operations."""
import sys
import traceback
from pathlib import Path
from .transport import TransportError


def worker_selftest(*, remote_pairing=False):
    """Worker only: its audit hook is intentionally permanent until child exit."""
    from .environment_check import diagnose_environment
    environment = diagnose_environment(additional_requirements=() if remote_pairing else ("openpyxl",))
    if not environment["ok"]:
        raise TransportError("tool_unavailable", "Static environment gate blocked no-device selftest",
                             evidence={"stage":"static_environment", "issues":environment["issues"]})
    blocked = []; blocked_stacks = []; suppressed_probes = []
    def forbid_io(event, args):
        if event in {"socket.connect", "socket.connect_ex", "socket.bind", "socket.sendto",
                     "socket.sendmsg", "socket.getaddrinfo", "subprocess.Popen", "os.system", "os.posix_spawn"}:
            frames = traceback.extract_stack(limit=12)
            # urllib3 catches this local IPv6 availability probe's OSError. Still
            # forbid the bind; record its suppression without treating it as phone I/O.
            local_probe = (event == "socket.bind" and len(args) > 1 and args[1] == ("::1", 0)
                           and any(f.name == "_has_ipv6" and Path(f.filename).as_posix().endswith("/urllib3/util/connection.py") for f in frames))
            if local_probe:
                suppressed_probes.append({"event":event, "address":["::1",0],
                                          "caller":"urllib3.util.connection._has_ipv6", "bind_executed":False})
            else:
                blocked.append(event)
                blocked_stacks.append("".join(traceback.format_list(frames)))
            raise PermissionError("No-device selftest prohibits " + event)
    sys.addaudithook(forbid_io)
    try:
        from .dvt_api import PmdDvtSDK
        from .rsd_route import load_owned_rsd
        sdk = PmdDvtSDK()  # imports/binds classes and checks fixed source; never connect/list_devices
        sdk.prepare_graphics()  # optional source contract and queue binding only
        sdk.prepare_network()  # optional RPC source contract; no sampler created
        from types import SimpleNamespace
        from pymobiledevice3.services.dvt.instruments.graphics import GraphicsService
        channel=SimpleNamespace()
        graphics_service=GraphicsService({"channel":channel})
        if graphics_service.events.maxsize!=8 or graphics_service.events.owner_channel is not channel:
            raise RuntimeError("Graphics queue binding is not bounded to its owned channel")
        owner = load_owned_rsd(None, sdk.budget)  # import/hooks only; never aopen or create a tunnel
        if owner.handle is not None or owner.service is not None:
            raise RuntimeError("Unexpected active resource in import-only check")
        remote_capability = {}
        if remote_pairing:
            from .remote_pairing import remote_pairing_runtime
            remote_capability["remote_pairing"] = remote_pairing_runtime()
        if blocked:
            raise RuntimeError("SDK import attempted prohibited I/O")
        return {"ok":True, "provenance":sdk.execution, "source_version":sdk.source_version,
                "data":{"kind":"no_device_sdk_import_selftest", "interpreter":sys.executable,
                        "sdk_source_contract":sdk.source_contract, "dependencies":owner.dependencies,
                        "static_source_checks":len(environment["source_checks"]),
                        "graphics_queue_items":graphics_service.events.maxsize,
                        "graphics_contract":sdk.graphics_contract,
                        "network_contract":sdk.network_contract,
                        "sdk_imported":True, "device_commands":False, "tunnel_opened":False,
                        "external_or_device_io_attempts":blocked, "suppressed_local_import_probes":suppressed_probes,
                        "real_device_validation":"not_run", **remote_capability}}
    except Exception as exc:
        capability = remote_pairing and isinstance(exc, TransportError)
        raise TransportError(exc.code if capability else "tool_unavailable",
            str(exc) if capability else "No-device SDK import selftest failed",
            evidence={"stage":"sdk_import", "error_type":type(exc).__name__, "details":str(exc)[:1024],
                      "blocked_io_attempts":blocked, "blocked_io_stacks":blocked_stacks,
                      "suppressed_local_import_probes":suppressed_probes,
                      "device_operation_requested":False,
                      **({"capability": exc.evidence} if capability and isinstance(exc.evidence, dict) else {})}) from exc
