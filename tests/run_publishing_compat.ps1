[CmdletBinding()]
param([ValidateSet('Pre018','Post018')][string]$Mode)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Project virtual environment not found.' }
$hostName = '127.0.0.1'; $port = '55432'
$db = 'socialmedia_campaign_pre018_verify'
$runtimeRole = 'campaign_compat_runtime'
$cluster = 'D:\PostgreSQL\reconciliation-test-cluster'
$pgBin = 'C:\Program Files\PostgreSQL\18\bin'
$pgIsReady = Join-Path $pgBin 'pg_isready.exe'
$passFile = Join-Path ([IO.Path]::GetTempPath()) ('publishing-compat-pgpass-' + [guid]::NewGuid().ToString('N'))
$media = Join-Path ([IO.Path]::GetTempPath()) ('publishing-compat-media-' + [guid]::NewGuid().ToString('N'))
$temporaryPaths = @($passFile, $media)
$environmentKeys = @('PYTHON_DOTENV_DISABLED','PYTHONPATH','POSTGRES_HOST','POSTGRES_PORT','POSTGRES_USER','POSTGRES_PASSWORD','POSTGRES_DB','PGPASSFILE','PUBLISHING_COMPAT_TEST_ENABLED','PUBLISHING_COMPAT_HOST','PUBLISHING_COMPAT_PORT','PUBLISHING_COMPAT_DB','PUBLISHING_COMPAT_MODE','PUBLISHING_COMPAT_RUNTIME_URL','PUBLISHING_COMPAT_ADMIN_URL','MEDIA_STORAGE_DIR','LOADTEST_META_BLOCK','LOADTEST_WORKERS_DISABLED','PUBLISHING_SCHEDULER_ENABLED','WORKER_ENABLED','FACEBOOK_VIDEO_WORKER_ENABLED','FACEBOOK_REEL_WORKER_ENABLED','INSTAGRAM_AUTO_SYNC_ENABLED')
$savedEnvironment = @{}
foreach ($key in $environmentKeys) { $savedEnvironment[$key] = [Environment]::GetEnvironmentVariable($key, 'Process') }
try {
    if (-not (Test-Path -LiteralPath $cluster -PathType Container)) { throw 'Approved PostgreSQL cluster path not found.' }
    if (-not (Test-Path -LiteralPath $pgIsReady -PathType Leaf)) { throw 'PostgreSQL 18 pg_isready.exe not found.' }
    if ((& $pgIsReady -h $hostName -p $port) -notmatch 'accepting connections') { throw 'Approved PostgreSQL endpoint is unavailable.' }
    $adminPassword = Read-Host 'PostgreSQL admin password' -AsSecureString
    $runtimePassword = Read-Host 'Compatibility runtime password' -AsSecureString
    $a = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($adminPassword)
    $r = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($runtimePassword)
    try { $ap = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($a); $rp = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($r) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($a); [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($r) }
    New-Item -ItemType Directory -Path $media -Force | Out-Null
    [IO.File]::WriteAllText($passFile, '')
    if (-not (Test-Path -LiteralPath $passFile -PathType Leaf)) { throw 'Could not create temporary password file.' }
    $acl = New-Object System.Security.AccessControl.FileSecurity
    $acl.SetAccessRuleProtection($true, $false)
    $rule = New-Object System.Security.AccessControl.FileSystemAccessRule([Security.Principal.WindowsIdentity]::GetCurrent().Name, 'FullControl', 'Allow')
    $acl.AddAccessRule($rule)
    Set-Acl -LiteralPath $passFile -AclObject $acl
    $verifiedAcl = Get-Acl -LiteralPath $passFile
    if (-not $verifiedAcl.AreAccessRulesProtected -or $verifiedAcl.Access.Count -ne 1) { throw 'Temporary password file ACL is not restricted.' }
    [IO.File]::WriteAllText($passFile, "${hostName}:${port}:${db}:postgres:$ap`n${hostName}:${port}:${db}:${runtimeRole}:$rp`n")
    $env:PGPASSFILE = $passFile; $env:PYTHON_DOTENV_DISABLED = '1'; $env:PYTHONPATH = (Join-Path $root 'scripts')
    $env:PUBLISHING_COMPAT_TEST_ENABLED = '1'; $env:PUBLISHING_COMPAT_HOST = $hostName; $env:PUBLISHING_COMPAT_PORT = $port
    $env:PUBLISHING_COMPAT_DB = $db; $env:PUBLISHING_COMPAT_MODE = $Mode.ToLowerInvariant()
    $env:PUBLISHING_COMPAT_RUNTIME_URL = "postgresql+psycopg://${runtimeRole}@${hostName}:${port}/${db}"
    $env:PUBLISHING_COMPAT_ADMIN_URL = "postgresql+psycopg://postgres@${hostName}:${port}/${db}"
    # database.py reads these variables while pytest imports conftest.py and
    # application modules. Set them before launching pytest so its engine is
    # constructed for the isolated runtime database, not the default .env DB.
    $env:POSTGRES_HOST = $hostName
    $env:POSTGRES_PORT = $port
    $env:POSTGRES_USER = $runtimeRole
    $env:POSTGRES_PASSWORD = $rp
    $env:POSTGRES_DB = $db
    $env:MEDIA_STORAGE_DIR = $media; $env:LOADTEST_META_BLOCK = '1'; $env:LOADTEST_WORKERS_DISABLED = '1'
    $env:PUBLISHING_SCHEDULER_ENABLED = '0'; $env:WORKER_ENABLED = '0'; $env:FACEBOOK_VIDEO_WORKER_ENABLED = '0'; $env:FACEBOOK_REEL_WORKER_ENABLED = '0'; $env:INSTAGRAM_AUTO_SYNC_ENABLED = '0'
    & $python -m pytest -q tests/test_publishing_postgres_compat.py
    exit $LASTEXITCODE
} finally {
    try {
        foreach ($path in $temporaryPaths) {
            if (Test-Path -LiteralPath $path) {
                Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction SilentlyContinue
            }
        }
    }
    finally {
        foreach ($key in $environmentKeys) { [Environment]::SetEnvironmentVariable($key, $savedEnvironment[$key], 'Process') }
        $adminPassword = $null; $runtimePassword = $null; $ap = $null; $rp = $null
    }
}
