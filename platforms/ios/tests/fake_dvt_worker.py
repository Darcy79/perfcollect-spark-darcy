"""Runs the actual worker protocol with an explicitly synthetic SDK facade."""
import sys
from perfcollectios import dvt_api
from perfcollectios.pmd_worker import main
from fake_dvt_sdk import FakeDvtSDK, FakeRsdSDK

mode = sys.argv[1] if len(sys.argv) > 1 else "normal"
def sdk_factory():
    if mode in ("ios26", "ios26hang", "ios18", "ios26observe", "ios26denied"):
        sdk = FakeRsdSDK(version="18.2" if mode == "ios18" else "26.0", hang=mode == "ios26hang",
                         debuggable=mode not in ("ios26observe", "ios26denied"),
                         fail="tap_permission" if mode == "ios26denied" else None)
    else:
        sdk = FakeDvtSDK(hang=mode == "hang", version="17.0" if mode == "ios17" else "16.7.10",
                         fail=mode if mode in ("queue_closed_stop", "sample_error_stop") else None)
    if len(sys.argv) > 2: sdk.start_marker = sys.argv[2]
    return sdk
dvt_api.PmdDvtSDK = sdk_factory
raise SystemExit(main())
