"""One explicitly named offline test per controlled process; stop on first failure."""
import argparse
import datetime
import faulthandler
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import unittest

ROOT=Path(__file__).resolve().parents[1]

def suppress_dialogs():
    if os.name=="nt":
        import ctypes
        ctypes.windll.kernel32.SetErrorMode(0x0001|0x0002|0x8000)

def child(test_name,directory):
    suppress_dialogs()
    faulthandler.enable(all_threads=True)
    sys.path[:0]=[str(ROOT/"src"),str(ROOT/"tests")]
    lock=threading.Lock(); processes=[]
    def event(kind,**values):
        with lock, (directory/"stages.jsonl").open("a",encoding="utf-8") as file:
            file.write(json.dumps({"utc":datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "kind":kind,"pid":os.getpid(),**values},ensure_ascii=False)+"\n")
            file.flush(); os.fsync(file.fileno())
    original=subprocess.Popen
    class Tee:
        def __init__(self,pipe,path): self.pipe=pipe; self.log=path.open("wb")
        def read(self,*args):
            data=self.pipe.read(*args)
            if data:
                self.log.write(data.encode("utf-8") if isinstance(data,str) else data); self.log.flush()
            return data
        def close(self):
            try: self.pipe.close()
            finally: self.log.close()
        def __getattr__(self,key): return getattr(self.pipe,key)
    class Tracked(original):
        def __init__(self,*args,**kwargs):
            env=kwargs.get("env",os.environ).copy(); env["PYTHONFAULTHANDLER"]="1"
            kwargs["env"]=env
            super().__init__(*args,**kwargs)
            processes.append(self)
            for name in ("stdout","stderr"):
                pipe=getattr(self,name)
                if pipe is not None: setattr(self,name,Tee(pipe,directory/f"worker-{self.pid}.{name}"))
            event("worker_started",worker_pid=self.pid,command=self.args)
    subprocess.Popen=Tracked
    event("test_started",test=test_name,python=sys.executable,parent_pid=os.getppid())
    suite=unittest.defaultTestLoader.loadTestsFromName(test_name)
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    clean=True
    for proc in processes:
        code=proc.poll()
        if code is None:
            clean=False; proc.kill(); code=proc.wait(timeout=2)
        is_stream=any("stream_worker" in str(part) or "large_dtx_worker" in str(part) for part in (proc.args if isinstance(proc.args,(list,tuple)) else [proc.args]))
        if (is_stream and code!=0) or code & 0xffffffff>=0x80000000: clean=False
        event("worker_exit",worker_pid=proc.pid,returncode=code,unsigned_returncode=code & 0xffffffff)
    ok=result.wasSuccessful() and result.testsRun==1 and not result.skipped and clean
    event("test_finished",tests_run=result.testsRun,failures=len(result.failures),errors=len(result.errors),
          skipped=len(result.skipped),workers_clean=clean,successful=ok)
    return 0 if ok else 1

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("tests",nargs="*")
    parser.add_argument("--all",action="store_true")
    parser.add_argument("--directory",required=True)
    parser.add_argument("--timeout",type=float,default=40)
    parser.add_argument("--child",action="store_true")
    args=parser.parse_args(); directory=Path(args.directory).resolve()
    if args.child: return child(args.tests[0],directory)
    suppress_dialogs()
    if args.all:
        sys.path[:0]=[str(ROOT/"src"),str(ROOT/"tests")]
        def cases(suite):
            for test in suite:
                if isinstance(test,unittest.TestSuite): yield from cases(test)
                else: yield test.id()
        args.tests=list(cases(unittest.defaultTestLoader.discover(str(ROOT/"tests"))))
    if not args.tests: parser.error("Name tests or use --all")
    directory.mkdir(parents=False,exist_ok=False)
    results=[]
    for index,name in enumerate(args.tests):
        case=directory/f"{index:02d}-{name.rsplit('.',1)[-1]}"; case.mkdir()
        cmd=[sys.executable,"-B","-X","faulthandler",str(Path(__file__).resolve()),"--child",
             "--directory",str(case),name]
        started=time.monotonic(); timed_out=False
        with (case/"stdout.txt").open("wb") as stdout,(case/"stderr.txt").open("wb") as stderr:
            proc=subprocess.Popen(cmd,cwd=ROOT,stdout=stdout,stderr=stderr,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0)
            try: code=proc.wait(timeout=args.timeout)
            except subprocess.TimeoutExpired:
                timed_out=True
                if os.name=="nt":
                    subprocess.run(["taskkill","/PID",str(proc.pid),"/T","/F"],stdout=stderr,stderr=stderr,timeout=5)
                else: proc.kill()
                code=proc.wait(timeout=5)
        row={"test":name,"pid":proc.pid,"command":cmd,"returncode":code,"unsigned_returncode":code & 0xffffffff,
             "elapsed_s":round(time.monotonic()-started,3),"timeout":timed_out,"successful":code==0 and not timed_out}
        results.append(row); print(json.dumps(row),flush=True)
        (directory/"report.json").write_text(json.dumps({"results":results,"all_passed":all(r["successful"] for r in results),
            "python":sys.executable,"device_commands":False,"sources":{str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (ROOT/"src/perfcollectios").glob("*.py")}},indent=2),encoding="utf-8")
        if not row["successful"]: return 1
    return 0

if __name__=="__main__": raise SystemExit(main())
