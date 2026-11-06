"""Fail closed on SDK source drift before private DTX hooks/device I/O."""
import hashlib
import importlib
import json
from pathlib import Path
from .transport import TransportError


def contract(manifest_name="sdk_contract_11_32_0.json"):
    return json.loads(Path(__file__).with_name(manifest_name).read_text(encoding="utf-8"))


def verify_sources(module_loader=importlib.import_module, *, manifest_name="sdk_contract_11_32_0.json"):
    reviewed = contract(manifest_name)
    for name, expected in reviewed["modules"].items():
        module = module_loader(name)
        path = getattr(module, "__file__", None)
        if not path or not str(path).endswith(".py"):
            raise TransportError("unsupported_version", "Reviewed SDK source file unavailable: " + name)
        try:
            with Path(path).open("rb") as stream:
                raw = stream.read(expected["bytes"] + 1)
        except OSError as exc:
            raise TransportError("unsupported_version", "Cannot verify SDK source: " + name) from exc
        if hashlib.sha256(raw).hexdigest() != expected["sha256"]:
            raise TransportError("unsupported_version", "SDK source drift; reviewed private hooks not applied: " + name)
    return {"verified_modules": len(reviewed["modules"]), "commit": reviewed["commit"]}
