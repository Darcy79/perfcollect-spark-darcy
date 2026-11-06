"""Synthetic IPC adversary. Never imports an SDK or opens a device."""
import json
import sys
import time

request = json.load(sys.stdin)
operation = request["operation"]
if operation == "hang" or (request.get("device_id") == "FAKE-HANG" and operation == "sample"):
    time.sleep(30)
elif operation == "flood_stdout":
    sys.stdout.buffer.write(b"x" * (2 * 1024 * 1024))
elif operation == "flood_stderr":
    sys.stderr.buffer.write(b"x" * (2 * 1024 * 1024))
elif operation == "invalid":
    print("this is not JSON")
elif operation == "exit":
    raise SystemExit(7)
elif operation == "denied":
    print(json.dumps({"ok": False, "code": "permission_denied", "reason": "synthetic permission denied"}))
else:
    app = request.get("app_id") or "invalid.perfcollect.fake"
    data = {"device": {"device_id": request.get("device_id"), "transport": request.get("connection_type", "USB").lower()},
            "lookup_result": {app: {"CFBundleIdentifier": app}},
            "lookup_options": {"ApplicationType": "User"},
            "devices": [], "evidence_kind": "synthetic IPC fake; no device data"}
    print(json.dumps({"ok": True, "provenance": "synthetic", "source_version": "fake-client/synthetic-v1", "data": data}))
