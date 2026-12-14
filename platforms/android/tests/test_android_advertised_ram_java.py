"""Exercise the actual one-shot Java entrypoint with Android API fixtures."""
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


# CI also discovers this test with only collector on PYTHONPATH.
_REPO_ROOT = str(Path(__file__).resolve().parents[3])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from tools.checks.dev_environment import find_jdk_bin


_JDK_BIN = find_jdk_bin()
_EXE_SUFFIX = ".exe" if os.name == "nt" else ""
_JAVAC = _JDK_BIN / f"javac{_EXE_SUFFIX}" if _JDK_BIN is not None else None
_JAVA = _JDK_BIN / f"java{_EXE_SUFFIX}" if _JDK_BIN is not None else None
_PROBE = Path(__file__).resolve().parents[1] / "probes" / "PerfCollectAdvertisedRam.java"
_ANDROID_CLASSES = {
    "android/content/Context.java": "package android.content; public class Context {}",
    "android/os/Handler.java": "package android.os; public class Handler {}",
    "android/os/Build.java": """package android.os;
public class Build {
    public static class VERSION { public static int SDK_INT = Integer.getInteger("api"); }
}""",
    "android/app/ActivityManager.java": """package android.app;
public class ActivityManager {
    ActivityManager(android.content.Context context, android.os.Handler handler) {}
    public static class MemoryInfo { public long advertisedMem; public long totalMem; }
    public void getMemoryInfo(MemoryInfo info) {
        if (Boolean.getBoolean("apiFailure")) throw new SecurityException();
        info.advertisedMem = Long.getLong("advertised", 0);
        info.totalMem = 7978528768L;
    }
}""",
}
_VENDOR_CLASS = """package miui.util;
public class HardwareInfo {
    public static long getTotalPhysicalMemory() { return 8589934592L; }
}"""


@unittest.skipUnless(_JAVAC and _JAVA, "JDK required for the Java entrypoint test")
class AndroidAdvertisedRamJavaTests(unittest.TestCase):
    def test_system_then_xiaomi_in_one_process_with_missing_source_handling(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            classes = root / "classes"
            classes.mkdir()
            sources = []
            for name, text in {
                **_ANDROID_CLASSES, "miui/util/HardwareInfo.java": _VENDOR_CLASS,
            }.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
                sources.append(str(path))
            subprocess.run(
                [_JAVAC, "-d", str(classes), str(_PROBE), *sources],
                check=True, capture_output=True, text=True, timeout=20,
            )
            cases = [
                (34, 12_000_000_000, False, "system 12000000000"),
                (34, 8_300_000_001, False, "system 8300000001"),
                (34, 0, False, "miui 8589934592"),
                (34, 8_000_000_000, True, "miui 8589934592"),
                (34, 999_000_000_000, False, "miui 8589934592"),
                (33, 12_000_000_000, False, "miui 8589934592"),
            ]

            def launch(api, advertised, api_failure):
                args = [
                    _JAVA, f"-Dapi={api}", f"-Dadvertised={advertised}",
                    f"-DapiFailure={str(api_failure).lower()}",
                    "-cp", str(classes), "PerfCollectAdvertisedRam",
                ]
                return subprocess.run(
                    args, check=True, capture_output=True, text=True, timeout=10,
                ).stdout.strip()

            for api, advertised, api_failure, expected in cases:
                with self.subTest(api=api, advertised=advertised, api_failure=api_failure):
                    self.assertEqual(
                        launch(api, advertised, api_failure), f"PERFCOLLECT_RAM_V1 {expected}",
                    )

            vendor = root / "miui/util/HardwareInfo.java"
            vendor.write_text(_VENDOR_CLASS.replace("long", "int").replace(
                "8589934592L", "8",
            ), encoding="utf-8")
            subprocess.run(
                [_JAVAC, "-d", str(classes), str(vendor)],
                check=True, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(launch(33, 0, False), "")
            (classes / "miui/util/HardwareInfo.class").unlink()
            self.assertEqual(launch(34, 0, False), "")
            self.assertEqual(launch(33, 0, False), "")
