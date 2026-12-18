"""Per-workspace history listing and file operations, independent of HTTP handlers."""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading

from perfcollect.storage.capture_storage import DETAILS_DIRECTORY, DETAIL_SUFFIXES, report_partition
from platform_capture import FORMAT, history_sample_count
from perfcollect.reports.report_zip import REPORT_ARTIFACT_SUFFIXES
from perfcollect.storage.run_lock import is_run_active


_REPORT_STAMP = re.compile(r"(?:^|_)(\d{8}_\d{6})\.jsonl$")
_DIR_STAMP = re.compile(r"(?:^|_)(\d{8}_\d{6})$")
_WINDOWS_RESERVED = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)", re.I)
_FAVORITE_SUFFIX = ".favorite"


def _is_report_sidecar(name):
    normalized = str(name).replace('\\','/')
    return (normalized.endswith(('.events.jsonl','.samples.jsonl','.native.jsonl'))
            or normalized.endswith('/owned-raw/segments.jsonl')
            or '/ios-fps-native/' in '/' + normalized
            or '/' + DETAILS_DIRECTORY + '/' in '/' + normalized
            or '/ios-continuous/' in '/' + normalized
            or '/_preparation/' in '/' + normalized)


def _is_point_line(line):
    """Match Android data_rows without decoding every metric in the catalogue."""
    if not line or line.isspace():
        return False
    if '"event"' not in line:
        return True
    try:
        row = json.loads(line)
    except ValueError:
        return False
    return isinstance(row, dict) and not row.get('event')


def report_run_id(relative_name):
    """优先从 JSONL 文件名、再从所属目录解析可验证的采集时间戳。"""
    filename = os.path.basename(relative_name)
    match = _REPORT_STAMP.search(filename)
    if not match:
        for part in reversed(relative_name.replace("\\", "/").split("/")[:-1]):
            match = _DIR_STAMP.search(part)
            if match:
                break
    if not match:
        return None
    stamp = match.group(1)
    try:
        datetime.strptime(stamp, "%Y%m%d_%H%M%S")
    except ValueError:
        return None
    return stamp


def clean_run_label(raw):
    """空字符串表示取消改名；纯空白及 Windows 非法目录名明确拒绝。"""
    if raw == "":
        return ""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("名称不能只有空白")
    # 保留旧 API 对混合非法字符和单纯尾部空格的处理。
    if re.search(r"[\\/:*?\"<>|\r\n]", raw):
        raw = raw.strip()
    else:
        raw = raw.lstrip()
    if raw.endswith((" ", ".")):
        raise ValueError("名称不能以空格或点结尾")
    label = re.sub(r"[\\:*?\"<>|\x00-\x1f]", "", raw)[:100]
    if not label.replace("/", "").strip() or label.endswith((" ", ".")):
        raise ValueError("名称无效")
    # 仅转换用户输入的标题分隔符，目录路径和时间戳由目录服务另行拼接。
    label = label.replace("/", "／")
    if _WINDOWS_RESERVED.match(label):
        raise ValueError("不能使用 Windows 保留名称")
    return label


def _scan(base):
    """Collect primary files, versions and favorites in a single directory walk."""
    files = []
    favorites = set()
    for root, directories, names in os.walk(base):
        # Skip segmented archives and preparation data even on a cold listing.
        directories[:] = [d for d in directories if d not in (
            'ios-fps-native', 'ios-continuous', '_preparation', DETAILS_DIRECTORY)]
        for fn in names:
            if fn.endswith(".jsonl" + _FAVORITE_SUFFIX):
                primary = os.path.join(root, fn[:-len(_FAVORITE_SUFFIX)])
                favorites.add(os.path.relpath(primary, base).replace("\\", "/"))
                continue
            if not fn.endswith(".jsonl"):
                continue
            fp = os.path.join(root, fn)
            if _is_report_sidecar(fp):
                continue
            try:
                st = os.stat(fp)
            except OSError:
                continue
            rel = os.path.relpath(fp, base).replace("\\", "/")
            files.append((rel, st.st_mtime_ns, st.st_size))
    return files, favorites


def _sample_summary(fp):
    """Count observations only. Metadata, target changes and backend events are not samples."""
    platform = "unknown"
    report_format = None
    with open(fp, encoding="utf-8") as stream:
        first = stream.readline()
        try:
            head = json.loads(first) if first else None
        except (ValueError, RecursionError):
            head = None
        if isinstance(head, dict) and head.get("event") == "meta":
            candidate = head.get("platform")
            if candidate in ("android", "ios", "harmonyos"):
                platform = candidate
            elif (candidate is None and head.get("schema_version") == 3
                  and head.get("fps_window_mode") == "preserved"
                  and head.get("metric_freshness_mode") == "sampled_at"):
                platform = "android"
            report_format = head.get("format")
        if report_format != FORMAT:
            points = int(_is_point_line(first)) + sum(map(_is_point_line, stream))
            return points, platform, report_format
    return history_sample_count(fp, head.get("session_id")), platform, report_format


class HistoryCatalog:
    """Keep catalog counts separate from the report body cache and the capture lock."""

    def __init__(self, output_dir, *, status_snapshot, invalidate_report):
        self.output_dir = os.path.abspath(output_dir)
        self._status_snapshot = status_snapshot
        self._invalidate_report = invalidate_report
        self._runs_lines = {}  # relative name -> mtime_ns, size, points, platform, format
        self._runs_lock = threading.Lock()
        self._rename_lock = threading.Lock()

    def report_path(self, name):
        """将用户给定的相对路径限制在 output 内，不接受穿越或绝对路径。"""
        if (not name or len(name) > 1024 or os.path.isabs(name)
                or any(part in ("", ".", "..") for part in
                       name.replace("\\", "/").split("/"))
                or ":" in name):
            return 400, None
        base = os.path.realpath(self.output_dir)
        path = os.path.realpath(os.path.join(base, name))
        if not path.startswith(base + os.sep):
            return 400, None
        if not os.path.exists(path):
            return 404, None
        return 200, path

    def set_favorite(self, name, favorite):
        if (not isinstance(name, str) or "\x00" in name or not name.endswith(".jsonl")
                or _is_report_sidecar(name) or type(favorite) is not bool):
            return 400, {"ok": False, "error": "请选择报告并指定收藏状态"}
        with self._rename_lock:
            code, resolved = self.report_path(name)
            if code != 200:
                return code, {"ok": False, "error": "报告路径无效或记录已不存在"}
            report = Path(self.output_dir).resolve() / name
            if report != Path(resolved) or not report.is_file():
                return 400, {"ok": False, "error": "请选择历史报告"}
            marker = Path(resolved + _FAVORITE_SUFFIX)
            try:
                if marker.is_symlink() or marker.is_dir():
                    return 409, {"ok": False, "error": "收藏标记路径无效"}
                if favorite:
                    try:
                        marker.touch(exist_ok=False)
                    except FileExistsError:
                        pass  # Repeating the same selection is idempotent.
                else:
                    marker.unlink(missing_ok=True)
            except OSError:
                return 409, {"ok": False, "error": "收藏状态保存失败，请检查目录权限"}
        return 200, {"ok": True, "favorite": favorite}

    def delete_run(self, name):
        with self._rename_lock:
            return self._delete_run(name)

    def _delete_run(self, name):
        code, resolved = self.report_path(name)
        if code != 200:
            return code, {"ok": False, "error": "报告路径无效或记录已不存在"}
        root = Path(self.output_dir).resolve()
        report = root / name
        if (report != Path(resolved) or report.suffix != ".jsonl"
                or not report.is_file() or _is_report_sidecar(name)):
            return 400, {"ok": False, "error": "请选择历史报告"}
        relative = report.relative_to(root).as_posix()
        stamp = report_run_id(relative)
        state = self._status_snapshot()
        if ((state.get("running") or state.get("phase") == "saving")
                and state.get("report_name", "") == relative
                or stamp and is_run_active(root, stamp, report_partition(relative))):
            return 409, {"ok": False, "error": "报告正在采集或保存"}
        folder = report.parent
        dedicated = (stamp and report.stem == "perfcollect_" + stamp
                     and (folder.name == stamp or folder.name.endswith("_" + stamp))
                     and (folder.parent == root or folder.parent.parent == root
                          and folder.parent.name in ("android", "ios", "harmonyos")))
        try:
            unique_session = dedicated and all(
                p == report or _is_report_sidecar(p.name) for p in folder.glob("*.jsonl"))
            artifacts = [report.with_suffix(s) for s in REPORT_ARTIFACT_SUFFIXES
                         if s != ".jsonl"]
            artifacts.append(report.with_suffix(".samples.jsonl.gz"))
            artifacts.append(Path(str(report) + _FAVORITE_SUFFIX))
            owned_dirs = []
            if unique_session:
                owned_dirs = [
                    p for p in folder.iterdir()
                    if p.name in (DETAILS_DIRECTORY, "ios-continuous", "ios-fps-native", "owned-raw")
                    or re.fullmatch(r"preparation-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", p.name)
                ]
            else:
                artifacts.extend(folder / DETAILS_DIRECTORY / (report.stem + s)
                                 for s in DETAIL_SUFFIXES)
            if any(p.resolve() != p for p in artifacts + owned_dirs):
                return 400, {"ok": False, "error": "报告附属文件路径无效"}
            # 主文件最后删除，附属文件被占用时记录仍可重新操作。
            for directory in owned_dirs:
                shutil.rmtree(directory)
            for artifact in artifacts:
                artifact.unlink(missing_ok=True)
            report.unlink()
            self._invalidate_report(report)
            if unique_session and not any(folder.iterdir()):
                folder.rmdir()
        except OSError:
            return 409, {"ok": False, "error": "删除失败，请检查文件占用及目录权限"}
        return 200, {"ok": True}

    def rename_run(self, name, newname):
        with self._rename_lock:
            return self._rename_run(name, newname)

    def _rename_run(self, name, newname):
        """有效时间戳报告移动目录；无时间戳的旧报告保留旁车改名。"""
        if (not name or not name.endswith(".jsonl")
                or _is_report_sidecar(name) or len(name) > 1024):
            return 400, {"ok": False, "error": "报告名称无效"}
        base = os.path.realpath(self.output_dir)
        fp = os.path.realpath(os.path.join(base, name))
        if not fp.startswith(base + os.sep):
            return 400, {"ok": False, "error": "报告路径无效"}
        if not os.path.isfile(fp):
            return 400, {"ok": False, "error": "报告文件不存在"}
        try:
            remark = clean_run_label(newname)
        except ValueError as exc:
            return 400, {"ok": False, "error": str(exc)}
        run_id = report_run_id(name)
        source_dir = os.path.dirname(fp)
        if not run_id or source_dir == base:
            # 没有可恢复目录名的老文件（含 output 顶层散落文件）沿用旁车，
            # 不迁移历史目录。空备注仅在用户主动提交时删除该份旁车。
            try:
                sidecar = fp + ".remark.txt"
                if remark:
                    fd, temporary = tempfile.mkstemp(
                        prefix=".remark-", suffix=".tmp",
                        dir=os.path.dirname(sidecar))
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8") as stream:
                            stream.write(remark)
                        os.replace(temporary, sidecar)
                    finally:
                        if os.path.exists(temporary):
                            os.remove(temporary)
                elif os.path.isfile(sidecar):
                    os.remove(sidecar)
                return 200, {"ok": True, "error": None, "name": name, "remark": remark}
            except OSError as exc:
                return 500, {"ok": False, "error": f"改名失败: {exc}"}

        partition = report_partition(os.path.relpath(fp, base))
        if is_run_active(base, run_id, partition):
            return 409, {"ok": False, "error": "采集中，请停止后再改名"}
        parent = os.path.realpath(os.path.dirname(source_dir))
        if not parent.startswith(base + os.sep) and parent != base:
            return 400, {"ok": False, "error": "报告目录路径无效"}
        target_name = (remark + "_" if remark else "") + run_id
        target_dir = os.path.join(parent, target_name)
        if os.path.normcase(target_dir) != os.path.normcase(source_dir):
            if os.path.lexists(target_dir):
                if not remark:
                    return 409, {"ok": False, "error": "原始目录名已被占用"}
                number = 2
                while os.path.lexists(target_dir):
                    target_name = f"{remark}({number})_{run_id}"
                    target_dir = os.path.join(parent, target_name)
                    number += 1
        else:
            target_dir = source_dir
        # 目录是唯一的事实来源。新报告不创建 remark.txt；旧旁车只在
        # 用户显式取消改名后清除，防止旧备注在原始目录名下重新显示。
        moved = target_dir != source_dir
        try:
            if moved:
                os.rename(source_dir, target_dir)
            if not remark:
                sidecar = os.path.join(target_dir, os.path.basename(fp) + ".remark.txt")
                if os.path.isfile(sidecar):
                    os.remove(sidecar)
        except OSError as exc:
            if moved and os.path.isdir(target_dir) and not os.path.exists(source_dir):
                try:
                    os.rename(target_dir, source_dir)
                except OSError:
                    pass
            return 500, {"ok": False, "error": f"改名失败: {exc}"}
        if moved:
            self._invalidate_report(fp)
        renamed = os.path.relpath(
            os.path.join(target_dir, os.path.basename(fp)), base).replace("\\", "/")
        shown = target_name[:-(len(run_id) + 1)] if target_name != run_id else ""
        return 200, {"ok": True, "error": None, "name": renamed, "remark": shown}

    def _counts(self, base, files, live):
        # Hold only the catalog lock for pruning, recount and snapshot. File operations
        # and the live capture path never wait for the global server lock during I/O.
        live_name = (live.get("report_name") if live.get("running")
                     and live.get("capture_format") == FORMAT else None)
        with self._runs_lock:
            alive = {rel for rel, _, _ in files}
            for rel in [r for r in self._runs_lines if r not in alive]:
                self._runs_lines.pop(rel, None)
            for rel, mtime_ns, size in files:
                if rel == live_name:
                    continue
                entry = self._runs_lines.get(rel)
                if entry and entry[0] == mtime_ns and entry[1] == size:
                    continue
                fp = os.path.join(base, rel.replace("/", os.sep))
                try:
                    summary = _sample_summary(fp)
                except Exception:
                    continue
                self._runs_lines[rel] = (mtime_ns, size, *summary)
            counts = self._runs_lines.copy()
        if live_name:
            # Never publish a transient in-flight count as the final on-disk count.
            counts[live_name] = (None, None, live.get("platform_samples", 0),
                                 live.get("platform"), FORMAT)
        return counts

    def list_runs(self):
        """List reports by capture timestamp, with unknown timestamps last."""
        base = os.path.realpath(self.output_dir)
        files, favorites = _scan(base)
        live = self._status_snapshot()
        active_name = (live.get("report_name") if live.get("running")
                       or live.get("phase") == "saving" else None)
        counts = self._counts(base, files, live)
        # 组响应（用锁外快照，remark 读取等文件 IO 不持锁）
        out = []
        for rel, mtime_ns, size in files:
            entry = counts.get(rel)
            if not entry:
                continue
            points = entry[2]
            fp = os.path.join(base, rel.replace("/", os.sep))
            run_id = report_run_id(rel)
            directory = os.path.basename(os.path.dirname(fp))
            remark = ""
            rp = fp + ".remark.txt"
            if os.path.isfile(rp):
                try:
                    with open(rp, encoding="utf-8") as remark_file:
                        remark = remark_file.read().strip()
                except Exception:
                    pass
            if run_id and directory.endswith("_" + run_id):
                remark = directory[:-(len(run_id) + 1)]
            out.append({
                "name": rel,
                "favorite": rel in favorites,
                "is_recording": rel == active_name,
                "platform": entry[3],
                "format": entry[4],
                "size_kb": round(size / 1024, 1),
                "points": points,
                "mtime": (datetime.strptime(run_id, "%Y%m%d_%H%M%S")
                          .strftime("%Y-%m-%d %H:%M:%S")) if run_id else "时间未知",
                "run_id": run_id,
                "timestamp_unknown": run_id is None,
                "remark": remark,
            })
        out.sort(key=lambda x: (x["run_id"] is not None, x["run_id"] or "", x["name"]),
                 reverse=True)
        return out
