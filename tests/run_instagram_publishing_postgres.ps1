# Run from PowerShell. Connection details come only from the calling process.
[CmdletBinding()]
param([switch]$ValidateOnly, [switch]$Video, [switch]$Scheduler, [switch]$ReelMigration,
      [switch]$AutoSync, [switch]$LoadTest, [switch]$LoginLoadTest, [switch]$OwnershipTests,
      [ValidatePattern('^(10|25|50|100)(,(10|25|50|100))*$')][string]$Users = '10,25,50,100')

$ErrorActionPreference = 'Stop'
$Project = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Project '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw 'Project virtual environment not found.'
}
$Mode = if ($ValidateOnly) { 'validate' } else { 'run' }
if (($Scheduler -and $Video) -or ($ReelMigration -and ($Scheduler -or $Video)) -or (($LoginLoadTest -or $OwnershipTests) -and ($LoadTest -or $AutoSync -or $Scheduler -or $Video -or $ReelMigration))) { throw 'Select one suite.' }
if ($AutoSync -and ($ReelMigration -or $Scheduler -or $Video)) { throw 'Select one suite.' }
$SuiteName = if ($OwnershipTests) { 'ownership' } elseif ($LoginLoadTest) { 'login_load' } elseif ($LoadTest) { 'security_load' } elseif ($AutoSync) { 'sync015' } elseif ($ReelMigration) { 'reel014' } elseif ($Scheduler) { 'scheduler' } elseif ($Video) { 'video' } else { 'photo' }
$UserLevels = ($Users -split ',' | Select-Object -Unique) -join ','
$Runner = @'
import contextlib
import io
import json
import logging
import os
import platform
import re
import sys
import unittest
from pathlib import Path

project = Path(sys.argv[1]).resolve()
validate = sys.argv[2] == "validate"
video = sys.argv[3] == "video"
scheduler = sys.argv[3] == "scheduler"
reel = sys.argv[3] == "reel014"
sync = sys.argv[3] == "sync015"
load_test = sys.argv[3] == "security_load"
login_load = sys.argv[3] == "login_load"
ownership = sys.argv[3] == "ownership"
expected = 10 if ownership else (1 if login_load else (2 if load_test else (15 if sync else (11 if reel else (8 if scheduler or video else 13)))))
platform.uname()
names = ("INSTAGRAM_BUSINESS_TEST_DATABASE_URL", "INSTAGRAM_ACCOUNT_TEST_DATABASE_URL")
urls = [] if validate else [os.environ[n] for n in names if os.environ.get(n)]
if not validate and (not urls or len(set(urls)) != 1):
    sys.exit("Missing or conflicting process-scoped Instagram test URLs.")

# Keep the environment of the parent shell intact. No inherited PG services,
# options, worker configuration, application credentials or other test flags.
for key in list(os.environ):
    if key.upper() not in {
        "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATH", "PATHEXT",
        "TEMP", "TMP", "PROGRAMFILES", "PROGRAMDATA", "PROCESSOR_ARCHITECTURE",
    }:
        del os.environ[key]
os.environ.update(
    PYTHON_DOTENV_DISABLED="1", FACEBOOK_VIDEO_WORKER_ENABLED="0", WORKER_ENABLED="0",
    PUBLISHING_SCHEDULER_ENABLED="0", PUBLISHING_FACEBOOK_VIDEO_ENABLED="0",
    FACEBOOK_REEL_WORKER_ENABLED="0", PUBLISHING_FACEBOOK_REELS_ENABLED="0", INSTAGRAM_AUTO_SYNC_ENABLED="0",
    POSTGRES_HOST="invalid.invalid", POSTGRES_PORT="1", POSTGRES_DB="disabled",
    POSTGRES_USER="disabled", POSTGRES_PASSWORD="disabled", DATABASE_URL="sqlite:///:memory:",
)

def guard(name, args):
    if name == "open" and ".env" in str(args[0]).lower():
        raise RuntimeError("Environment file access blocked.")
    if name == "socket.connect":
        address = args[1] if len(args) > 1 else None
        if isinstance(address, tuple) and address and address[0] == "127.0.0.1":
            # Windows ProactorEventLoop creates its internal wakeup socket by
            # binding an ephemeral loopback port and connecting to it.  This
            # is not external I/O and must remain available to asyncio.
            if len(address) > 1 and address[1] in (5432, "5432"):
                return
            if len(address) > 1 and isinstance(address[1], int) and address[1] >= 49152:
                return
        raise RuntimeError("External network access blocked.")
    if name == "socket.getaddrinfo":
        if len(args) > 1 and args[0] == "127.0.0.1" and args[1] in (5432, "5432"):
            return
        raise RuntimeError("External name resolution blocked.")
    if name in {"socket.sendto", "socket.sendmsg", "urllib.Request", "subprocess.Popen", "os.system"}:
        raise RuntimeError("External I/O blocked.")

sys.addaudithook(guard)
logging.disable(logging.CRITICAL)

def blocked(*args, **kwargs):
    raise RuntimeError("Unexpected external request or application database access.")

def load_suite():
    cleanup_classes = []
    import dotenv
    import dotenv.main
    import sqlalchemy
    import psycopg
    import http.client
    import urllib.request
    from unittest.mock import patch
    for module in (dotenv, dotenv.main):
        module.load_dotenv = lambda *a, **kw: False
        module.dotenv_values = blocked
        module.find_dotenv = lambda *a, **kw: ""
    urllib.request.urlopen = blocked
    urllib.request.OpenerDirector.open = blocked
    http.client.HTTPConnection.request = blocked
    if validate:
        psycopg.connect = blocked
        sqlalchemy.event.listen(sqlalchemy.engine.Engine, "do_connect", blocked)
    sys.path.insert(0, str(project))
    # database.py builds its own URL. Replace that engine at import time.
    offline = sqlalchemy.create_engine("sqlite:///:memory:")
    with patch.object(sqlalchemy, "create_engine", return_value=offline):
        import database
    database.DATABASE_URL = "sqlite:///:memory:"
    database.SessionLocal = blocked
    import main
    import instagram_publishing
    import instagram_reconciliation
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex, CreateTable
    dialect = postgresql.dialect()
    for table in database.Base.metadata.sorted_tables:
        CreateTable(table).compile(dialect=dialect)
        for index in table.indexes:
            CreateIndex(index).compile(dialect=dialect)
    if not validate:
        os.environ[names[0]] = urls[0]
    if sync:
        os.environ["RUN_SYNC_015_TESTS"] = "1"
        from tests.test_instagram_auto_sync_postgres import AutoSyncPostgresTests as selected, sync_statements
        sync_statements("test_instagram011_publish_" + "0" * 32)
    elif load_test:
        os.environ["RUN_SECURITY_LOAD_TESTS"] = "1"
        os.environ["SECURITY_LOAD_TESTS"] = "1"
        os.environ["SECURITY_LOAD_USERS"] = sys.argv[4]
        from tests.test_security_load_postgres import SecurityLoadPostgresTests as selected
    elif login_load:
        os.environ["RUN_SECURITY_LOAD_TESTS"] = "1"
        os.environ["SECURITY_LOAD_TESTS"] = "1"
        os.environ["LOGIN_LOAD_USERS"] = sys.argv[4]
        from tests.test_security_login_load import LoginLoadPostgresTests as selected
    elif ownership:
        os.environ["RUN_INSTAGRAM_ACCOUNT_POSTGRES_TESTS"] = "1"
        os.environ["RUN_INSTAGRAM_BUSINESS_POSTGRES_TESTS"] = "1"
        from tests.test_instagram_account_postgres import InstagramAccountPostgresTests
        from tests.test_instagram_business_postgres import InstagramBusinessConnectionPostgresTests
        selected = None
        cleanup_classes = [InstagramAccountPostgresTests, InstagramBusinessConnectionPostgresTests]
    elif reel:
        os.environ["RUN_REEL_014_TESTS"] = "1"
        from tests.test_facebook_reel_postgres import ReelMigrationTests as selected, reel_statements
        reel_statements("test_instagram011_publish_" + "0" * 32)
    elif scheduler:
        os.environ["RUN_SCHEDULER_POSTGRES_TESTS"] = "1"
        from tests.test_publishing_scheduler_postgres import SchedulerPostgresTests as selected
        from tests.test_publishing_scheduler_postgres import migration_statements
        migration_statements("test_instagram011_publish_" + "0" * 32)
    elif video:
        os.environ["RUN_INSTAGRAM_VIDEO_POSTGRES_TESTS"] = "1"
        from tests.test_instagram_video_postgres import InstagramVideoPostgresTests as selected
    else:
        os.environ["RUN_INSTAGRAM_PUBLISHING_POSTGRES_TESTS"] = "1"
        from tests.test_instagram_publishing_postgres import InstagramPublishingPostgresTests as selected
    if ownership:
        suite = unittest.TestSuite([
            unittest.defaultTestLoader.loadTestsFromTestCase(InstagramAccountPostgresTests),
            unittest.defaultTestLoader.loadTestsFromTestCase(InstagramBusinessConnectionPostgresTests),
        ])
    elif login_load:
        suite = unittest.TestSuite([selected("test_concurrent_login_load_postgres")])
    else:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(selected)
    if suite.countTestCases() != expected:
        raise RuntimeError("Unexpected test count.")
    return suite, selected, cleanup_classes

class SafeResult(unittest.TestResult):
    def _exc_info_to_string(self, err, test):
        # Never print connection strings, SQL parameters, raw exceptions or locals.
        trace = err[2]
        line = None
        location = None
        while trace:
            if trace.tb_frame.f_code.co_filename.endswith(("test_instagram_publishing_postgres.py",
                                                         "test_instagram_video_postgres.py",
                                                         "test_publishing_scheduler_postgres.py",
                                                         "test_facebook_reel_postgres.py",
                                                         "test_instagram_auto_sync_postgres.py",
                                                         "test_security_load_postgres.py",
                                                         "test_security_login_load.py")):
                line = trace.tb_lineno
                location = Path(trace.tb_frame.f_code.co_filename).name
            trace = trace.tb_next
        message = f"{err[0].__name__} at {location or 'test module'} line {line if line is not None else 'unknown'}"
        if err[0] is AssertionError:
            # Forward only the load test's already-sanitized, structured
            # diagnostic.  Never print arbitrary assertion text or response
            # bodies from the restricted runner.
            diagnostic_text = str(err[1])
            match = re.search(
                r"Load (?:failure|retry failure): concurrency=(\d+) "
                r"endpoint=([^\s]+) expected=([^\s]+) "
                r"actual(?:_statuses|_status)=([^\s]+) failure_count=(\d+) "
                r"throttled_count=(\d+)(?: auth_reason=([^\s]+))?",
                diagnostic_text,
            )
            if match:
                message += (
                    " | concurrency={} endpoint={} expected={} actual={} "
                    "failure_count={} throttled_count={}{}"
                ).format(*match.groups()[:6],
                         (" auth_reason=" + match.group(7)) if match.group(7) else "")
            login_match = re.search(
                r"Login load failure: concurrency=(\d+) stage=([^\s]+) "
                r"expected=([^\s]+) actual=([^\s]+) failure_count=(\d+) reason=([^\s]+)",
                diagnostic_text,
            )
            if login_match:
                message += " | concurrency={} stage={} expected={} actual={} failure_count={} reason={}".format(
                    *login_match.groups()
                )
        if err[0] is RuntimeError:
            # Preserve diagnostics without exposing exception text, addresses,
            # credentials, SQL, or request data.
            raw = str(err[1]).lower()
            if "external network" in raw:
                message += " reason=network-guard"
            elif "ssock" in raw or "socket" in raw or "proactor" in raw:
                message += " reason=asyncio-socket-initialization"
            else:
                message += " reason=runtime"
        if err[0] is AttributeError:
            match = re.search(r"has no attribute '([A-Za-z_][A-Za-z0-9_]*)'", str(err[1]))
            if match:
                message += " attribute=" + match.group(1)
        original = getattr(err[1], "orig", None)
        sqlstate = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
        if isinstance(sqlstate, str) and re.fullmatch(r"[A-Z0-9]{5}", sqlstate):
            message += f" SQLSTATE={sqlstate}"
        diagnostic = getattr(original, "diag", None)
        constraint = getattr(diagnostic, "constraint_name", None)
        if isinstance(constraint, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", constraint):
            message += f" constraint={constraint}"
        table_name = getattr(diagnostic, "table_name", None)
        if isinstance(table_name, str) and re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", table_name):
            from models import Base
            if table_name in Base.metadata.tables:
                message += f" table={table_name}"
        diagnostic = getattr(test, "state_diagnostic", None)
        if reel and diagnostic:
            from facebook_reel_worker import ACTIVE, REVIEW
            allowed_states = (*ACTIVE, REVIEW, "published", "failed", "cancelled")
            expected_state, actual, due, expired, marked = diagnostic
            message += (f" | job expected={expected_state if expected_state in allowed_states else 'unknown'}"
                        f" actual={actual if actual in allowed_states else 'unknown'}"
                        f" due={bool(due)} deadline_expired={bool(expired)} marked={bool(marked)}")
        rejection = getattr(test, "rejection", None)
        if reel and rejection:
            from models import FacebookReelJob, PublishingDestination
            allowed = {c.name for model in (FacebookReelJob, PublishingDestination)
                       for c in model.__table__.constraints if c.name}
            allowed.add("facebook_reel_jobs_pkey")
            wanted, names, actual, constraint = rejection
            state = actual if re.fullmatch(r"[A-Z0-9]{5}", actual or "") else "unavailable"
            name = constraint if constraint in allowed else "unknown"
            message += f" | SQLSTATE expected={wanted} actual={state} constraint={name}"
            if names:
                message += " expected_constraint=" + "|".join(names)
        return message

try:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        suite, selected, cleanup_classes = load_suite()
        if not validate:
            result = SafeResult()
            result.failfast = True
            try:
                suite.run(result)
            finally:
                # Normally unittest already drained the cleanup stack. Also
                # drain it when an interruption escapes the test suite.
                for cleanup_class in cleanup_classes:
                    cleanup_class.doClassCleanups()
                if selected is not None:
                    selected.doClassCleanups()
except Exception as exc:
    detail = ""
    if isinstance(exc, NameError):
        match = re.search(r"name '([A-Za-z_][A-Za-z0-9_]*)' is not defined", str(exc))
        if match:
            detail = " name=" + match.group(1)
    sys.exit("Runner stopped safely: " + type(exc).__name__ + detail)
finally:
    if not validate:
        if ownership:
            statuses = [getattr(cls, "cleanup_status", None) for cls in cleanup_classes]
            cleanup = statuses[0] if statuses and all(status == statuses[0] for status in statuses) else (
                "PASS (all ownership schemas verified absent)" if statuses and all(status and status.startswith("PASS") for status in statuses)
                else "INCOMPLETE (ownership cleanup status unavailable)")
        else:
            cleanup = getattr(globals().get("selected"), "cleanup_status", "NOT RUN (before schema setup)")
        cleanup = cleanup or "INCOMPLETE (cleanup status unavailable)"
        print("Schema cleanup: " + cleanup, flush=True)

if validate:
    print(f"Validated imports, PostgreSQL DDL compilation and {expected} {sys.argv[3]} test definitions. No connections or tests.")
else:
    for test, issue in result.errors + result.failures:
        print(test.id(), issue)
    print(f"Ran {result.testsRun}/{expected}; failures={len(result.failures)}; errors={len(result.errors)}; skipped={len(result.skipped)}")
    if load_test and result.wasSuccessful():
        print("Load summary: " + json.dumps(getattr(selected, "load_summary", []), separators=(",", ":")))
    if (not result.wasSuccessful() or result.skipped or result.testsRun != expected
            or cleanup != "PASS (disposable schema verified absent)"):
        sys.exit("Incomplete run. Check preflight, failure location and disposable schema cleanup.")
    print(f"PASS: {expected} {sys.argv[3]} publishing tests and schema cleanup.")
'@

$prompt = (-not $ValidateOnly) -and -not $env:INSTAGRAM_BUSINESS_TEST_DATABASE_URL -and -not $env:INSTAGRAM_ACCOUNT_TEST_DATABASE_URL
try {
    if ($prompt) {
        $password = Read-Host 'Restricted instagram_test_runner password for instagram_migration011_test' -AsSecureString
        if (-not $password.Length) { throw 'Test password required.' }
        $credential = [System.Net.NetworkCredential]::new('instagram_test_runner', $password)
        $env:INSTAGRAM_BUSINESS_TEST_DATABASE_URL = 'postgresql+psycopg://instagram_test_runner:' +
            [Uri]::EscapeDataString($credential.Password) + '@127.0.0.1:5432/instagram_migration011_test'
    }
    $Runner | & $Python -I -B - $Project $Mode $SuiteName $UserLevels
    if ($LASTEXITCODE -ne 0) {
        throw 'Instagram PostgreSQL verification did not complete successfully.'
    }
} finally {
    if ($prompt) {
        $env:INSTAGRAM_BUSINESS_TEST_DATABASE_URL = $null
        $credential = $null
        if ($password) { $password.Dispose() }
    }
}
