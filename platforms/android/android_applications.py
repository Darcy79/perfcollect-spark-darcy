"""Android application discovery and label task/cache ownership; no HTTP dependency."""
import json
import os
import random
import threading
import time

from .android_workspace import ANDROID_CAPABILITIES

LABEL_RETRY_INTERVAL = 24 * 3600.0
_LABEL_SNAPSHOT_RECHECK_SECONDS = 15.0
DEFAULT_CACHE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "collector", ".app_labels.json")
_SCENE_APP_LABELS = {package: label for package, label, _, _ in ANDROID_CAPABILITIES.application_scenes}
# A retired service may still be writing when its replacement is attached.
# Serialize writers across service instances; readers use atomic snapshots.
_LABELS_FILE_LOCK = threading.Lock()


def _file_version(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


class AndroidApplications:
    def __init__(self, device_provider, queries_provider, cache_path=DEFAULT_CACHE):
        self.device_provider = device_provider
        self.queries_provider = queries_provider
        self.cache_path = cache_path
        self._lock = threading.Lock()
        self._labels_file_lock = _LABELS_FILE_LOCK
        self._labels_snapshot = (None, None, 0.0, {})
        self._label_retry_jitter = random.uniform(0, 3600)
        self._resolving = False
        self._abort_label = threading.Event()

    def abort(self):
        # Linearize cancellation with the final cache replacement only, never
        # with queries, JSON encoding or the temporary-file write.
        with self._lock:
            self._abort_label.set()

    def reset(self):
        with self._lock:
            self._abort_label.set()
            self._abort_label = threading.Event()
            self._resolving = False

    def list_device_apps(self, force=False, *, retry_failed=False):
        """adb 列出已装第三方应用（pm list packages -3 -f），尝试解析应用名（label）。

        已安装的场景应用优先显示平台声明名称。其他 label 从设备自带 aapt
        （部分 ROM 有 /system/bin/aapt）→ `aapt dump badging`
        解析 application-label；解析结果缓存到本地 .app_labels.json（按 serial 分 key）。
        无 aapt / 解析失败 → label 回退为包名（不影响点选切换）。

        包列表结果带 60s TTL 缓存，避免每次打开下拉/刷新都全量 pm list；
        force=True（?force=1，刷新按钮用）仅绕过包列表缓存。
        retry_failed=True 是显式操作：本次允许重试失败名称，不影响成功名称。
        """
        if type(retry_failed) is not bool:
            raise ValueError("retry_failed 必须是布尔值")
        adb = self.device_provider()
        if not adb:
            return {"ok": False, "apps": [], "error": "请先在页面连接手机并选择采集方式"}
        serial = adb.serial
        scanned, err = self.queries_provider().scan_apps(adb, force=force)
        if err:
            return {"ok": False, "apps": [], "error": err}
        # 浅拷贝条目：缓存里的 dict 是共享引用，本次响应会 pop 掉 apk，
        # 直接改缓存对象会导致下次请求 KeyError
        apps = [dict(a) for a in scanned]
        label_apps = [app for app in apps if app["pkg"] not in _SCENE_APP_LABELS]
        cache_path = os.path.abspath(self.cache_path)
        labels = self._load_app_labels(serial, cache_path=cache_path) if label_apps else {}
        # 需要解析的包：无缓存，或失败条目已过 24h 重试期。
        # 后台串行解析（adb 并发被 server 串行化，并行无效），
        # 本次下拉先显示包名，前端轮询自动刷新。
        retry_packages = frozenset(a["pkg"] for a in label_apps
                                  if retry_failed and a["apk"]
                                  and (self._normalize_label(labels.get(a["pkg"])) or {}).get("fail"))
        todo = [(a["pkg"], a["apk"]) for a in label_apps
                if a["apk"] and (a["pkg"] in retry_packages or self._need_resolve(labels.get(a["pkg"])))]
        # resolving = 后台是否正在解析（含上次请求已启动的线程）；
        # 不能只返回"本次是否启动"，否则后台在跑时前端会停止轮询。
        resolving = False
        started = False
        with self._lock:
            if todo and not self._resolving and self.device_provider() is adb and not self._abort_label.is_set():
                self._resolving = True
                threading.Thread(
                    target=self._resolve_labels_async,
                    args=(serial, todo, adb, self._abort_label, retry_packages),
                    kwargs={"cache_path": cache_path},
                    daemon=True,
                ).start()
                started = True
            resolving = self._resolving
        for a in apps:
            a.pop("apk", None)
            scene_label = _SCENE_APP_LABELS.get(a["pkg"])
            if scene_label is not None:
                a["label"] = scene_label
                a["label_source"] = "application_scene"
                continue
            entry = self._normalize_label(labels.get(a["pkg"])) or {}
            a["label"] = self._label_text(entry) or a["pkg"]
            if entry.get("source"):
                a["label_source"] = entry["source"]
            if entry.get("fail"):
                a["label_failure"] = {"reason": entry.get("reason", "cached_failure_reason_unknown"),
                                      "attempts": entry.get("attempts", [])}
        result = {"ok": True, "apps": apps, "resolving": resolving}
        if retry_failed:
            accepted = bool(retry_packages and started)
            result["failed_label_retry"] = {
                "accepted": accepted, "count": len(retry_packages) if accepted else 0,
                "reason": ("started" if accepted else "busy" if resolving else
                           "cancelled" if self._abort_label.is_set() else "no_failed_labels"),
            }
        return result

    def _label_expired(self, ts):
        """失败 label 是否到达重试时间（24h 基础间隔 + 随机抖动）。"""
        return (ts or 0) + LABEL_RETRY_INTERVAL + self._label_retry_jitter <= time.time()

    def _normalize_label(self, v):
        """把缓存条目归一化为 {label, fail, ts} dict；非法条目返回 None。

        兼容旧格式（裸 label 字符串）。
        """
        if isinstance(v, str):                      # 旧格式：裸 label 字符串
            return {"label": v}
        if not isinstance(v, dict):
            return None
        return v

    def _need_resolve(self, entry):
        """该包是否需要（重新）解析：无缓存，或失败条目已过重试期。"""
        e = self._normalize_label(entry)
        if e is None:
            return True
        if e.get("fail"):
            return self._label_expired(e.get("ts"))
        return not e.get("label")

    def _label_text(self, entry):
        """取条目可显示的 label；失败条目/无 label 返回 None（回退显示包名）。"""
        e = self._normalize_label(entry)
        if e and not e.get("fail") and e.get("label"):
            return e["label"]
        return None

    def _load_app_labels(self, serial, *, cache_path=None):
        """读上一次原子提交的快照；不等待后台临时文件的大写入。"""
        path = cache_path if cache_path is not None else os.path.abspath(self.cache_path)
        # Windows readers can prevent os.replace. Do not open the destination
        # while a writer owns it, and do not wait for that writer's large write.
        # Published snapshots are replaced wholesale, never mutated in place.
        if self._labels_file_lock.acquire(blocking=False):
            try:
                try:
                    version = _file_version(os.stat(path))
                    snapshot = self._labels_snapshot
                    # Recheck periodically even when an editor restores timestamps.
                    if (snapshot[:2] != (path, version)
                            or time.monotonic() - snapshot[2] >= _LABEL_SNAPSHOT_RECHECK_SECONDS):
                        for _ in range(2):
                            with open(path, encoding="utf-8") as f:
                                opened_version = _file_version(os.fstat(f.fileno()))
                                data = json.load(f)
                            current_version = _file_version(os.stat(path))
                            # On Windows, stat and fstat can report different ctime
                            # semantics. Compare ctime only between path observations.
                            if version == current_version and opened_version[:4] == version[:4]:
                                self._labels_snapshot = (path, version, time.monotonic(),
                                                         data if isinstance(data, dict) else {})
                                break
                            version = current_version
                        else:
                            self._labels_snapshot = (path, None, 0.0, {})
                except Exception:
                    self._labels_snapshot = (path, None, 0.0, {})
            finally:
                self._labels_file_lock.release()
        snapshot_path, _, _, data = self._labels_snapshot
        if snapshot_path != path or path != os.path.abspath(self.cache_path):
            return {}
        raw = data.get(serial, {})
        if not isinstance(raw, dict):
            return {}
        out = {}
        for k, v in raw.items():
            e = self._normalize_label(v)
            if e is not None:
                out[k] = e
        return out

    def _save_app_label(self, serial, pkg, entry, *, adb=None, abort=None, cache_path=None):
        """持久化单个包的 label 条目（锁内读-改-写 + 临时文件 + os.replace）。

        原子替换保证并发/轮询下不产生半截 JSON；失败保留旧文件不丢数据。
        后台任务携带原始设备/取消代次；取消与提交的线性化点为锁内replace。
        """
        path = cache_path if cache_path is not None else os.path.abspath(self.cache_path)

        def current():
            return path == os.path.abspath(self.cache_path) and (
                abort is None or (abort is self._abort_label and not abort.is_set()
                                  and self.device_provider() is adb))

        try:
            with self._labels_file_lock:
                if not current():
                    return
                data = {}
                try:
                    with open(path, encoding="utf-8") as f:
                        data = json.load(f)
                except Exception:
                    pass
                if not isinstance(data, dict):
                    data = {}
                cur = data.get(serial)
                cur = cur if isinstance(cur, dict) else {}
                cur[pkg] = entry
                data[serial] = cur
                tmp = path + ".tmp"
                # Compact encoding uses the JSON C encoder and writes once.
                # Keep immediate per-app atomic persistence and the read/merge
                # under the lock: batching could hide labels or lose results
                # when a device change cancels the old task.
                encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(encoded)
                try:
                    version = _file_version(os.stat(tmp))
                except OSError:
                    version = None
                with self._lock:
                    accepted = current()
                    if accepted:
                        os.replace(tmp, path)
                        # Tag the bytes we wrote, rather than an external replacement
                        # that might occupy the destination by the time we stat it.
                        self._labels_snapshot = (path, version, time.monotonic(), data)
                if not accepted:
                    # The writer lock also covers retired/new service instances,
                    # so this cannot remove another worker's temporary file.
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
        except Exception as e:
            print(f"[!] label 缓存写入失败 {pkg}: {e}", flush=True)

    def _resolve_labels_async(self, serial, todo, adb=None, abort=None, retry_packages=(), *, cache_path=None):
        """后台串行解析未缓存的应用名，每解析完一个立即持久化。

        成功写 {label, ts}，失败也写 {fail, ts}（带重试时间），避免每次
        打开下拉都对失败包重复昂贵的 unzip 解析。
        """
        adb = adb or self.device_provider()
        abort = abort or self._abort_label
        path = cache_path if cache_path is not None else os.path.abspath(self.cache_path)

        def cancelled():
            return (abort.is_set() or self.device_provider() is not adb
                    or path != os.path.abspath(self.cache_path))

        try:
            if cancelled():
                return
            labels = self._load_app_labels(serial, cache_path=path)
            queries = self.queries_provider()
            if cancelled():
                return
            aapt = queries.find_aapt(adb)
            for pkg, apk in todo:
                # 中止标志：看板停止采集时终止剩余解析（2026-08-21）
                if cancelled():
                    print("[-] label 解析已中止（采集停止）", flush=True)
                    break
                # 已解析成功 / 失败未到重试期 → 跳过（防止重复昂贵解析）
                cached = self._normalize_label(labels.get(pkg)) or {}
                forced = pkg in retry_packages and cached.get("fail")
                if not forced and not self._need_resolve(cached):
                    continue
                attempts = []
                lbl = ""
                source = None
                for candidate in ("aapt", "apk_base"):
                    if cancelled():
                        break
                    if candidate == "aapt" and not aapt:
                        attempts.append({"source": candidate, "reason": "not_available"})
                        continue
                    try:
                        diagnostic = {}
                        value = (queries.aapt_label(adb, aapt, apk, diagnostics=diagnostic)
                                 if candidate == "aapt" else queries.apk_label(
                                     adb, pkg, apk, diagnostics=diagnostic,
                                     cancelled=cancelled))
                        lbl = value.strip() if isinstance(value, str) else ""
                        attempt = {"source": candidate,
                                   "reason": "found" if lbl else diagnostic.get("reason", "empty_or_unreadable")}
                        for field in ("stage", "exception_type"):
                            if diagnostic.get(field):
                                attempt[field] = diagnostic[field]
                        attempts.append(attempt)
                    except Exception as e:
                        attempts.append({"source": candidate, "reason": "lookup_exception",
                                         "exception_type": type(e).__name__[:80]})
                    if lbl:
                        source = candidate
                        break
                if cancelled():
                    break
                if lbl:
                    entry = {"label": lbl, "ts": time.time(), "source": source, "attempts": attempts}
                    print(f"[+] 应用名解析: {pkg} = {lbl}", flush=True)
                else:
                    entry = {"fail": True, "ts": time.time(), "reason": "base_apk_label_unavailable",
                             "attempts": attempts}
                    print(f"[-] 应用名解析失败，24 小时后重试: {pkg}", flush=True)
                labels[pkg] = entry
                self._save_app_label(serial, pkg, entry, adb=adb, abort=abort, cache_path=path)
        except Exception:
            import traceback
            traceback.print_exc()
        finally:
            with self._lock:
                if self._abort_label is abort:
                    self._resolving = False

