"""Isolated read-only HTTP load runner with diagnostic accounting."""
import argparse,json,os,socket,statistics,time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError,URLError
from urllib.parse import urlparse
from urllib.request import Request,urlopen
LEVELS=(10,25,50,75,100)
READ_ONLY_PATHS=("/publishing/history?page=1&page_size=10","/instagram/auto-sync/settings","/instagram/auto-sync/history","/openapi.json")
BLOCKED_HOSTS={"graph.facebook.com","graph-video.facebook.com","www.facebook.com","api.instagram.com"}
EXPECTED_404_PATHS=set()
class IsolationError(RuntimeError): pass
def validate_environment():
    db=urlparse(os.getenv("LOADTEST_DATABASE_URL","")); api=urlparse(os.getenv("LOADTEST_API_BASE_URL",""))
    if (db.scheme,db.hostname,db.port,db.path.lstrip("/"))!=("postgresql+psycopg","127.0.0.1",55432,"socialmedia_load_test"): raise IsolationError("database is not isolated")
    if (api.scheme,api.hostname,api.port)!=("http","127.0.0.1",8001): raise IsolationError("API is not isolated")
    if os.getenv("POSTGRES_USER") and (os.getenv("POSTGRES_USER")!="loadtest_runtime" or not os.getenv("POSTGRES_PASSWORD")): raise IsolationError("isolated credentials are invalid")
    if os.getenv("LOADTEST_META_BLOCK")!="1" or os.getenv("LOADTEST_WORKERS_DISABLED")!="1": raise IsolationError("Meta blocking and workers disabled are required")
    if os.getenv("LOADTEST_DB_POOL_SIZE")!="5" or os.getenv("LOADTEST_DB_MAX_OVERFLOW")!="2": raise IsolationError("pool must be 5/2")
    if len(os.getenv("BACKEND_SESSION_SIGNING_KEY",""))<32: raise IsolationError("shared signing key is required")
    return os.getenv("LOADTEST_DATABASE_URL"),os.getenv("LOADTEST_API_BASE_URL").rstrip("/")
def _request(base,path,session=None):
    started=time.perf_counter(); row={"endpoint":path.split("?",1)[0],"status":0,"latency_ms":0.0,"timeout":False,"transport_error":False,"authenticated":bool(session),"error":None}
    try:
        if urlparse(base+path).hostname in BLOCKED_HOSTS: raise IsolationError("Meta host blocked")
        headers={"Accept":"application/json"}
        if session: headers["Cookie"]=f"__Host-backend_session={session['session']}; __Host-backend_csrf={session['csrf']}"
        with urlopen(Request(base+path,headers=headers),timeout=10) as response: response.read(); row["status"]=response.status
    except HTTPError as exc:
        row["status"]=exc.code
        try: row["error"]=exc.read(512).decode("utf-8","replace")[:256]
        except Exception: row["error"]="http_error"
    except (URLError,TimeoutError,socket.timeout,OSError) as exc:
        row["timeout"]=isinstance(exc,(TimeoutError,socket.timeout)) or "timed out" in str(exc).lower(); row["transport_error"]=True; row["error"]="timeout_or_transport"
    row["latency_ms"]=(time.perf_counter()-started)*1000; return row
def preflight(base,sessions):
    if not sessions: raise IsolationError("no synthetic sessions")
    row=_request(base,"/instagram/auto-sync/settings",sessions[0])
    if row["status"]!=200: raise IsolationError(f"authenticated preflight failed with HTTP {row['status']}")
    return {"api_reachable":True,"authenticated_session_valid":True,"database_identity":"NOT MEASURED: no monitoring endpoint","meta_guard":"configuration verified","workers":"disabled by configuration"}
def run_level(base,users,warmup,steady,cooldown,sessions):
    if users not in LEVELS: raise ValueError(f"users must be one of {LEVELS}")
    with ThreadPoolExecutor(max_workers=users) as pool: warm=list(pool.map(lambda i:_request(base,READ_ONLY_PATHS[i%len(READ_ONLY_PATHS)],sessions[i]),range(users)))
    started=time.perf_counter(); deadline=time.monotonic()+steady
    def loop(i):
        out=[]
        while time.monotonic()<deadline: out.append(_request(base,READ_ONLY_PATHS[i%len(READ_ONLY_PATHS)],sessions[i]))
        return out
    with ThreadPoolExecutor(max_workers=users) as pool: rows=[r for batch in pool.map(loop,range(users)) for r in batch]
    duration=time.perf_counter()-started
    if cooldown: time.sleep(cooldown)
    lat=[r["latency_ms"] for r in rows]; good=[r["latency_ms"] for r in rows if 200<=r["status"]<300]
    def pct(v,p): return sorted(v)[min(len(v)-1,int((len(v)-1)*p/100))] if v else None
    statuses={str(s):sum(r["status"]==s for r in rows) for s in sorted({r["status"] for r in rows})}; by={}
    for r in rows:
        e=by.setdefault(r["endpoint"],{"requests":0,"success":0,"failure":0,"timeouts":0}); e["requests"]+=1; e["success"]+=200<=r["status"]<300; e["failure"]+=not 200<=r["status"]<300; e["timeouts"]+=r["timeout"]
    expected=sum(r["status"]==404 and r["endpoint"] in EXPECTED_404_PATHS for r in rows)
    return {"users":users,"warmup_requests":len(warm),"steady_requests":len(rows),"total_requests":len(rows),"status_counts":statuses,"per_endpoint":by,"successful_requests":sum(200<=r["status"]<300 for r in rows),"authenticated_successes":sum(r["authenticated"] and 200<=r["status"]<300 for r in rows),"authentication_failures":sum(r["status"] in (401,403) for r in rows),"expected_404":expected,"unexpected_4xx":sum(400<=r["status"]<500 for r in rows)-expected,"http_5xx":sum(r["status"]>=500 for r in rows),"timeout_count":sum(r["timeout"] for r in rows),"transport_error_count":sum(r["transport_error"] for r in rows),"average_ms":statistics.mean(lat) if lat else None,"successful_average_ms":statistics.mean(good) if good else None,"p50_ms":pct(lat,50),"p95_ms":pct(lat,95),"p99_ms":pct(lat,99),"timeout_average_ms":statistics.mean([r["latency_ms"] for r in rows if r["timeout"]]) if any(r["timeout"] for r in rows) else None,"requests_per_second":len(rows)/duration if duration else 0,"measured_duration_seconds":duration,"resource_metrics":"NOT MEASURED: no monitor attached","cross_owner_isolation":"NOT TESTED"}
def preflight_only():
    _,base=validate_environment(); sessions=json.loads(Path(os.getenv("LOADTEST_SESSIONS_FILE",".loadtest-sessions.json")).read_text()); print(json.dumps(preflight(base,sessions),indent=2)); return 0
def main():
    p=argparse.ArgumentParser(); p.add_argument("--preflight",action="store_true"); p.add_argument("--users",type=int,choices=LEVELS); p.add_argument("--warmup",type=int,default=int(os.getenv("LOADTEST_WARMUP_SECONDS","5"))); p.add_argument("--steady",type=int,default=int(os.getenv("LOADTEST_STEADY_SECONDS","30"))); p.add_argument("--cooldown",type=int,default=int(os.getenv("LOADTEST_COOLDOWN_SECONDS","5"))); p.add_argument("--json",default="loadtest-report.json"); p.add_argument("--summary",default="loadtest-summary.txt"); a=p.parse_args();
    if a.preflight: return preflight_only()
    if a.users is None: raise IsolationError("--users is required unless --preflight is used")
    _,base=validate_environment(); sessions=json.loads(Path(os.getenv("LOADTEST_SESSIONS_FILE",".loadtest-sessions.json")).read_text());
    if len(sessions)<a.users: raise IsolationError("insufficient sessions")
    result={"preflight":preflight(base,sessions),"result":run_level(base,a.users,a.warmup,a.steady,a.cooldown,sessions)}; Path(a.json).write_text(json.dumps(result,indent=2)); Path(a.summary).write_text("Read-only isolated load test\n"+json.dumps(result,indent=2)+"\n"); print(json.dumps(result,indent=2))
if __name__=="__main__": main()
