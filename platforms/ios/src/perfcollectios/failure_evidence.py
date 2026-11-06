"""Bounded exception descriptions; no SDK imports or device operations."""
import hashlib
import traceback


def exception_evidence(exc):
    message = str(exc)
    trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__, limit=8))
    return {"exception_type": type(exc).__name__, "message": message[:1024],
            "message_omitted": len(message) > 1024, "traceback": trace[:8192],
            "traceback_omitted": len(trace) > 8192,
            "traceback_sha256": hashlib.sha256(trace.encode("utf-8")).hexdigest()}
