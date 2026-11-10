"""One read-only operation per child process. Not launched by import/describe.

Input/output are bounded JSON, never a shell command; SDK stdout is redirected to stderr.
No pairing, DDI, developer-mode change or application launch. Versioned DVT may
explicitly create its own no-root USB userspace tunnel; no external service adopted.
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


async def dispatch(request, sdk):
    if request.get("operation") in ("dvt_preflight", "dvt_sample"):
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
        workspace = request.get("operation") == "prepare_workspace"
        from .sysmon_profiles import validate_profile
        validate_profile(request.get("sysmon_profile","minimal"),batch_size=request.get("batch_size",1),
                         native_cpu_probe=request.get("native_cpu_probe",False))
        ipc_limit = capacity(request.get("sysmon_profile","minimal")).ipc
        with contextlib.redirect_stdout(sys.stderr):
            if request.get("operation") == "sdk_selftest":
                if request.get("device_id") is not None or request.get("app_id") is not None:
                    raise TransportError("protocol_error", "No-device selftest accepts no device/app target")
                from .runtime_check import worker_selftest
                result = worker_selftest()
            elif request.get("operation") in ("dvt_preflight", "dvt_sample"):
                if not isinstance(request.get("cancel_path"), str) or not request["cancel_path"]:
                    raise TransportError("protocol_error", "Production DVT operations require bounded runner cancellation channel")
                Path(request["cancel_path"] + ".phase").write_text("startup", encoding="ascii")
                from .dvt_api import PmdDvtSDK
                sdk = PmdDvtSDK()
            else:
                sdk = PmdSDK()
            if request.get("operation") != "sdk_selftest":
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
