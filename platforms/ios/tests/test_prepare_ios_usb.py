"""Exercise the Windows preparation transaction without changing user runtime state."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("powershell.exe")
DESKTOP_FIXTURE = r"""
function Get-DesktopHash([string]$Path) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { [BitConverter]::ToString($sha.ComputeHash([IO.File]::ReadAllBytes($Path))).Replace('-','').ToLowerInvariant() }
    finally { $sha.Dispose() }
}
function Resolve-DesktopUv([string]$RuntimeRoot) {
    Add-Content -LiteralPath $env:IOS_TEST_TRACE 'resolve'
    'fixture-uv.exe'
}
function Invoke-DesktopCommand([string]$Executable, [string[]]$Arguments) {
    if ($Executable -eq 'fixture-uv.exe') {
        if ($Arguments[1] -eq 'venv') {
            if ('--relocatable' -cnotin $Arguments -or '--managed-python' -cnotin $Arguments -or
                'cpython-3.12-windows-x86_64-none' -cnotin $Arguments) { throw 'Unexpected venv options' }
            Add-Content -LiteralPath $env:IOS_TEST_TRACE 'venv'
            $scripts = Join-Path $Arguments[-1] 'Scripts'
            [void][IO.Directory]::CreateDirectory($scripts)
            [IO.File]::WriteAllText((Join-Path $scripts 'python.exe'), 'new environment')
        } else {
            if ($Arguments[1] -ne 'pip' -or $Arguments[2] -ne 'sync' -or '--require-hashes' -cnotin $Arguments -or
                $Arguments[-1] -notlike '*requirements-windows-ios-py312.lock') { throw 'Unexpected sync options' }
            Add-Content -LiteralPath $env:IOS_TEST_TRACE 'sync'
            if ($env:IOS_TEST_FAULT -eq 'sync') { throw 'Fixture sync failure' }
        }
        return
    }
    $envDir = Split-Path -Parent (Split-Path -Parent $Executable)
    $where = if ((Split-Path -Leaf $envDir) -eq 'iu-312') { 'staging' } else { 'published' }
    Add-Content -LiteralPath $env:IOS_TEST_TRACE "gate:$where"
    if ($Arguments[0] -ne '-I' -or $Arguments[3] -notmatch 'worker_selftest' -or
        $Arguments[3] -notmatch 'import openpyxl') { throw 'Missing gate checks' }
    if ($env:IOS_TEST_FAULT -eq $where) { throw "Fixture $where gate failure" }
    'Fixture static gate passed.'
}
"""


@unittest.skipUnless(os.name == "nt" and POWERSHELL, "Windows PowerShell required")
class PrepareIosUsbTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        deployment = root / "platforms" / "ios" / "deployment"
        deployment.mkdir(parents=True)
        self.script = deployment / "prepare-ios-usb.ps1"
        shutil.copyfile(ROOT / "deployment" / self.script.name, self.script)
        lock = deployment / "requirements-windows-ios-py312.lock"
        lock.write_bytes(b"# Fixture lock\n")
        self.digest = hashlib.sha256(lock.read_bytes()).hexdigest()
        tools = root / "tools"
        tools.mkdir()
        (tools / "desktop_runtime.ps1").write_text(DESKTOP_FIXTURE, encoding="ascii")
        self.runtime_root = root / "local" / "PerfCollect" / "runtimes"
        self.runtime_root.mkdir(parents=True)
        self.runtime = self.runtime_root / "ios-py312"
        self.rollback = self.runtime_root / "ios-py312.rollback"
        self.stage = self.runtime_root / "iu-312"
        self.marker = self.runtime / "ready.sha256"
        self.python = self.runtime / "Scripts" / "python.exe"
        self.log = self.runtime_root / "ios-py312.prepare.log"
        self.trace = root / "trace.txt"
        self.env = dict(os.environ, LOCALAPPDATA=str(root / "local"), IOS_TEST_TRACE=str(self.trace))
        self.env.pop("IOS_TEST_FAULT", None)

    def prepare(self, *, fault=""):
        return subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(self.script)],
            env=dict(self.env, IOS_TEST_FAULT=fault), capture_output=True, text=True, errors="replace",
            timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
        )

    def old_runtime(self, digest):
        self.python.parent.mkdir(parents=True)
        self.python.write_text("old environment", encoding="ascii")
        self.marker.write_text(digest, encoding="ascii")

    def test_publish_gate_and_idempotence(self):
        first = self.prepare()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(Path(first.stdout.strip()), self.python)
        self.assertEqual(self.marker.read_text(), self.digest)
        self.assertEqual(self.trace.read_text().splitlines(), ["resolve", "venv", "sync", "gate:staging", "gate:published"])
        second = self.prepare()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self.trace.read_text().splitlines().count("sync"), 1)
        self.assertIn("Fixture static gate passed", self.log.read_text(encoding="utf-8"))

    def test_failures_preserve_old_runtime_and_allow_retry(self):
        old_digest = "0" * 64
        self.old_runtime(old_digest)
        for fault in ("sync", "staging", "published"):
            with self.subTest(fault=fault):
                result = self.prepare(fault=fault)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Preparation failed", self.log.read_text(encoding="utf-8"))
                self.assertEqual(self.marker.read_text(), old_digest)
                self.assertEqual(self.python.read_text(), "old environment")
                self.assertFalse(self.stage.exists())
                self.assertFalse(self.rollback.exists())
        retry = self.prepare()
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(self.marker.read_text(), self.digest)

    def test_recover_interrupted_publish_before_reusing_runtime(self):
        self.old_runtime(self.digest)
        self.runtime.rename(self.rollback)
        self.python.parent.mkdir(parents=True)
        self.python.write_text("interrupted environment", encoding="ascii")
        result = self.prepare(fault="sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.python.read_text(), "old environment")
        self.assertEqual(self.trace.read_text().splitlines(), ["gate:published"])
        self.assertFalse(self.rollback.exists())

    def test_parallel_install_lock_excludes_second_writer(self):
        lock = self.runtime_root / "ios-py312.install.lock"
        with lock.open("w+b"):
            self.assertNotEqual(self.prepare().returncode, 0)
            self.assertFalse(self.trace.exists())
            self.assertFalse(self.marker.exists())
        result = self.prepare()
        self.assertEqual(result.returncode, 0, result.stderr)
