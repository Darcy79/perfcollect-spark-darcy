"""AST/hash check of already downloaded source; never imports/executes SDK code."""
import argparse
import ast
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from perfcollectios.sdk_contract import contract


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-root", type=Path, required=True, help="Nested SDK checkout or prior flat review directory")
    parser.add_argument("--manifest", default="sdk_contract_11_32_0.json", choices=("sdk_contract_11_32_0.json", "sdk_contract_rsd_11_32_0.json", "sdk_contract_graphics_11_32_0.json", "sdk_contract_network_11_32_0.json"))
    args = parser.parse_args()
    manifest = contract(args.manifest)
    checks = []
    for name, expected in manifest["modules"].items():
        path = args.source_root / expected["path"]
        if not path.is_file(): path = args.source_root / expected["review_filename"]
        data = path.read_bytes()
        tree = ast.parse(data)
        actual = [{"name": n.name, "line": n.lineno,
                   "arguments": [a.arg for a in n.args.posonlyargs + n.args.args + n.args.kwonlyargs]}
                  for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and
                  n.name in {m["name"] for m in expected["methods"]}]
        ok = hashlib.sha256(data).hexdigest() == expected["sha256"] and actual == expected["methods"]
        checks.append({"module": name, "sha256": hashlib.sha256(data).hexdigest(), "ast_contract_passed": ok})
    result = {"review_date": "2026-10-28" if "network" in args.manifest else "2026-10-19", "commit": manifest["commit"], "sdk": manifest["sdk_version"],
              "sdk_code_executed": False, "device_commands": False, "checks": checks,
              "successful": all(c["ast_contract_passed"] for c in checks)}
    record = "sdk-network-contract-20261028.json" if "network" in args.manifest else ("sdk-graphics-contract-20261026.json" if "graphics" in args.manifest else ("sdk-rsd-contract-20261019.json" if "rsd" in args.manifest else "sdk-production-contract-20261019.json"))
    (ROOT / "docs-local" / record).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"successful": result["successful"], "modules": len(checks), "sdk_code_executed": False}))
    return 0 if result["successful"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
