# -*- coding: utf-8 -*-
"""打包「分发 zip」——包含桌面 EXE 启动器，不制作安装程序。

用法（在项目根目录执行）：
    python tools/make_zip.py                 # 版本号自动从 CHANGELOG.md 读取
    python tools/make_zip.py --version v72   # 手动指定版本号
    python tools/make_zip.py --out D:\\tmp    # 指定输出目录（默认 share/）
输出：<out>/perfcollect-cn-<版本>-<日期>.zip

桌面启动器与源码一同放入 zip，启动器按锁文件准备用户级运行环境。
打包使用仓内已审核的 EXE，不在打包过程中自动编译或发布。

包内不含：采集数据（collector/output/）、本机缓存、内部文档（AGENTS/CHANGELOG/
评估报告/需求梳理等）、测试目录、打包脚本自身。
"""

import hashlib
import json
import argparse
import datetime
from pathlib import Path
import os
import re
import struct
import sys
import zipfile

# 输出编码自保（2026-09-17）：GitHub Actions 的 Windows runner 上 stdout 是 cp1252，
# 直接 print 中文会抛 UnicodeEncodeError 让 CI 失败（本机 Python 默认 UTF-8 模式，看不出来）。
# 这里显式把 stdout/stderr 重配为 UTF-8；环境不支持时忽略，不影响打包功能。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 打进分发包的顶层目录 / 文件（相对项目根）
INCLUDE_DIRS = ["collector", "web", "sdk", "platforms/android",
                "platforms/ios/src", "platforms/ios/native", "platforms/ios/deployment",
                "platforms/harmonyos/src"]
INCLUDE_FILES = [
    "PerfCollect.exe",
    "tools/start_desktop.ps1",
    "tools/desktop_runtime.ps1",
    "tools/desktop_progress.ps1",
    "tools/desktop-requirements.lock",
    "tools/desktop_launcher/perfcollect.ico",
    "tools/start_ios_workspace.ps1",
    "platforms/__init__.py", "platforms/ios/run_ios.py", "platforms/ios/pyproject.toml",
    "platforms/harmonyos/deployment/windows-tool.json", "platforms/harmonyos/pyproject.toml", "platforms/harmonyos/README.md",
    "README.md", "使用教程-保姆级.md", "指标说明.md", "devices.md",
]
# 进包时改名（源文件 → 包内路径）
RENAME = {"分享说明.md": "先读我-使用说明.md"}

# 桌面启动器的哈希钉：EXE 为可复现构建（/timestamp:0）。
# 改动 launcher.c 或图标后必须重建 EXE 并同步更新本文件，否则打包与测试都会失败。
LAUNCHER_PINS = os.path.join(ROOT, "tools", "desktop_launcher", "artifact-pins.json")

# 排除规则
EXCLUDE_DIRS = {
    "docs-local", ".venv-ios", ".venv-ios-wireless", ".uv-cache", "probe-output", "work-pycache",
    "__pycache__", "tests", "output", ".git", ".github", "share", "build", "dist",
    "packaging", "staging", "installer_output", ".venv", "venv", ".idea",
}
EXCLUDE_FILES = {
    ".app_labels.json", "config.local.json", "AGENTS.md", "CHANGELOG.md", "架构设计.md",
    "UI优化建议.md", "代码评估与优化项目.md", "打包后操作流程与改动需求.md",
    "验证统计卡片.html",
}
EXCLUDE_PATTERNS = [
    re.compile(r"^harmony_adapter_real\."),
    re.compile(r"^real_"),
    re.compile(r".*\.obj$", re.IGNORECASE),
    re.compile(r"^项目评估与优化待办-.*\.md$"),
    re.compile(r"^评估报告-.*\.md$"),
    re.compile(r".*\.pyc$"),
    re.compile(r".*\.pyo$"),
    re.compile(r".*\.log$"),
    re.compile(r".*\.local\.json$"),
]


IOS_DECODERS = {
    "activity_decoder/build/activity_decoder.dll": "ff3b1fe6b7e38ff81055e101bca28914aa53b7b2ed411fdd29afae42274f7a27",
    "activity_decoder_continuous/build/activity_decoder.dll": "8732f020086a7e0c2bd38494c99deb60c511659716d1b85b6ddad5ee85caaab7",
    "activity_decoder_stream/build/activity_decoder.dll": "0f0937853274eafa71ede86d9d9f8646dd1f0aeb3f84248f68e875c7fcebdf3a",
    "sysmon_compact/build/sysmon_compact.dll": "febb08b2643fd70babc41dda425411d87b9daefb0463e4fe342eaeae0fa54383",
    "coreprofile_graphics/build/graphics_filter.dll": "4db2e3be800e1101d7f29bdc421216780a2dbc09f62f384261d834dd50328da4",
}


def _excluded(name, is_dir):
    if is_dir:
        return name in EXCLUDE_DIRS
    if name in EXCLUDE_FILES:
        return True
    return any(p.match(name) for p in EXCLUDE_PATTERNS)


def detect_version():
    """从 CHANGELOG.md 的状态头读当前版本（形如「## 当前状态（2026-09-17，v72）」）。"""
    try:
        with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as f:
            txt = f.read()
        m = re.search(r"当前状态（[^，]*，\s*(v[0-9.]+)\s*）", txt)
        if m:
            return m.group(1)
    except Exception:
        pass
    return "dev"


def _digest(path, text=False):
    from hashlib import sha256
    data = Path(path).read_bytes()
    if text:
        data = data.replace(b"\r\n", b"\n")
    return sha256(data).hexdigest()


def verify_advertised_ram_probe(directory):
    directory = Path(directory)
    source = directory / "PerfCollectAdvertisedRam.java"
    dex = directory / "advertised_ram.dex"
    try:
        manifest = json.loads((directory / "build-manifest.json").read_text(encoding="utf-8"))
        verified = (manifest["source"] == source.name
                    and manifest["source_sha256"] == _digest(source, text=True)
                    and manifest["artifacts"][dex.name] == {
                        "sha256": _digest(dex), "bytes": dex.stat().st_size})
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError("Android 运存探针缺少有效构建清单或文件") from exc
    if not verified:
        raise ValueError("Android 运存探针源码或 DEX 与构建清单不符，请运行 build_advertised_ram.py 重建并审核清单")


def launcher_pin_mismatches():
    """返回与 artifact-pins.json 不一致的构建输入；空列表表示一致。"""
    import json
    pins = json.loads(Path(LAUNCHER_PINS).read_text(encoding="utf-8"))
    inputs = {
        "PerfCollect.exe": _digest(os.path.join(ROOT, "PerfCollect.exe")),
        "launcher.c": _digest(os.path.join(ROOT, "tools", "desktop_launcher", "launcher.c"), text=True),
        "perfcollect.ico": _digest(os.path.join(ROOT, "tools", "desktop_launcher", "perfcollect.ico")),
    }
    return [name for name, digest in inputs.items() if pins.get(name) != digest]


def validate_desktop_launcher(data):
    """Reject malformed, console, non-x64, managed or unreviewed launcher artifacts."""
    try:
        pe = struct.unpack_from('<I', data, 0x3c)[0]
        valid = (data[:2] == b'MZ' and pe >= 64 and data[pe:pe+4] == b'PE\0\0'
                 and struct.unpack_from('<H', data, pe+4)[0] == 0x8664
                 and struct.unpack_from('<H', data, pe+20)[0] >= 240
                 and struct.unpack_from('<H', data, pe+24)[0] == 0x20b
                 and struct.unpack_from('<H', data, pe+24+68)[0] == 2
                 and struct.unpack_from('<I', data, pe+24+108)[0] >= 15
                 and struct.unpack_from('<II', data, pe+24+112+14*8) == (0, 0))
    except struct.error:
        valid = False
    if not valid:
        raise ValueError('PerfCollect.exe must be a native x64 Windows GUI PE (no console/CLR)')


def collect():
    """返回 [(源绝对路径, 包内相对路径)]，已按排除规则过滤。"""
    items = []
    for d in INCLUDE_DIRS:
        base = os.path.join(ROOT, d)
        if not os.path.isdir(base):
            raise FileNotFoundError(f"分发包缺少必需目录：{d}")
        for cur, dirs, files in os.walk(base):
            dirs[:] = [x for x in dirs if not _excluded(x, True) and not x.startswith("build-")]
            for fn in files:
                if _excluded(fn, False):
                    continue
                full = os.path.join(cur, fn)
                items.append((full, os.path.relpath(full, ROOT).replace("\\", "/")))
    # The native probe DLLs are reviewed runtime inputs, even though their
    # compiler output directories are otherwise excluded.
    if "platforms/ios/native" in INCLUDE_DIRS:
        from hashlib import sha256
        for decoder, digest in IOS_DECODERS.items():
            relative = f"platforms/ios/native/{decoder}"
            dll = Path(ROOT, relative)
            if sha256(dll.read_bytes()).hexdigest() != digest:
                raise ValueError(f"Unreviewed native runtime: {relative}")
            items.append((str(dll), relative))
    for f in INCLUDE_FILES:
        full = os.path.join(ROOT, f)
        if os.path.isfile(full):
            if f == 'PerfCollect.exe':
                validate_desktop_launcher(Path(full).read_bytes())
            items.append((full, f))
        else:
            raise FileNotFoundError(f"分发包缺少必需文件：{f}")
    for src, dst in RENAME.items():
        full = os.path.join(ROOT, src)
        if os.path.isfile(full):
            items.append((full, dst))
        else:
            print("  [warn] 缺少文件，跳过:", src)
    return items


def version_txt(version, n_files):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return (
        "PerfCollect-CN 分发包\n"
        "=================\n"
        "版本：%s\n"
        "打包时间：%s\n"
        "文件数：%d\n"
        "\n"
        "怎么跑起来（3 步）\n"
        "------------------\n"
        "1) 解压到任意路径（建议英文路径，如 D:\\perfcollect）\n"
        "2) 双击 PerfCollect.exe，首次选择被测系统或“仅工作台”，点击“一键准备环境”\n"
        "   无线采集：同一实时看板插线识别后点“一键转无线”，验证成功再拔线\n"
        "   只想看历史报告：在准备页点“查看历史报告”，不需要连手机\n"
        "3) 在窗口内选择设备和应用；历史报告单独在浏览器打开\n"
        "\n"
        "环境要求\n"
        "--------\n"
        "- 确认后才联网准备工作台和所选系统缺少的组件。\n"
        "- iOS：选择 iOS 后按提示准备 USB 环境；电脑需能通过 Apple 设备服务识别手机。\n"
        "- HarmonyOS：开启设备调试；未安装 HDC 时，在桌面准备页点击“一键准备环境”。\n"
        "- 仅「导出 XLSX」需要 openpyxl（桌面环境按锁定依赖准备）\n"
        "- Android：开启 USB 调试；未安装 ADB 时，在桌面准备页点击“一键准备环境”。\n"
        "\n"
        "数据位置\n"
        "--------\n"
        "collector\\output\\<时间戳>\\  —— jsonl 原始数据 + 自包含 HTML 报告\n"
        "全部本地保存，不上传云端。\n"
        "\n"
        "详细说明见包内：先读我-使用说明.md / 使用教程-保姆级.md / 指标说明.md\n"
        % (version, now, n_files)
    )


def check_integrity(paths):
    """返回处于低完整性的对象名；低完整性的 exe 会被 SmartScreen 拦下。"""
    import subprocess
    bad = []
    for path in paths:
        if not os.path.exists(path):
            continue
        try:
            out = subprocess.run(['icacls.exe', path], capture_output=True, text=True,
                                 encoding='utf-8', errors='replace').stdout
        except OSError:
            return []  # 没有 icacls 的环境（非 Windows）跳过
        if 'Low Mandatory Level' in out:
            bad.append(os.path.basename(path) or path)
    return bad


def main():
    ap = argparse.ArgumentParser(description="打包 PerfCollect-CN 分发 zip")
    ap.add_argument("--version", default=None, help="版本号（默认从 CHANGELOG 自动读取）")
    ap.add_argument("--out", default=None, help="输出目录（默认 项目根/share）")
    ap.add_argument("--build", type=int, default=0, help="单调递增的发布编号")
    ap.add_argument("--update-source", default="", help="HTTPS 地址或共享目录")
    args = ap.parse_args()
    if args.build < 0:
        ap.error("--build 不能为负数")

    try:
        verify_advertised_ram_probe(Path(ROOT, "platforms/android/probes"))
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    mismatch = launcher_pin_mismatches()
    if mismatch:
        raise SystemExit("启动器与 artifact-pins.json 不一致：" + "、".join(mismatch) +
                         "；请重建 PerfCollect.exe 并同步更新 tools/desktop_launcher/artifact-pins.json")

    low = check_integrity([ROOT, os.path.join(ROOT, "PerfCollect.exe")])
    if low:
        raise SystemExit("以下对象是低完整性，打出来的包会被 Windows 拦截：" + "、".join(low) +
                         "\n请先运行： powershell -NoProfile -ExecutionPolicy Bypass -File tools\\checks\\fix_integrity.ps1")

    version = args.version or detect_version()
    out_dir = args.out or os.path.join(ROOT, "share")
    date = datetime.datetime.now().strftime("%Y%m%d")
    top = "perfcollect-cn-%s" % version
    out_path = os.path.join(out_dir, "%s-%s.zip" % (top, date))

    if args.build:
        out_path = out_path[:-4] + f"-b{args.build}.zip"
        if os.path.exists(out_path):
            raise SystemExit("发布编号已经打包，请使用新编号或新的输出目录")
    items = collect()
    os.makedirs(out_dir, exist_ok=True)
    if os.path.exists(out_path):
        os.remove(out_path)

    vt = version_txt(version, len(items))
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        files = {}
        for full, rel in items:
            data = Path(full).read_bytes()
            z.writestr(f'{top}/{rel}', data)
            files[rel] = hashlib.sha256(data).hexdigest()
        files['版本.txt'] = hashlib.sha256(vt.encode('utf8')).hexdigest()
        receipt = dict(build=args.build, version=version, source=args.update_source, files=files)
        z.writestr(f'{top}/perfcollect-release.json', json.dumps(receipt, ensure_ascii=False))
        z.writestr("%s/版本.txt" % top, vt.encode("utf-8"))

    with zipfile.ZipFile(out_path) as z:
        validate_desktop_launcher(z.read(f'{top}/PerfCollect.exe'))

    if args.build:
        manifest = dict(build=args.build, version=version, package=Path(out_path).name,
                        sha256=hashlib.sha256(Path(out_path).read_bytes()).hexdigest())
        pending = Path(out_dir) / f'latest-{args.build}.tmp'
        pending.write_text(json.dumps(manifest), encoding='utf8')
        pending.replace(Path(out_dir) / 'latest.json')
    size_mb = os.path.getsize(out_path) / 1024 / 1024
    print("已生成分发包：")
    print("  %s" % out_path)
    print("  版本 %s · %d 个文件 · %.2f MB" % (version, len(items) + 1, size_mb))
    print()
    print("包内顶层结构：")
    seen = {}
    for _, rel in items:
        top_name = rel.split("/")[0]
        seen[top_name] = seen.get(top_name, 0) + 1
    for k in sorted(seen):
        print("  %-28s %d 个文件" % (k, seen[k]))
    print("  %-28s %d" % ("版本.txt", 1))
    print()
    print("确认不含采集数据：", "OK（无 collector/output/）"
          if not any(r.startswith("collector/output/") for _, r in items)
          else "!! 异常：包含 output/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
