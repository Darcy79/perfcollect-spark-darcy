"""Read-only static gate for the CURRENT interpreter; never import SDK or spawn workers."""
import hashlib
import importlib.machinery
import importlib.metadata as metadata
from pathlib import Path
import platform
import re
import struct
import sys

from .core import VERSION
from .sdk_contract import contract


def _host():
    return {"system": platform.system(), "windows_build": sys.getwindowsversion().build
            if hasattr(sys, "getwindowsversion") else None,
            "python_version": list(sys.version_info[:3]), "python": sys.version,
            "executable": sys.executable, "prefix": sys.prefix, "base_prefix": sys.base_prefix,
            "implementation": platform.python_implementation(), "machine": platform.machine(),
            "bits": struct.calcsize("P") * 8, "frozen": bool(getattr(sys, "frozen", False))}


def _sdk_origin():
    # Root only: find_spec on dotted SDK children could import their parent.
    spec = importlib.machinery.PathFinder.find_spec("pymobiledevice3", sys.path)
    return spec.origin if spec else None


def diagnose_environment(*, additional_requirements=()):
    """Inspect metadata and source bytes in this interpreter, without executing SDK.

    ok/static_ready mean static checks passed, never that SDK imports, drivers,
    device permissions or a capture work. Invoke inside the public launch context.
    Missing metadata, drift, shadowing or unevaluated dependencies fail closed.
    """
    if isinstance(additional_requirements, str):
        raise ValueError("additional_requirements must be a sequence of requirement strings")
    additional_requirements = tuple(additional_requirements)
    if len(additional_requirements) > 32 or any(not isinstance(r, str) or not 0 < len(r) <= 1024
                                             for r in additional_requirements):
        raise ValueError("At most 32 nonempty additional requirements, <=1024 characters each")
    host = _host(); issues = []; distributions = {}; packages = {}
    def issue(code, **details):
        item = {"code": code, **details}
        if item not in issues: issues.append(item)
    def distribution(name):
        key = re.sub(r"[-_.]+", "-", name).lower()
        if key not in distributions:
            try: distributions[key] = metadata.distribution(name)
            except metadata.PackageNotFoundError: distributions[key] = None
            except (OSError, ValueError) as exc:
                distributions[key] = None
                issue("distribution_metadata_unreadable", name=name, error_type=type(exc).__name__)
        return distributions[key]
    if tuple(host["python_version"]) < (3, 11): issue("unsupported_python", required=">=3.11")
    if host["system"] != "Windows" or type(host["windows_build"]) is not int or host["windows_build"] < 19045:
        issue("unsupported_windows", required="Windows NT build>=19045")
    if not host["executable"] or not Path(host["executable"]).is_file(): issue("worker_executable_missing")
    if host["frozen"]: issue("frozen_worker_unsupported")
    source_parent = Path(__file__).resolve().parent.parent
    if not (source_parent / "perfcollectios/pmd_worker.py").is_file(): issue("worker_source_missing")
    sdk = distribution("pymobiledevice3"); pytcp = distribution("pmd-pytcp")
    for name, dist, required in (("pymobiledevice3", sdk, "==11.32.0"), ("pmd-pytcp", pytcp, ">=0.3.7,<0.4 stable 0.3.patch")):
        version = dist.version if dist else None
        packages[name] = {"installed": dist is not None, "version":version, "required":required,
                          "location":str(dist.locate_file("")) if dist else None}
        if dist is None: issue("required_distribution_missing", name=name)
    if sdk and sdk.version != "11.32.0": issue("sdk_version_mismatch", installed=sdk.version, required="11.32.0")
    if pytcp:
        parsed = re.fullmatch(r"0\.3\.(\d+)", pytcp.version) if isinstance(pytcp.version, str) else None
        if parsed is None or int(parsed[1]) < 7:
            issue("pytcp_version_mismatch", installed=pytcp.version, required=">=0.3.7,<0.4 stable 0.3.patch")
    origin = _sdk_origin()
    if sdk:
        expected_init = Path(sdk.locate_file("pymobiledevice3/__init__.py"))
        if not origin or not str(origin).endswith(".py") or Path(origin).resolve() != expected_init.resolve():
            issue("sdk_import_resolution_mismatch", metadata_source=str(expected_init), resolved_origin=origin)
    elif origin:
        issue("sdk_source_without_distribution_metadata", resolved_origin=origin)
    source_checks = []
    for manifest_name in ("sdk_contract_11_32_0.json", "sdk_contract_rsd_11_32_0.json", "sdk_contract_graphics_11_32_0.json", "sdk_contract_network_11_32_0.json"):
        for module, expected in contract(manifest_name)["modules"].items():
            check = {"module":module, "expected_sha256":expected["sha256"], "expected_bytes":expected["bytes"],
                     "status":"not_inspected_distribution_missing", "actual_sha256":None}
            if sdk:
                file = Path(sdk.locate_file(expected["path"]))
                check["path"] = str(file)
                try:
                    with file.open("rb") as stream: raw = stream.read(expected["bytes"] + 1)
                    check["actual_sha256"] = hashlib.sha256(raw).hexdigest()
                    check["status"] = "matched" if len(raw) == expected["bytes"] and check["actual_sha256"] == expected["sha256"] else "drift"
                except OSError as exc:
                    check.update(status="unreadable", error_type=type(exc).__name__)
                if check["status"] != "matched": issue("sdk_source_contract_failed", module=module, status=check["status"])
            source_checks.append(check)
    dependency_checks = []; evaluator = {"available":False}
    try:
        # packaging is itself an SDK dependency. It parses metadata, not SDK code.
        from packaging.requirements import Requirement
        from packaging.specifiers import SpecifierSet
        from packaging.markers import default_environment
        evaluator = {"available":True, "name":"packaging", "version":metadata.version("packaging")}
    except (ImportError, metadata.PackageNotFoundError):
        issue("dependency_evaluator_unavailable", required="packaging")
    else:
        queue = [(r, "root") for r in ("pymobiledevice3==11.32.0", "pmd-pytcp>=0.3.7,<0.4", *additional_requirements)]
        visited = set(); index = 0; expanded = 0
        environment = default_environment()
        while index < len(queue):
            if index >= 2048 or expanded >= 256:
                issue("dependency_graph_budget_exceeded"); break
            raw_requirement, parent = queue[index]; index += 1
            check = {"requirement":raw_requirement, "parent":parent}
            dependency_checks.append(check)
            try:
                if len(raw_requirement) > 4096: raise ValueError("Requirement too long")
                req = Requirement(raw_requirement)
                # The queued requirement has already had its parent's extras marker evaluated.
                if parent == "root" and req.marker and not req.marker.evaluate({**environment, "extra":""}):
                    check["status"] = "not_applicable"; continue
                dist = distribution(req.name)
                check.update(name=req.name, installed_version=dist.version if dist else None)
                if dist is None:
                    check["status"] = "missing"; issue("dependency_missing", name=req.name); continue
                if req.url:
                    check["status"] = "direct_url_origin_unverified"
                    issue("dependency_direct_url_unverified", name=req.name)
                elif not req.specifier.contains(dist.version, prereleases=True):
                    check["status"] = "version_mismatch"
                    issue("dependency_version_mismatch", name=req.name, requirement=str(req.specifier), installed=dist.version)
                else: check["status"] = "metadata_satisfied"
                key = (re.sub(r"[-_.]+", "-", req.name).lower(), tuple(sorted(req.extras)))
                if key in visited: continue
                visited.add(key); expanded += 1
                requires_python = dist.metadata.get("Requires-Python")
                if requires_python and not SpecifierSet(requires_python).contains(".".join(map(str, host["python_version"])), prereleases=True):
                    issue("dependency_python_mismatch", name=req.name, requires_python=requires_python)
                for child in dist.requires or ():
                    child_req = Requirement(child)
                    if child_req.marker and not any(child_req.marker.evaluate({**environment,"extra":extra})
                                                    for extra in {"", *req.extras}): continue
                    if len(queue) >= 2048:
                        issue("dependency_graph_budget_exceeded"); break
                    queue.append((child, req.name))
            except (ValueError, TypeError, OSError) as exc:
                check["status"] = "metadata_error"
                issue("dependency_metadata_invalid", parent=parent, error_type=type(exc).__name__)
    ok = not issues
    return {"contract_version":"ios-static-environment-v1", "adapter_version":VERSION,
            "ok":ok, "static_ready":ok, "status":"static_checks_passed" if ok else "environment_blocked",
            "host":host, "packages":packages, "sdk_resolved_origin":origin, "source_checks":source_checks,
            "dependency_evaluator":evaluator, "dependency_checks":dependency_checks, "issues":issues,
            "worker":{"command":[sys.executable,"-m","perfcollectios.pmd_worker"], "same_interpreter":True,
                      "pythonpath_prepend":str(source_parent), "started":False,
                      "path_note":"Worker prepends adapter source to inherited PYTHONPATH; arbitrary parent sys.path edits are not propagated",
                      "scope":"current interpreter only; PATH tools or another venv do not satisfy this gate"},
            "sdk_imported_by_diagnostic":False, "sdk_import_tested":False, "worker_started":False,
            "device_commands":False, "installation_or_network":False,
            "not_checked":["SDK/C-extension import and DLL loading", "Worker subprocess import execution", "Apple driver/usbmux service operation",
                           "pairing, Developer Mode, DDI, RSD service permission", "device/WeChat capture"],
            "limits":{"distributions":256, "dependency_edges":2048,
                      "sdk_source_read":"expected bytes+1 per reviewed module", "scope":"metadata graph/output; not whole-process RAM"}}
