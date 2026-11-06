"""Persist first-probe fake-service journals; no real SDK/device operations."""
import json
from pathlib import Path
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "src"))
from test_first_probe import FirstProbeTests


def main():
    output = ROOT / "docs-local/usb-first-probe-offline" / uuid.uuid4().hex
    output.mkdir(parents=True,exist_ok=False)
    helper = FirstProbeTests(); cases = []
    for mode,stage,expected in (("normal","capture","complete"),("cpu","capture","complete"),
          ("unpaired","trust","failed"),("developer_off","services","failed"),
          ("rsd_missing","services","failed"),("denied","capture","failed")):
        summary=helper.run_probe(output / mode,mode=mode,stage=stage)
        assert summary["status"] == expected, summary
        helper.records(output / mode)  # verify every record hash and previous hash
        cases.append(summary)
    report={"execution":"synthetic","phone_commands":False,"cases":cases,"successful":True}
    (output / "result.json").write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    pointer={"result":str(output / "result.json"),"successful":True,"cases":len(cases)}
    (ROOT / "docs-local/first-probe-offline-latest-20261021.json").write_text(json.dumps(pointer,indent=2)+"\n",encoding="utf-8")
    print(json.dumps(pointer))


if __name__ == "__main__": main()
