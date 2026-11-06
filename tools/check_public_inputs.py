"""Check Git publication candidates or the contents of a distribution ZIP."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import zipfile

from make_zip import IOS_DECODERS

ROOT = Path(__file__).resolve().parent.parent
DLLS = {f"platforms/ios/native/{name}/build/activity_decoder.dll": digest
        for name, digest in IOS_DECODERS.items()}
LOCAL_PARTS = {"docs-local", ".git", "output", "probe-output", "device_observed", ".venv-ios"}
IDENTIFIER = re.compile(rb"(?<![A-Za-z0-9])0000[0-9A-Fa-f]{4}-[0-9A-Fa-f]{16}(?![A-Za-z0-9])")


def check(name, raw, terms):
    path = PurePosixPath(name)
    if LOCAL_PARTS.intersection(path.parts) or path.name.endswith(".local.json"):
        return "local-only file"
    if "fixtures" in path.parts and path.name.startswith(("real_", "harmony_adapter_real.")):
        return "device record"
    if path.suffix.lower() == ".obj":
        return "object file"
    if path.suffix.lower() == ".dll":
        if DLLS.get(name) != hashlib.sha256(raw).hexdigest():
            return "unapproved native runtime"
    if IDENTIFIER.search(raw):
        return "device identifier"
    value = raw.decode("utf-8", errors="ignore").casefold()
    value = re.sub(r"\\u([0-9a-f]{4})", lambda m: chr(int(m[1],16)), value)
    value = value.replace(chr(92), "/")
    def matches(term):
        if len(term) <= 5 and term.isascii() and term.isalnum():
            # Short model names also occur inside unrelated hex literals.
            return re.search(r"(?<![a-z0-9])"+re.escape(term)+r"(?![a-z0-9])", value+" "+name.casefold())
        return term in value or term in name.casefold()
    if any(matches(term) for term in terms):
        return "local privacy term"
    return None


def git_inputs(staged):
    args = ["git","ls-files","--cached"] if staged else ["git","ls-files","-co","--exclude-standard"]
    paths = subprocess.check_output(args + ["-z"], cwd=ROOT).split(b"\0")
    for entry in filter(None, paths):
        name = entry.decode()
        if staged:
            yield name, subprocess.check_output(["git","show",":"+name],cwd=ROOT)
        elif (ROOT / name).is_file():
            yield name, (ROOT / name).read_bytes()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--staged",action="store_true",help="read the index rather than the worktree")
    group.add_argument("--zip",type=Path)
    args = parser.parse_args()
    rules = ROOT / "docs-local/privacy-review/private-terms.json"
    terms = [s.casefold().replace(chr(92), "/") for s in json.loads(rules.read_text(encoding="utf-8"))] if rules.is_file() else []
    def verify(items):
        count = 0
        failures = 0
        for name, raw in items:
            count += 1
            reason = check(name, raw, terms)
            if reason:
                failures += 1
                print(f"[BLOCK] {name}: {reason}")
        print(f"Checked {count} files; {failures} blocked; local term list {'loaded' if terms else 'absent'}.")
        return int(bool(failures))
    if args.zip:
        with zipfile.ZipFile(args.zip) as archive:
            entries = [name for name in archive.namelist() if not name.endswith("/")]
            prefixes = {name.partition("/")[0] for name in entries}
            if (len(prefixes) != 1 or not next(iter(prefixes)).startswith("perfcollect-cn-")
                    or any("/" not in name or "\\" in name or ".." in PurePosixPath(name).parts for name in entries)):
                print("[BLOCK] Unexpected distribution layout")
                return 1
            return verify((name.partition("/")[2], archive.read(name)) for name in entries)
    return verify(git_inputs(args.staged))

if __name__ == "__main__":
    sys.exit(main())
