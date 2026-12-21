import argparse, json, os, signal, subprocess, sys, time, urllib.request
from pathlib import Path
import psutil

ROOT = Path(__file__).resolve().parents[1]
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"

def paths(runtime):
    r=Path(runtime or ROOT/".runtime"); return r, r/"logs", r/"backend-processes.json", r/"startup.lock"

def definitions(test=False):
    if test:
        return [("dummy-api", [sys.executable,"-c","import time; time.sleep(30)"], False),
                ("dummy-worker", [sys.executable,"-c","import time; time.sleep(30)"], False)]
    return [("api",[str(PYTHON),"-m","uvicorn","main:app"],True),
            ("scheduler",[str(PYTHON),"publishing_scheduler.py"],False),
            ("facebook-reel",[str(PYTHON),"facebook_reel_worker.py"],False),
            ("instagram-video",[str(PYTHON),"instagram_video.py","--run"],False)]

def read_state(file):
    try: return json.loads(file.read_text()) if file.exists() else []
    except (OSError,ValueError): return []

def alive_owned(item):
    try:
        p=psutil.Process(int(item['pid']))
        return (abs(p.create_time()-float(item['created'])) < 1 and
                Path(p.exe()).resolve() == Path(item['executable']).resolve() and
                p.cmdline() == item['args'])
    except (psutil.Error,OSError,ValueError): return False

def stop_owned(item, timeout=5):
    if not alive_owned(item): return True
    try:
        root=psutil.Process(int(item['pid'])); descendants=root.children(recursive=True)
        for p in descendants + [root]:
            if p.is_running(): p.terminate()
        _, alive=psutil.wait_procs(descendants+[root], timeout=timeout)
        for p in alive:
            if alive_owned(item) and p.is_running(): p.kill()
        _, alive=psutil.wait_procs(descendants+[root], timeout=timeout)
        return not alive
    except (psutil.Error,OSError): return False

def command(args):
    runtime,logs,state_file,lock_file=paths(args.runtime); runtime.mkdir(parents=True,exist_ok=True); logs.mkdir(exist_ok=True)
    if args.action=="status":
        state=read_state(state_file)
        for x in state: print(json.dumps({**x,"running":alive_owned(x)},separators=(",",":")))
        if args.health: print("api_health=" + ("ok" if health() else "unavailable"))
        return 0
    if args.action=="stop":
        for x in read_state(state_file):
            if alive_owned(x):
                stop_owned(x)
        state_file.unlink(missing_ok=True); return 0
    try: fd=os.open(lock_file,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
    except FileExistsError:
        try:
            info=json.loads(lock_file.read_text()); os.kill(int(info["pid"]),0)
            raise RuntimeError("startup already in progress")
        except (OSError,ValueError): lock_file.unlink(missing_ok=True); fd=os.open(lock_file,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
    os.write(fd,json.dumps({"pid":os.getpid()}).encode()); os.close(fd)
    started=[]
    try:
        old=read_state(state_file)
        if any(alive_owned(x) for x in old): raise RuntimeError("duplicate tracked process")
        for name,cmd,check in definitions(args.test):
            with (logs/(name+".out.log")).open("ab") as out, (logs/(name+".err.log")).open("ab") as err:
                p=subprocess.Popen(cmd,cwd=ROOT,stdout=out,stderr=err,close_fds=True,creationflags=getattr(subprocess,"CREATE_NEW_PROCESS_GROUP",0))
            started.append({"name":name,"pid":p.pid,"created":psutil.Process(p.pid).create_time(),"command":cmd,"args":cmd,"executable":str(Path(cmd[0]).resolve())})
        state_file.write_text(json.dumps(started,indent=2))
        if not args.skip_health and not health(): raise RuntimeError("API health check failed")
        return 0
    except Exception:
        for x in started:
            if alive_owned(x):
                stop_owned(x)
        state_file.unlink(missing_ok=True); raise
    finally: lock_file.unlink(missing_ok=True)

def health():
    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/",timeout=3) as r: return 200 <= r.status < 500
    except Exception: return False

if __name__=="__main__":
    p=argparse.ArgumentParser(); p.add_argument("action",choices=["start","stop","status"]); p.add_argument("--runtime"); p.add_argument("--test",action="store_true"); p.add_argument("--skip-health",action="store_true"); p.add_argument("--health",action="store_true"); a=p.parse_args()
    try: raise SystemExit(command(a))
    except Exception as e: print(f"supervisor error: {type(e).__name__}: {e}",file=sys.stderr); raise SystemExit(1)
