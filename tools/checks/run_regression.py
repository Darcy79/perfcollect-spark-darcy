"""Run the same test groups locally and in CI. No installs, retries or device access."""
import argparse
from datetime import datetime
import os
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[2]
IOS_PATH = ("collector", "platforms/ios/src", "platforms/ios/tests")
IOS_TESTS = (
    "test_core", "test_workspace_apps", "test_network_source", "test_graphics_gpu",
    "test_continuous_sysmon_budget.HeaderTests", "test_sysmon_compact",
    "test_temperature_sidecar.TemperatureSidecarTests.test_two_second_committed_points_replay_and_seal_past_native_file_limit",
    "test_temperature_sidecar.TemperatureSidecarTests.test_reference_rejects_records_crossing_their_file_budget",
    "test_coreprofile_graphics.NativeRecordFilterTests",
    "test_coreprofile_graphics.OwnedCaptureTests.test_manual_entry_calls_native_batch_and_preserves_logical_record_positions",
)


def run_step(name, command, *, cwd=ROOT, pythonpath=()):
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    if pythonpath:
        env["PYTHONPATH"] = os.pathsep.join(str(ROOT / p) for p in pythonpath)
    print(f"[start] {name}", flush=True)
    start = time.perf_counter()
    result = subprocess.run(command, cwd=cwd, env=env)
    status = "pass" if result.returncode == 0 else f"FAIL exit={result.returncode}"
    print(f"[{status}] {name} ({time.perf_counter() - start:.2f}s)", flush=True)
    return result.returncode


def run_group(group):
    py = [sys.executable, "-B"]
    print(f"[{group}] Python {sys.version.split()[0]} · {sys.executable}", flush=True)
    if group == "core":
        discover = [*py, "-m", "unittest", "discover", "-s"]
        code = run_step("Public Python", [*discover, "tests", "-p", "test_*.py"])
        if code:
            return code
        code = run_step("Android adapter and recovery",
                        [*discover, "platforms/android/tests", "-p", "test_*.py"],
                        pythonpath=("collector",))
        return code or run_step("Metadata", [*py, "tools/check_consistency.py"])
    if group == "web":
        for script in ("test_nearest_cat.js", "test_frame_time_viewport.js", "test_network_status.js"):
            code = run_step(script, ["bun", "run", f"tests/frontend/{script}"])
            if code:
                return code
        return 0
    if group == "harmony":
        return run_step("HarmonyOS", [*py, "tools/verify.py", "--require-js"],
                        cwd=ROOT / "platforms/harmonyos")
    if group == "ios":
        verify = ("from platform_paths import platform_root; "
                  "from perfcollect.adapters.ios.ios_continuous_backend import verify_sources; "
                  "verify_sources(platform_root('ios'))")
        code = run_step("iOS source pins", [*py, "-c", verify], pythonpath=IOS_PATH)
        return code or run_step("iOS offline", [*py, "-m", "unittest", *IOS_TESTS], pythonpath=IOS_PATH)
    raise ValueError(group)


def installed_python(version):
    if version == f"{sys.version_info.major}.{sys.version_info.minor}":
        return sys.executable
    return subprocess.check_output(
        ["uv", "python", "find", "--system", "--offline", "--no-cache", "--no-python-downloads", version],
        text=True, encoding="utf-8", stderr=subprocess.STDOUT,
    ).strip()


def local_groups():
    python = installed_python("3.12")
    yield "core", python
    yield "web", python
    for version in ("3.10", "3.12", "3.14"):
        yield "harmony", python if version == "3.12" else installed_python(version)
    # Reuse the workbench's read-only selection of a prepared capture interpreter.
    sys.path.insert(0, str(ROOT / "collector"))
    try:
        from desktop_runtime import _capture_interpreter
        ios = _capture_interpreter(ROOT, os.environ.copy())
    finally:
        sys.path.pop(0)
    yield "ios", python if ios == sys.executable else ios


def run_local():
    # Keep the first failure even when a later diagnostic run succeeds.
    folder = ROOT / "docs-local/regression"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{datetime.now():%Y%m%d-%H%M%S-%f}.log"
    print(f"Log: {path}", flush=True)
    start = time.perf_counter()
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    with path.open("x", encoding="utf-8", buffering=1) as log:
        try:
            # Locate all interpreters before the long-running public test suite.
            groups = list(local_groups())
            for group, python in groups:
                command = [python, "-B", str(Path(__file__).resolve()), group]
                with subprocess.Popen(command, cwd=ROOT, env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                      errors="replace") as process:
                    for line in process.stdout:
                        print(line, end="", flush=True)
                        log.write(line)
                if process.returncode:
                    return process.returncode
            summary = f"[pass] All {len(groups)} local groups ({time.perf_counter() - start:.2f}s)"
            print(summary)
            print(summary, file=log)
        except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
            message = f"[FAIL] {error} {getattr(error, 'output', '')}"
            print(message, file=sys.stderr)
            print(message, file=log)
            return 1
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("group", nargs="?", choices=("core", "web", "harmony", "ios"),
                        help="Run one group with the current Python, or omit for the full local matrix")
    args = parser.parse_args(argv)
    return run_group(args.group) if args.group else run_local()


if __name__ == "__main__":
    # Legacy Windows consoles may not be able to display every test message.
    sys.stdout.reconfigure(errors="backslashreplace")
    raise SystemExit(main())
