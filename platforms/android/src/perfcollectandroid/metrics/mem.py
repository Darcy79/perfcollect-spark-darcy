# -*- coding: utf-8 -*-
"""内存采集。

主口径 PSS（与 PerfDog 一致）：
  1) 优先 `/proc/<pid>/smaps_rollup`（Android 8+，一次 cat 毫秒级，Pss/Rss 同源双值）
  2) 失败回退 `dumpsys meminfo <pid>`，解析 App Summary 段的 TOTAL PSS / TOTAL RSS（同源）

同源优先减少时间错位；smaps 的驻留 Pss 与 dumpsys 含 Swap PSS 的 TOTAL PSS
含义不同。比较驻留范围时需从后者扣除 swap_pss_kb，不能断言原始 RSS >= PSS。
旧设备缺少 TOTAL RSS 时仍可能回退 /proc/status，保持既有兼容行为。
此前 PSS 来自 dumpsys、RSS 来自 /proc/status 双源不同步，实测 72.6% 样本出现
RSS < PSS 倒挂（2026-08-21 修复）。

dumpsys meminfo 执行较慢（~0.5s），内存采样建议节流（间隔 ≥2s，调用方控制）。
"""

import re
import time

# smaps_rollup：行首精确匹配（Pss_Anon/Pss_File/Pss_Shmem 以 Pss_ 前缀，不能误匹配）
_ROLLUP_RSS_RE = re.compile(r"^Rss:\s+(\d+)\s+kB", re.MULTILINE)
_ROLLUP_PSS_RE = re.compile(r"^Pss:\s+(\d+)\s+kB", re.MULTILINE)
# dumpsys meminfo App Summary 段：TOTAL PSS / TOTAL RSS（大小写不敏感）
_TOTAL_PSS_RE = re.compile(r"TOTAL\s+PSS:\s*([\d,]+)", re.IGNORECASE)
_TOTAL_RSS_RE = re.compile(r"TOTAL\s+RSS:\s*([\d,]+)", re.IGNORECASE)
# v64：App Summary 会单列 TOTAL SWAP PSS，而 **TOTAL PSS 是含 swap 的总量**。
# 进程被换出时会出现 PSS > RSS（实测 appbrand0：PSS 231MB / RSS 211MB / SWAP 141MB），
# 这是正常现象而非解析错误——data_health 的 rss_lt_pss 规则据此排除误报。
_TOTAL_SWAP_PSS_RE = re.compile(r"TOTAL\s+SWAP\s+PSS:\s*([\d,]+)", re.IGNORECASE)
# 最末兜底：旧版主表 TOTAL 行（带 kB 后缀，Android 14 主表 TOTAL 行不带 kB，
# 仅在 App Summary 段解析失败时兜底，误匹配风险已尽力压低）
_TOTAL_RE = re.compile(r"TOTAL\s+(\d+)\s+kB")
# 兜底：/proc/<pid>/status 的 VmRSS（仅当 dumpsys 也拿不到 RSS 时）
_VMRSS_RE = re.compile(r"VmRSS:\s+(\d+)\s+kB")

# dumpsys meminfo 执行较慢（~0.5s），两次真实采样的最小间隔（秒）
# 节流窗口内的 sample 返回空值（不采、不产生重复点），避免采样间隔被拖长
MIN_INTERVAL = 2.0
SMAPS_PERMISSION_RETRY_SECONDS = 60.0


def _kb(v):
    """去掉千分位逗号转 int。"""
    return int(v.replace(",", ""))


def parse_smaps_rollup(out):
    """解析 /proc/<pid>/smaps_rollup 输出。返回 {"pss_kb":.., "rss_kb":..} 或 None。"""
    m = _ROLLUP_PSS_RE.search(out)
    r = _ROLLUP_RSS_RE.search(out)
    if not m or not r:
        return None
    return {"pss_kb": _kb(m.group(1)), "rss_kb": _kb(r.group(1))}


def parse_meminfo(out):
    """解析 dumpsys meminfo 输出中的 TOTAL PSS / TOTAL RSS（大小写不敏感，全输出搜索）。

    返回 {"pss_kb":.., "rss_kb":..}（能拿到的字段），失败返回空 dict。

    ⚠️ 2026-08-24 真机回归：部分 Android 14 设备 的 App Summary 段内存在空行
    （"Unknown:" 与 "TOTAL PSS:" 之间），旧版按"段内第一个空行截断"会切掉 TOTAL 行，
    导致 v36 起 PSS 全空。改为全输出搜索——与 v35 实测有效的行为一致，同时大小写不敏感
    并补 TOTAL RSS（同源双值）。
    """
    res = {}
    mp = _TOTAL_PSS_RE.search(out)
    mr = _TOTAL_RSS_RE.search(out)
    if mp:
        res["pss_kb"] = _kb(mp.group(1))
    if mr:
        res["rss_kb"] = _kb(mr.group(1))
    ms = _TOTAL_SWAP_PSS_RE.search(out)
    if ms:
        res["swap_pss_kb"] = _kb(ms.group(1))
    return res


class MemCollector:
    def __init__(self, adb, pid_resolver, package="", min_interval=MIN_INTERVAL, *,
                 clock=time.monotonic):
        self.adb = adb
        self.pid_resolver = pid_resolver
        self.package = package
        self.min_interval = min_interval
        self._last_real_ts = None
        self._clock = clock
        self._smaps_denied = None  # (pid, monotonic retry deadline)

    def sample(self, ts):
        # 节流：距上次真实采样不足 min_interval 秒时，跳过本轮（返回空值）
        if self._last_real_ts is not None and (ts - self._last_real_ts) < self.min_interval:
            return {"pid": None, "pss_kb": None, "vmrss_kb": None, "throttled": True}
        self._last_real_ts = ts
        pid = self.pid_resolver.current_pid(ts)
        result = {"pid": pid, "pss_kb": None, "vmrss_kb": None, "swap_pss_kb": None}

        # Only an explicit denial for this device path suppresses another probe.
        # Keep a single PID so every observed target change invalidates the entry.
        if self._smaps_denied is not None:
            denied_pid, retry_at = self._smaps_denied
            if pid != denied_pid or self._clock() >= retry_at:
                self._smaps_denied = None
        if pid and self._smaps_denied is None:
            path = f"/proc/{pid}/smaps_rollup"
            try:
                out = self.adb.shell(["cat", path])
                smaps = parse_smaps_rollup(out)
            except Exception as error:
                out = str(error)
                smaps = None
            if smaps:
                result["pss_kb"] = smaps["pss_kb"]
                result["vmrss_kb"] = smaps["rss_kb"]
                return result
            if any(path in line and "permission denied" in line.lower() for line in out.splitlines()):
                self._smaps_denied = (pid, self._clock() + SMAPS_PERMISSION_RETRY_SECONDS)

        # 2) 回退 dumpsys meminfo（App Summary 同源解析）——仅当有 pid 时。
        #    pid 为 None（进程消失/解析失败）不得回退包名维度：dumpsys meminfo
        #    <package> 对多进程应用返回全部进程合计（微信可差一个量级），曲线上
        #    表现为假突跳（2026-09-11 修复）。宁可缺数，不采错数。
        if not pid:
            # v70：带上错误码（与 cpu.py 一致）——此前只返回空值，报告里被兜底归为
            # "该指标无值"，看不出是"进程没解析到"（run 20260911_162353 的 32 个
            # pid=None 点全被归到无值，用户无法判读）。有码才能区分原因。
            result["error"] = "no_pid"
            return result
        target = str(pid)
        try:
            out = self.adb.shell(["dumpsys", "meminfo", target])
        except Exception:
            # v70：读取失败带码（此前空值无码 → 报告里只能显示"该指标无值"）
            result["error"] = "read_fail"
            return result
        d = parse_meminfo(out)
        if d.get("pss_kb") is not None:
            result["pss_kb"] = d["pss_kb"]
        else:
            # 最末兜底：旧格式 TOTAL 行
            m2 = _TOTAL_RE.search(out)
            if m2:
                result["pss_kb"] = _kb(m2.group(1))
        if d.get("rss_kb") is not None:
            result["vmrss_kb"] = d["rss_kb"]
        elif pid:
            # dumpsys 拿不到 RSS（旧版输出无 TOTAL RSS 列）→ 兜底 /proc/status VmRSS
            try:
                s = self.adb.shell(["cat", f"/proc/{pid}/status"])
                mr = _VMRSS_RE.search(s)
                if mr:
                    result["vmrss_kb"] = int(mr.group(1))
            except Exception:
                pass
        # v70：拿到输出但两个兜底都没解析出 PSS → 视为读取失败（此前静默空值）
        if result["pss_kb"] is None:
            result["error"] = "read_fail"
        # v64：swap PSS 一并落盘，供 data_health 的 rss_lt_pss 规则区分"换出导致的
        # PSS>RSS（正常）"与"双源解析错位（异常）"
        result["swap_pss_kb"] = d.get("swap_pss_kb")
        return result
