# Dot-source this file in a disposable PowerShell session only. It never reads .env.
$ErrorActionPreference = 'Stop'
$env:PYTHON_DOTENV_DISABLED = '1'
$runtimeCredential = Get-Credential -Message 'Enter the isolated loadtest_runtime database credential'
if (-not $runtimeCredential.UserName -or -not $runtimeCredential.Password) { throw 'Runtime credential is required.' }
$env:POSTGRES_USER = $runtimeCredential.UserName
$env:POSTGRES_PASSWORD = $runtimeCredential.GetNetworkCredential().Password
if ($env:POSTGRES_USER -ne 'loadtest_runtime') { throw 'Only loadtest_runtime is permitted.' }
$env:POSTGRES_HOST = '127.0.0.1'; $env:POSTGRES_PORT = '55432'; $env:POSTGRES_DB = 'socialmedia_load_test'
$env:LOADTEST_DATABASE_URL = 'postgresql+psycopg://loadtest_runtime@127.0.0.1:55432/socialmedia_load_test'
$env:LOADTEST_API_BASE_URL = 'http://127.0.0.1:8001'
$env:LOADTEST_HOST = '127.0.0.1'
$env:LOADTEST_PORT = '8001'
$env:LOADTEST_DB_POOL_SIZE = '5'
$env:LOADTEST_DB_MAX_OVERFLOW = '2'
$env:LOADTEST_MEDIA_DIR = 'D:\Backend\.loadtest_media'
$env:LOADTEST_SESSIONS_FILE = 'D:\Backend\.loadtest-sessions.json'
$env:LOADTEST_SESSION_COUNT = '100'
if ([string]::IsNullOrWhiteSpace($env:BACKEND_SESSION_SIGNING_KEY)) {
    $keyBytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($keyBytes) } finally { $rng.Dispose() }
    if (($keyBytes | Where-Object { $_ -ne 0 }).Count -eq 0) { throw 'Failed to generate a non-zero signing key.' }
    $env:BACKEND_SESSION_SIGNING_KEY = [Convert]::ToBase64String($keyBytes)
}
if ($env:BACKEND_SESSION_SIGNING_KEY.Length -lt 32) { throw 'Signing key is missing or too short.' }
$env:LOADTEST_META_BLOCK = '1'
$env:LOADTEST_WORKERS_DISABLED = '1'
$env:LOADTEST_WARMUP_SECONDS = '5'
$env:LOADTEST_STEADY_SECONDS = '30'
$env:LOADTEST_COOLDOWN_SECONDS = '5'
$runtimeCredential = $null
