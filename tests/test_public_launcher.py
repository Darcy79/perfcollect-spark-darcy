"""Exercise the real public batch entry with inert environment/CLI shims."""
import os
import hashlib
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time
import unittest

ROOT=Path(__file__).resolve().parents[1]
LLVM = Path(os.environ.get('PERFCOLLECT_LLVM_BIN') or
            Path(shutil.which('clang.exe') or r'C:\Program Files\LLVM\bin\clang.exe').parent)
HAS_LLVM = all((LLVM/name).is_file() for name in ('clang.exe', 'lld-link.exe', 'llvm-rc.exe'))


@unittest.skipUnless(os.name=='nt','Windows batch entry')
class PublicLauncherTests(unittest.TestCase):
    def test_committed_launcher_and_missing_exe_fallback(self):
        from tools.make_zip import collect, validate_desktop_launcher, launcher_pin_mismatches
        self.assertEqual(launcher_pin_mismatches(), [],
                         'PerfCollect.exe / launcher.c / 图标 与 artifact-pins.json 不一致：'
                         '改过源码或图标后需要重建 EXE 并更新 pins')
        binary = (ROOT/'PerfCollect.exe').read_bytes()
        validate_desktop_launcher(binary)
        pe = struct.unpack_from('<I', binary, 0x3c)[0]
        console = bytearray(binary)
        struct.pack_into('<H', console, pe+24+68, 3)
        for invalid in (b'', b'not an executable', binary[:80], bytes(console)):
            with self.subTest(size=len(invalid)):
                with self.assertRaises(ValueError):
                    validate_desktop_launcher(invalid)
        included = dict((rel, full) for full, rel in collect())
        for name in ('PerfCollect.exe', 'tools/start_desktop.ps1', 'tools/desktop_runtime.ps1',
                     'tools/desktop-requirements.lock', 'tools/desktop_launcher/perfcollect.ico'):
            self.assertIn(name, included)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'collector').mkdir()
            (root/'tools').mkdir()
            shutil.copy2(ROOT/'start_perfcollect.bat', root/'start_perfcollect.bat')
            (root/'tools/start_ios_workspace.ps1').write_text("Write-Output 'fallback-browser'\nexit 0\n")
            env = os.environ.copy()
            env['PERFCOLLECT_IOS_SOURCE'] = 'synthetic-not-a-device'
            result = subprocess.run([os.environ.get('COMSPEC', 'cmd.exe'), '/d', '/c',
                                     str(root/'start_perfcollect.bat')], env=env, input=b'\n',
                                    capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(b'fallback-browser', result.stdout)

    @unittest.skipUnless(HAS_LLVM, 'LLVM clang/lld-link/llvm-rc unavailable; CI requires the toolchain')
    def test_public_entry_routes_normal_ios_and_harmony_diagnostics(self):
        evidence=ROOT/'docs-local';evidence.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=evidence) as directory:
            root=Path(directory)/'public workspace';root.mkdir()
            (root/'local-app-data').mkdir()
            (root/'collector').mkdir();(root/'tools').mkdir();shim=root/'shim';shim.mkdir()
            shutil.copy2(ROOT/'start_perfcollect.bat',root/'start_perfcollect.bat')
            subprocess.run(['powershell.exe','-NoProfile','-ExecutionPolicy','Bypass','-File',
                str(ROOT/'tools/build_desktop_launcher.ps1'),'-OutputPath',str(root/'PerfCollect.exe'),'-TestArtifact'],
                check=True,capture_output=True,timeout=60)
            binary=(root/'PerfCollect.exe').read_bytes()
            pe=struct.unpack_from('<I',binary,0x3c)[0]
            self.assertEqual(binary[pe:pe+4],b'PE\0\0')
            self.assertEqual(struct.unpack_from('<H',binary,pe+24+68)[0],2)  # Windows GUI, not console.
            self.assertEqual(struct.unpack_from('<H',binary,pe+4)[0],0x8664)  # Native x64.
            self.assertEqual(struct.unpack_from('<II',binary,pe+24+112+14*8),(0,0))  # No CLR runtime.
            (root/'tools/start_desktop.ps1').write_text(
                "Set-Content -Encoding UTF8 -LiteralPath $env:PERFCOLLECT_TEST_OUTPUT -Value ('desktop-window:' + $PSScriptRoot)\n",
                encoding='utf-8')
            (root/'tools/start_ios_workspace.ps1').write_text(
                "Set-Content -LiteralPath $env:PERFCOLLECT_TEST_OUTPUT -Value 'ios-public-environment'\nexit 0\n",encoding='utf-8')
            (shim/'uv.cmd').write_text('@echo off\r\n> "%PERFCOLLECT_TEST_OUTPUT%" echo %*\r\nexit /b 0\r\n',encoding='ascii')
            for mode,arg,expected in [('desktop',None,'desktop-window'),
                                      ('normal','--browser','main.py --web'),
                                      ('ios','--browser','ios-public-environment'),
                                      ('diagnostic','--harmony-diagnostics','collector/harmony_scenario_probe.py')]:
                with self.subTest(mode=mode):
                    env=os.environ.copy()
                    env['PERFCOLLECT_LAUNCHER_QUIET']='1'
                    env['LOCALAPPDATA']=str(root/'local-app-data')
                    for key in ('PERFCOLLECT_IOS_PYTHON','PERFCOLLECT_IOS_SOURCE'):
                        env.pop(key,None)
                    if mode in ('ios','diagnostic'):
                        env['PERFCOLLECT_IOS_SOURCE']='synthetic-not-a-device'
                    output=root/(mode+'.txt');env['PERFCOLLECT_TEST_OUTPUT']=str(output)
                    env['PATH']=str(shim)+os.pathsep+env['PATH']
                    command=[os.environ.get('COMSPEC','cmd.exe'),'/d','/c',str(root/'start_perfcollect.bat')]
                    if arg:command.append(arg)
                    result=subprocess.run(command,cwd=root,env=env,input=b'\n',capture_output=True,timeout=20)
                    self.assertEqual(result.returncode,0,result.stderr.decode(errors='replace'))
                    if mode == 'desktop':
                        deadline=time.monotonic()+20
                        while not output.exists() and time.monotonic()<deadline:
                            time.sleep(.1)
                    self.assertTrue(output.exists(),result.stdout.decode(errors='replace')+result.stderr.decode(errors='replace'))
                    self.assertIn(expected,output.read_text(encoding='utf-8-sig').strip())
                    if mode == 'desktop':
                        self.assertIn(str(root/'tools'),output.read_text(encoding='utf-8-sig'))
            (root/'tools/start_ios_workspace.ps1').write_text("exit 7\n",encoding='ascii')
            env['PERFCOLLECT_IOS_SOURCE']='synthetic-not-a-device'
            failed=subprocess.run([os.environ.get('COMSPEC','cmd.exe'),'/d','/c',str(root/'start_perfcollect.bat'),'--browser'],
                                  cwd=root,env=env,input=b'\n',
                                  capture_output=True,timeout=20)
            self.assertEqual(failed.returncode,7)
            # A valid prepared runtime bypasses PowerShell. A stale lock cannot.
            lock=root/'tools/desktop-requirements.lock';lock.write_bytes(b'fixture-lock')
            digest=hashlib.sha256(lock.read_bytes()).hexdigest()
            runtime=root/'local-app-data/PerfCollect/runtimes'/('desktop-py312-'+digest[:12])
            (runtime/'Scripts').mkdir(parents=True)
            (runtime/'ready.sha256').write_text(digest)
            llvm=LLVM
            source=root/'runtime.c';source.write_text('__declspec(dllimport) void ExitProcess(unsigned long); void entry(void){ExitProcess(73);}')
            definition=root/'runtime.def';definition.write_text('LIBRARY kernel32.dll\nEXPORTS\nExitProcess\n')
            for command in ([str(llvm/'lld-link.exe'),'/dll','/noentry','/machine:x64',f'/def:{definition}',f'/out:{root}/stub.dll',f'/implib:{root}/kernel32.lib'],
                            [str(llvm/'clang.exe'),'--target=x86_64-pc-windows-msvc','-ffreestanding','-c',str(source),'-o',str(root/'runtime.obj')],
                            [str(llvm/'lld-link.exe'),'/entry:entry','/subsystem:windows','/nodefaultlib',f'/out:{runtime}/Scripts/pythonw.exe',str(root/'runtime.obj'),str(root/'kernel32.lib')]):
                subprocess.run(command,check=True,capture_output=True,timeout=30)
            result=subprocess.run([str(root/'PerfCollect.exe')],env=env,capture_output=True,timeout=15)
            self.assertEqual(result.returncode,73)
            (runtime/'ready.sha256').write_text('stale')
            result=subprocess.run([str(root/'PerfCollect.exe')],env=env,capture_output=True,timeout=15)
            self.assertEqual(result.returncode,0)
            bootstrap=subprocess.run(['powershell.exe','-NoProfile','-ExecutionPolicy','Bypass','-File',
                str(ROOT/'tests/desktop_runtime_checks.ps1'),'-PublicRoot',str(ROOT),'-ScratchRoot',str(root)],
                capture_output=True,timeout=30)
            self.assertEqual(bootstrap.returncode,0,bootstrap.stdout.decode(errors='replace')+bootstrap.stderr.decode(errors='replace'))
