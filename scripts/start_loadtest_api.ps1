$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
. (Join-Path $root 'loadtest_config.example.ps1')
$env:PYTHON_DOTENV_DISABLED = '1'
if ($env:POSTGRES_USER -ne 'loadtest_runtime' -or [string]::IsNullOrWhiteSpace($env:POSTGRES_PASSWORD)) { throw 'Explicit loadtest_runtime credentials are required.' }
if ([string]::IsNullOrWhiteSpace($env:BACKEND_SESSION_SIGNING_KEY)) { throw 'Shared synthetic signing key is required.' }
$env:PYTHONPATH = (Join-Path $root 'scripts')
$env:LOADTEST_API_PROCESS_ID_FILE = 'D:\Backend\.loadtest-api.pid'
$env:POSTGRES_HOST = '127.0.0.1'; $env:POSTGRES_PORT = '55432'; $env:POSTGRES_DB = 'socialmedia_load_test'
$env:DB_POOL_SIZE = '5'; $env:DB_MAX_OVERFLOW = '2'; $env:MEDIA_STORAGE_DIR = $env:LOADTEST_MEDIA_DIR
$env:PUBLISHING_SCHEDULER_ENABLED = '0'; $env:FACEBOOK_VIDEO_WORKER_ENABLED = '0'; $env:PUBLISHING_FACEBOOK_VIDEO_ENABLED = '0'
$env:META_VIDEO_SUBMISSION_ENABLED = '0'; $env:META_VIDEO_POLLING_ENABLED = '0'; $env:INSTAGRAM_AUTO_SYNC_ENABLED = '0'
$env:INSTAGRAM_ACCESS_TOKEN = 'synthetic-blocked'; $env:FACEBOOK_PAGE_ACCESS_TOKEN = 'synthetic-blocked'; $env:FACEBOOK_APP_SECRET = 'synthetic-blocked'
if ($env:POSTGRES_HOST -ne '127.0.0.1' -or $env:POSTGRES_PORT -ne '55432' -or $env:POSTGRES_DB -ne 'socialmedia_load_test') { throw 'Refusing non-isolated database configuration.' }
if ($env:LOADTEST_META_BLOCK -ne '1' -or $env:LOADTEST_WORKERS_DISABLED -ne '1') { throw 'Refusing without network blocking and worker disablement.' }
& (Join-Path $root '.venv\Scripts\python.exe') -m uvicorn main:app --host 127.0.0.1 --port 8001
