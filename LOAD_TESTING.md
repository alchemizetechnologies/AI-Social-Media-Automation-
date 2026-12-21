# Isolated read-only load testing

This harness is preparation only. It does not create databases, start the API, start workers, call Meta, or publish content.

The only accepted database is `127.0.0.1:55432/socialmedia_load_test`; the original `Social media` database and port 5432 are rejected. The API must be a separate instance at `http://127.0.0.1:8001`. Meta blocking and worker disablement are mandatory, and the intended pool is `DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=2`.

Use the safe template `loadtest_config.example.ps1` in a temporary PowerShell session. Do not edit `.env`.

Setup, performed later by an operator against the disposable database only:

```powershell
psql -h 127.0.0.1 -p 55432 -d postgres -c "create database socialmedia_load_test"
psql -h 127.0.0.1 -p 55432 -d socialmedia_load_test -f migrations/postgres/000_synthetic_baseline.sql
```

The API startup must use a separate environment, isolated media directory, synthetic credentials, port 8001, and all publishing/Auto Sync worker flags disabled. No Ngrok process is used.

Run levels only after the isolated database and API are explicitly verified:

```powershell
& .\.venv\Scripts\python.exe scripts\loadtest_http.py --users 10
& .\.venv\Scripts\python.exe scripts\loadtest_http.py --users 25
& .\.venv\Scripts\python.exe scripts\loadtest_http.py --users 50
& .\.venv\Scripts\python.exe scripts\loadtest_http.py --users 75
& .\.venv\Scripts\python.exe scripts\loadtest_http.py --users 100
```

Each run writes JSON and text reports. The current runner measures HTTP totals, success/4xx/5xx/error percentage, average/p50/p95/p99 latency, RPS, and timeouts. CPU, memory, PostgreSQL pool usage, and cross-owner violations require an external metrics collector or an extended authenticated fixture run; they remain `null`/zero until instrumented.
