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
DLLS = {f"platforms/ios/native/{relative}": digest
        for relative, digest in IOS_DECODERS.items()}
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
        # 单台设备的型号才是隐私信号；成批出现说明是公开的代际映射表。
        # 例：web/assets/app.js 收录 iPhone9..iPhone18 全部代号，属公开目录。
        if _is_public_device_catalog(raw, [term for term in terms if matches(term)]):
            return None
        return "local privacy term"
    return None


# 词表在 main() 里已 casefold，这里的机型正则也用全小写。
APPLE_MODEL = re.compile(r"^(?:iphone|ipad|ipod)\d+,\d+$")
APPLE_MODEL_IN_TEXT = re.compile(rb"\b(?:iPhone|iPad|iPod)\d+,\d+\b", re.IGNORECASE)
CATALOG_MIN_MODELS = 10


def _is_public_device_catalog(raw, hit_terms):
    """命中项若全是机型代号，且文件里成批出现同一族机型，视为公开目录。"""
    if not hit_terms or not all(APPLE_MODEL.fullmatch(term) for term in hit_terms):
        return False
    return len(set(APPLE_MODEL_IN_TEXT.findall(raw))) >= CATALOG_MIN_MODELS


def git_inputs(staged, changed_only=False):
    if changed_only:
        # 日常提交只看这次改动；发版前用 --staged-all 复检整棵树。
        listed = subprocess.check_output(["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
                                         cwd=ROOT).split(b"\0")
    else:
        args = ["git", "ls-files", "--cached"] if staged else ["git", "ls-files", "-co", "--exclude-standard"]
        listed = subprocess.check_output(args + ["-z"], cwd=ROOT).split(b"\0")
    for entry in filter(None, listed):
        name = entry.decode()
        if staged:
            yield name, subprocess.check_output(["git", "show", ":" + name], cwd=ROOT)
        elif (ROOT / name).is_file():
            yield name, (ROOT / name).read_bytes()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--staged", action="store_true",
                       help="check only the files staged in this commit (fast, for daily pushes)")
    group.add_argument("--staged-all", action="store_true",
                       help="check every tracked file in the index (slow, before a release)")
    group.add_argument("--zip", type=Path)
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
    if args.staged_all:
        return verify(git_inputs(True, changed_only=False))
    if args.staged:
        return verify(git_inputs(True, changed_only=True))
    return verify(git_inputs(False))

if __name__ == "__main__":
    sys.exit(main())
