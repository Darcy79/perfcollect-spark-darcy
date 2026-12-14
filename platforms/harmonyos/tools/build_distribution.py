"""Build an explicit source ZIP without captures, secrets or local artifacts."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
FIXED = ('README.md', 'CHANGELOG.md', 'pyproject.toml',
         'start_probe.bat')
FIXTURES = ('README.md',)


def distribution_files(root: Path) -> list[Path]:
    """Only explicit roots/extensions; no arbitrary fixture or local files."""
    root = root.resolve()
    paths = [root / name for name in FIXED]
    for folder in ('src/perfcollectharmony', 'tools', 'tests', 'tools/diagnostics',
                   'tools/validation', 'tools/research', 'tools/benchmarks'):
        paths.extend((root / folder).glob('*.py'))
    paths.extend(root / 'tests' / 'fixtures' / name for name in FIXTURES)
    for path in paths:
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
            raise ValueError(f'分发文件缺失或越界：{path}')
    return sorted(paths, key=lambda path: path.relative_to(root).as_posix())


def build_distribution(root: Path, output: Path) -> Path:
    root = root.resolve()
    files = distribution_files(root)
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']',
                      (root / 'src/perfcollectharmony/__init__.py').read_text(encoding='utf-8'), re.M)
    if not match:
        raise ValueError('无法读取项目版本')
    version = match.group(1)
    output = output.resolve()
    # Source ZIP only, Python/uv/hdc are supplied by the user's environment.
    # Do not publish over an old file or include machine state in the manifest.
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, prefix='.harmony-dist-', suffix='.zip', delete=False) as handle:
            temporary = Path(handle.name)
        manifest = {'version': version, 'format': 'source-zip', 'files': []}
        prefix = 'PerfCollectHarmony/'
        with zipfile.ZipFile(temporary, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            for path in files:
                name = path.relative_to(root).as_posix()
                data = path.read_bytes()
                # Fixed timestamps keep identical inputs reproducible.
                info = zipfile.ZipInfo(prefix + name, date_time=(2020, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, data)
                manifest['files'].append({'path': name, 'bytes': len(data),
                                          'sha256': hashlib.sha256(data).hexdigest()})
            info = zipfile.ZipInfo(prefix + 'distribution-manifest.json', date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, json.dumps(manifest, ensure_ascii=False, indent=2).encode('utf-8'))
        with temporary.open('r+b') as handle:
            os.fsync(handle.fileno())
        os.link(temporary, output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description='生成源码 ZIP（不包含采集数据或本机配置）')
    parser.add_argument('--out', type=Path, required=True, help='新 ZIP 文件路径；拒绝覆盖')
    args = parser.parse_args(argv)
    try:
        output = build_distribution(ROOT, args.out)
    except (OSError, ValueError) as exc:
        print(f'[ERROR] {exc}')
        return 2
    print(f'[PASS] {output}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
