import argparse, json, ntpath, os, signal, subprocess, sys, time, urllib.request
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

def _normalize_argument(value, index):
    if not isinstance(value, str):
        return None
    # Only normalize the executable and arguments that are unambiguously
    # filesystem paths. URLs, tokens, Python code, and other values remain
    # case-sensitive and byte-for-byte meaningful.
    is_path = index == 0 or ntpath.isabs(value) or os.path.isabs(value)
    if not is_path:
        return value
    return ntpath.normcase(ntpath.normpath(value.replace('/', '\\')))

def _normalized_arguments(values):
    if not isinstance(values, list) or not values or not all(isinstance(v, str) for v in values):
        return None
    normalized = [_normalize_argument(value, index) for index, value in enumerate(values)]
    return normalized if all(value is not None for value in normalized) else None

def alive_owned(item):
    try:
        expected = _normalized_arguments(item.get('args'))
        if expected is None or not isinstance(item.get('executable'), str):
            return False
        p=psutil.Process(int(item['pid']))
        actual = _normalized_arguments(p.cmdline())
        executable = _normalize_argument(p.exe(), 0)
        recorded_executable = _normalize_argument(item['executable'], 0)
        return (actual is not None and len(actual) == len(expected) and
                abs(p.create_time()-float(item['created'])) < 1 and
                executable == recorded_executable and actual == expected)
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
    state_written=False
    try:
        old=read_state(state_file)
        # A state file is the supervisor's ownership record.  Never start a
        # second generation while it exists: doing so can race with another
        # starter between child creation and state publication, and can leave
        # untracked children behind on rollback.
        if old: raise RuntimeError("tracked process state exists")
        for name,cmd,check in definitions(args.test):
            with (logs/(name+".out.log")).open("ab") as out, (logs/(name+".err.log")).open("ab") as err:
                p=subprocess.Popen(cmd,cwd=ROOT,stdout=out,stderr=err,close_fds=True,creationflags=getattr(subprocess,"CREATE_NEW_PROCESS_GROUP",0))
            started.append({"name":name,"pid":p.pid,"created":psutil.Process(p.pid).create_time(),"command":cmd,"args":cmd,"executable":str(Path(cmd[0]).resolve())})
        state_file.write_text(json.dumps(started,indent=2))
        state_written=True
        if not args.skip_health and not health(): raise RuntimeError("API health check failed")
        return 0
    except Exception:
        for x in started:
            if alive_owned(x):
                stop_owned(x)
        if state_written:
            state_file.unlink(missing_ok=True)
        raise
    finally: lock_file.unlink(missing_ok=True)

def health():
    try:
        with urllib.request.urlopen("http://127.0.0.1:8000/",timeout=3) as r: return 200 <= r.status < 500
    except Exception: return False

if __name__=="__main__":
    p=argparse.ArgumentParser(); p.add_argument("action",choices=["start","stop","status"]); p.add_argument("--runtime"); p.add_argument("--test",action="store_true"); p.add_argument("--skip-health",action="store_true"); p.add_argument("--health",action="store_true"); a=p.parse_args()
    try: raise SystemExit(command(a))
    except Exception as e: print(f"supervisor error: {type(e).__name__}: {e}",file=sys.stderr); raise SystemExit(1)
