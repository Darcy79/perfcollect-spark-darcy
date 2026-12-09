"""One operation per child process. Not launched by import/describe.

Input/output are bounded JSON, never a shell command; SDK stdout is redirected to stderr.
Only explicit USB RemotePairing preparation may create a pairing record.
A selected route may open a worker-owned userspace tunnel or borrow verified USB from local tunneld.
No DDI mount, developer-mode change, application launch or daemon lifecycle operations.
"""
import asyncio
import contextlib
import json
import sys
import traceback
import hashlib
from pathlib import Path

from .pmd_api import MAX_IPC_BYTES, PmdSDK, classify_error, perform_operation
from .transport import TransportError
from .capacity import capacity


REMOTE_PAIRING = "RemotePairing"
SELFTESTS = ("sdk_selftest", "remote_pairing_selftest")
DISCOVER_PAIRED = "discover_remote_pairing"
OBSERVE_SELECTED_USB = "observe_remote_pairing_usb"
PREPARE_SELECTED_USB = "prepare_remote_pairing_usb"


def _validate_route(request):
    remote = request.get("connection_type") == REMOTE_PAIRING
    if "remote_pairing_endpoint" in request and not remote:
        raise TransportError("protocol_error", "RemotePairing endpoint requires explicit RemotePairing selection")
    operation = request.get("operation")
    usb_discovery = operation in (OBSERVE_SELECTED_USB, PREPARE_SELECTED_USB)
    if "candidate_port" in request:
        port = request["candidate_port"]
        if not usb_discovery or type(port) is not int or not 1 <= port <= 65535:
            raise TransportError("protocol_error", "Candidate port requires a selected USB wireless operation and valid TCP port")
    if operation == DISCOVER_PAIRED or usb_discovery:
        if "remote_pairing_endpoint" in request or request.get("app_id") is not None:
            raise TransportError("protocol_error", "Endpoint discovery accepts no app or endpoint")
        if operation == DISCOVER_PAIRED and (not remote or request.get("device_id") is not None):
            raise TransportError("protocol_error", "Bonjour discovery requires RemotePairing and no device target")
        if usb_discovery and request.get("connection_type", "USB") != "USB":
            raise TransportError("protocol_error", "Operation requires the explicitly selected USB route")
        return
    if remote and operation not in ("prepare_device", "prepare_workspace", "apps", "remote_pairing_selftest"):
        raise TransportError("protocol_error", "Operation is unavailable for explicit RemotePairing endpoints")
    if operation == "remote_pairing_selftest" and not remote:
        raise TransportError("protocol_error", "RemotePairing selftest requires explicit RemotePairing selection")


async def dispatch(request, sdk):
    _validate_route(request)
    operation = request.get("operation")
    if operation == DISCOVER_PAIRED:
        from .remote_pairing_discovery import discover_bonjour
        data = await discover_bonjour()
    elif operation == OBSERVE_SELECTED_USB:
        from .remote_pairing_discovery import observe_selected_usb
        data = await observe_selected_usb(sdk, request.get("device_id"), candidate_port=request.get("candidate_port"))
    elif operation == PREPARE_SELECTED_USB:
        from .remote_pairing_discovery import prepare_selected_usb
        if request.get("cancel_path"):
            Path(request["cancel_path"] + ".phase").write_text("usb", encoding="ascii")
        data = await prepare_selected_usb(sdk, request.get("device_id"), candidate_port=request.get("candidate_port"))
    elif request.get("connection_type") == REMOTE_PAIRING:
        from .remote_pairing import prepare_remote_pairing
        if operation not in ("prepare_device", "prepare_workspace", "apps") or request.get("app_id") is not None:
            raise TransportError("protocol_error", "RemotePairing preparation accepts only a device target")
        data = await prepare_remote_pairing(sdk, serial=request.get("device_id"),
            endpoint=request.get("remote_pairing_endpoint"), with_apps=operation != "prepare_device")
    elif request.get("operation") in ("dvt_preflight", "dvt_sample"):
        from .dvt_api import perform_dvt_operation
        data = await perform_dvt_operation(request, sdk)
    else:
        data = await perform_operation(request, sdk)
    return {"ok": True, "provenance": sdk.execution, "source_version": sdk.source_version, "data": data}


async def dispatch_with_cancel(request, sdk):
    if not request.get("cancel_path"):
        return await dispatch(request, sdk)
    async def watch():
        while not Path(request["cancel_path"]).exists():
            await asyncio.sleep(.02)
    task, watcher = asyncio.create_task(dispatch(request, sdk)), asyncio.create_task(watch())
    try:
        await asyncio.wait((task, watcher), return_when=asyncio.FIRST_COMPLETED)
        if watcher.done() and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError as exc:
                raise TransportError("cancelled", "Worker received stop request and completed local finally; remote cleanup unknown",
                                     evidence=getattr(exc, "cleanup_evidence", None)) from exc
        return await task
    finally:
        for pending in (task, watcher):
            if not pending.done(): pending.cancel()
        await asyncio.gather(task, watcher, return_exceptions=True)


def _encode_result(result, limit):
    try:
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise TransportError("protocol_error", "SDK result cannot be represented as strict UTF-8 JSON") from exc
    if len(encoded) + 1 > limit:
        raise TransportError("budget_exceeded", "Full SDK result exceeds IPC budget; no entries truncated")
    return encoded


def response_bytes(result, limit, *, workspace=False):
    try:
        return _encode_result(result, limit)
    except TransportError as exc:
        error = exc
    if workspace and result.get("ok") is True and "app_catalog" in result["data"]:
        data = dict(result["data"])
        del data["app_catalog"]
        data["apps_error"] = {"code": error.code, "reason": str(error)}
        try:
            return _encode_result({**result, "data": data}, limit)
        except TransportError as exc:
            error = exc
    return _encode_result({"ok": False, "code": error.code, "reason": str(error)}, MAX_IPC_BYTES)


def main():
    output = sys.stdout
    ipc_limit = MAX_IPC_BYTES
    workspace = False
    try:
        raw = sys.stdin.buffer.read(65537)
        if len(raw) > 65536:
            raise TransportError("budget_exceeded", "Worker input exceeds 64KiB")
        request = json.loads(raw)
        if not isinstance(request, dict):
            raise TransportError("protocol_error", "Worker request must be an object")
        _validate_route(request)
        operation = request.get("operation")
        workspace = operation == "prepare_workspace" or (operation == "apps"
            and request.get("connection_type") == REMOTE_PAIRING)
        from .sysmon_profiles import validate_profile
        validate_profile(request.get("sysmon_profile","minimal"),batch_size=request.get("batch_size",1),
                         native_cpu_probe=request.get("native_cpu_probe",False))
        ipc_limit = capacity(request.get("sysmon_profile","minimal")).ipc
        with contextlib.redirect_stdout(sys.stderr):
            if operation in SELFTESTS:
                if (request.get("device_id") is not None or request.get("app_id") is not None
                        or "remote_pairing_endpoint" in request):
                    raise TransportError("protocol_error", "No-device selftest accepts no device/app/endpoint target")
                from .runtime_check import worker_selftest
                result = worker_selftest(remote_pairing=operation == "remote_pairing_selftest")
            elif operation in ("dvt_preflight", "dvt_sample"):
                if not isinstance(request.get("cancel_path"), str) or not request["cancel_path"]:
                    raise TransportError("protocol_error", "Production DVT operations require bounded runner cancellation channel")
                Path(request["cancel_path"] + ".phase").write_text("startup", encoding="ascii")
                from .dvt_api import PmdDvtSDK
                sdk = PmdDvtSDK()
            elif request.get("connection_type") == REMOTE_PAIRING and operation != DISCOVER_PAIRED:
                from .remote_pairing import RemotePairingPreparationSDK
                sdk = RemotePairingPreparationSDK(identity_only=operation == "prepare_device")
            else:
                sdk = PmdSDK()
            if operation not in SELFTESTS:
                result = asyncio.run(dispatch_with_cancel(request, sdk))
    except Exception as exc:
        trace = traceback.format_exc(limit=12)
        evidence = {**(exc.evidence if isinstance(exc,TransportError) and isinstance(exc.evidence,dict)
                       else getattr(exc, "dvt_evidence", {})),
                    "exception_type":type(exc).__name__, "exception_message":str(exc)[:2048],
                    "exception_message_omitted":len(str(exc))>2048,
                    "worker_traceback":trace[:32768], "traceback_omitted":len(trace)>32768,
                    "worker_traceback_sha256":hashlib.sha256(trace.encode("utf-8")).hexdigest()}
        result = {"ok": False, "code": classify_error(exc), "reason": str(exc) if isinstance(exc, TransportError)
                  else "SDK operation failed (see error_type)", "error_type": type(exc).__name__,
                  "error_evidence": evidence}
    encoded = response_bytes(result, ipc_limit, workspace=workspace)
    output.buffer.write(encoded + b"\n")
    output.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
