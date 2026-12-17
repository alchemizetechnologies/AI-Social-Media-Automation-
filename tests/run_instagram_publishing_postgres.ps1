# Run from PowerShell. Connection details come only from the calling process.
[CmdletBinding()]
param([switch]$ValidateOnly, [switch]$Video)

$ErrorActionPreference = 'Stop'
$Project = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Project '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw 'Project virtual environment not found.'
}
$Mode = if ($ValidateOnly) { 'validate' } else { 'run' }
$SuiteName = if ($Video) { 'video' } else { 'photo' }
$Runner = @'
import contextlib
import io
import logging
import os
import platform
import sys
import unittest
from pathlib import Path

project = Path(sys.argv[1]).resolve()
validate = sys.argv[2] == "validate"
video = sys.argv[3] == "video"
expected = 8 if video else 13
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
    POSTGRES_HOST="invalid.invalid", POSTGRES_PORT="1", POSTGRES_DB="disabled",
    POSTGRES_USER="disabled", POSTGRES_PASSWORD="disabled", DATABASE_URL="sqlite:///:memory:",
)

def guard(name, args):
    if name == "open" and ".env" in str(args[0]).lower():
        raise RuntimeError("Environment file access blocked.")
    if name in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.sendmsg",
                "urllib.Request", "subprocess.Popen", "os.system"}:
        raise RuntimeError("External I/O blocked.")

sys.addaudithook(guard)
logging.disable(logging.CRITICAL)

def blocked(*args, **kwargs):
    raise RuntimeError("Unexpected external request or application database access.")

def load_suite():
    import dotenv
    import dotenv.main
    import sqlalchemy
    import urllib.request
    from unittest.mock import patch
    for module in (dotenv, dotenv.main):
        module.load_dotenv = lambda *a, **kw: False
        module.dotenv_values = blocked
        module.find_dotenv = lambda *a, **kw: ""
    urllib.request.urlopen = blocked
    urllib.request.OpenerDirector.open = blocked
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
    if video:
        os.environ["RUN_INSTAGRAM_VIDEO_POSTGRES_TESTS"] = "1"
        from tests.test_instagram_video_postgres import InstagramVideoPostgresTests as selected
    else:
        os.environ["RUN_INSTAGRAM_PUBLISHING_POSTGRES_TESTS"] = "1"
        from tests.test_instagram_publishing_postgres import InstagramPublishingPostgresTests as selected
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(selected)
    if suite.countTestCases() != expected:
        raise RuntimeError("Unexpected test count.")
    return suite

class SafeResult(unittest.TestResult):
    def _exc_info_to_string(self, err, test):
        # Never print connection strings, SQL parameters, raw exceptions or locals.
        trace = err[2]
        line = None
        while trace:
            if trace.tb_frame.f_code.co_filename.endswith(("test_instagram_publishing_postgres.py",
                                                         "test_instagram_video_postgres.py")):
                line = trace.tb_lineno
            trace = trace.tb_next
        return f"{err[0].__name__} at test module line {line}"

try:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        suite = load_suite()
        if not validate:
            result = SafeResult()
            result.failfast = True
            suite.run(result)
except Exception as exc:
    sys.exit("Runner stopped safely: " + type(exc).__name__)

if validate:
    print(f"Validated imports, PostgreSQL DDL compilation and {expected} test definitions. No connections or tests.")
else:
    for test, issue in result.errors + result.failures:
        print(test.id(), issue)
    print(f"Ran {result.testsRun}/{expected}; failures={len(result.failures)}; errors={len(result.errors)}; skipped={len(result.skipped)}")
    if not result.wasSuccessful() or result.skipped or result.testsRun != expected:
        sys.exit("Incomplete run. Check preflight, failure location and disposable schema cleanup.")
    print(f"PASS: {expected} Instagram publishing tests and schema cleanup.")
'@

$Runner | & $Python -I -B - $Project $Mode $SuiteName
if ($LASTEXITCODE -ne 0) {
    throw 'Instagram PostgreSQL verification did not complete successfully.'
}
