"""Build the freestanding Windows x64 CoreProfile record filter with clang/lld."""
import argparse
import hashlib
from pathlib import Path
import subprocess


def binary_output(command):
    result = subprocess.run(command, capture_output=True)
    if result.returncode:
        raise SystemExit(result.stderr.decode(errors='replace'))
    return result.stdout


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--toolchain', required=True, type=Path)
    p.add_argument('--output', type=Path)
    p.add_argument('--ubsan-trap', action='store_true')
    args = p.parse_args()
    here = Path(__file__).resolve().parent
    output = (args.output or here / 'build').resolve()
    output.mkdir(parents=True, exist_ok=True)
    obj = output / 'graphics_filter.obj'
    dll = output / 'graphics_filter.dll'
    sanitizer = ['-fsanitize=undefined', '-fsanitize-trap=undefined'] if args.ubsan_trap else []
    obj.write_bytes(binary_output([
        str(args.toolchain / 'clang.exe'), '--target=x86_64-pc-windows-msvc',
        '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror', '-ffreestanding',
        '-fno-builtin', '-fno-stack-protector', *sanitizer, '-c',
        str(here / 'graphics_filter.c'), '-o', '-',
    ]))
    raw = binary_output([
        str(args.toolchain / 'ld.lld.exe'), '-flavor', 'link', '/dll', '/noentry',
        '/nodefaultlib', '/noimplib', '/machine:x64', '/timestamp:0', '/out:-', str(obj),
    ])
    if not raw.startswith(b'MZ'):
        raise SystemExit('lld did not emit a Windows PE image')
    dll.write_bytes(raw)
    print(dll, len(raw), hashlib.sha256(raw).hexdigest())


if __name__ == '__main__':
    main()
