"""Build a Windows COFF DLL using the existing clang/lld, no CRT import library."""
import argparse,hashlib,subprocess
from pathlib import Path

def main():
 p=argparse.ArgumentParser();p.add_argument('--toolchain',required=True);p.add_argument('--output');p.add_argument('--ubsan-trap',action='store_true');a=p.parse_args()
 here=Path(__file__).resolve().parent;output=Path(a.output).resolve() if a.output else here/'build';output.mkdir(parents=True,exist_ok=True);bin=Path(a.toolchain)
 # stdout avoids a Windows sandbox/tool-specific direct output-open failure;
 # Python writes the exact binary bytes. No shell binary redirection or text codec.
 cmd=[str(bin/'clang.exe'),'--target=x86_64-pc-windows-msvc','-std=c11','-O2','-Wall','-Wextra','-Werror','-ffreestanding','-fno-builtin','-fno-stack-protector','-c',str(here/'activity_decoder.c'),'-o','-']
 if a.ubsan_trap:cmd[1:1]=['-fsanitize=undefined','-fsanitize-trap=undefined']
 result=subprocess.run(cmd,capture_output=True);assert result.returncode==0,result.stderr.decode(errors='replace');obj=output/'activity_decoder.obj';obj.write_bytes(result.stdout)
 cmd=[str(bin/'ld.lld.exe'),'-flavor','link','/dll','/noentry','/nodefaultlib','/noimplib','/machine:x64','/timestamp:0','/out:-',str(obj)]
 result=subprocess.run(cmd,capture_output=True);assert result.returncode==0,result.stderr.decode(errors='replace');assert result.stdout.startswith(b'MZ')
 dll=output/'activity_decoder.dll';dll.write_bytes(result.stdout);print(str(dll),len(result.stdout),hashlib.sha256(result.stdout).hexdigest())
if __name__=='__main__':main()
