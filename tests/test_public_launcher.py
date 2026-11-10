"""Exercise the real public batch entry with inert environment/CLI shims."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name=='nt','Windows batch entry')
class PublicLauncherTests(unittest.TestCase):
    def test_public_entry_routes_normal_ios_and_harmony_diagnostics(self):
        evidence=ROOT/'docs-local';evidence.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=evidence) as directory:
            root=Path(directory)/'public workspace';root.mkdir()
            (root/'collector').mkdir();(root/'tools').mkdir();shim=root/'shim';shim.mkdir()
            shutil.copy2(ROOT/'start_perfcollect.bat',root/'start_perfcollect.bat')
            (root/'tools/start_ios_workspace.ps1').write_text(
                "Set-Content -LiteralPath $env:PERFCOLLECT_TEST_OUTPUT -Value 'ios-public-environment'\nexit 0\n",encoding='utf-8')
            (shim/'uv.cmd').write_text('@echo off\r\n> "%PERFCOLLECT_TEST_OUTPUT%" echo %*\r\nexit /b 0\r\n',encoding='ascii')
            for mode,arg,expected in [('normal',None,'main.py --web'),
                                      ('ios',None,'ios-public-environment'),
                                      ('diagnostic','--harmony-diagnostics','collector/harmony_scenario_probe.py')]:
                with self.subTest(mode=mode):
                    env=os.environ.copy()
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
                    self.assertTrue(output.exists(),result.stdout.decode(errors='replace')+result.stderr.decode(errors='replace'))
                    self.assertIn(expected,output.read_text(encoding='utf-8-sig').strip())
            (root/'tools/start_ios_workspace.ps1').write_text("exit 7\n",encoding='ascii')
            env['PERFCOLLECT_IOS_SOURCE']='synthetic-not-a-device'
            failed=subprocess.run([os.environ.get('COMSPEC','cmd.exe'),'/d','/c',str(root/'start_perfcollect.bat')],
                                  cwd=root,env=env,input=b'\n',
                                  capture_output=True,timeout=20)
            self.assertEqual(failed.returncode,7)
