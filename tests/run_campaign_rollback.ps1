[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$pgBin = 'C:\Program Files\PostgreSQL\18\bin'
$psql = Join-Path $pgBin 'psql.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Project virtual environment not found.' }
if (-not (Test-Path -LiteralPath $psql -PathType Leaf)) { throw 'PostgreSQL 18 psql.exe not found.' }
$hostName = '127.0.0.1'; $port = '55432'; $db = 'socialmedia_campaign_pre018_verify'
$cluster = 'D:\PostgreSQL\reconciliation-test-cluster'; $role = 'campaign_compat_runtime'
$passFile = Join-Path ([IO.Path]::GetTempPath()) ('campaign-rollback-pgpass-' + [guid]::NewGuid().ToString('N'))
$temporary = @($passFile); $keys = @('PGPASSFILE','PYTHON_DOTENV_DISABLED','PYTHONPATH','POSTGRES_HOST','POSTGRES_PORT','POSTGRES_USER','POSTGRES_PASSWORD','POSTGRES_DB','CAMPAIGN_ROLLBACK_TEST_ENABLED','CAMPAIGN_ROLLBACK_HOST','CAMPAIGN_ROLLBACK_PORT','CAMPAIGN_ROLLBACK_DB','CAMPAIGN_ROLLBACK_CLUSTER','CAMPAIGN_ROLLBACK_RUNTIME_URL','CAMPAIGN_ROLLBACK_ADMIN_URL','CAMPAIGN_ROLLBACK_PSQL','LOADTEST_META_BLOCK','LOADTEST_WORKERS_DISABLED','PUBLISHING_SCHEDULER_ENABLED','WORKER_ENABLED','FACEBOOK_VIDEO_WORKER_ENABLED','FACEBOOK_REEL_WORKER_ENABLED','INSTAGRAM_AUTO_SYNC_ENABLED')
$saved = @{}; foreach ($key in $keys) { $saved[$key] = [Environment]::GetEnvironmentVariable($key, 'Process') }
try {
    if (-not (Test-Path -LiteralPath $cluster -PathType Container)) { throw 'Approved cluster path not found.' }
    $admin = Read-Host 'PostgreSQL admin password' -AsSecureString
    $runtime = Read-Host 'Compatibility runtime password' -AsSecureString
    $a = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($admin)
    $r = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($runtime)
    try { $ap = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($a); $rp = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($r) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($a); [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($r) }
    [IO.File]::WriteAllText($passFile, '')
    $acl = New-Object System.Security.AccessControl.FileSecurity; $acl.SetAccessRuleProtection($true,$false)
    $rule = New-Object System.Security.AccessControl.FileSystemAccessRule([Security.Principal.WindowsIdentity]::GetCurrent().Name,'FullControl','Allow')
    $acl.AddAccessRule($rule); Set-Acl -LiteralPath $passFile -AclObject $acl
    $check = Get-Acl -LiteralPath $passFile
    if (-not $check.AreAccessRulesProtected -or $check.Access.Count -ne 1) { throw 'Password-file ACL is not restricted.' }
    [IO.File]::WriteAllText($passFile, "${hostName}:${port}:${db}:postgres:$ap`n${hostName}:${port}:${db}:${role}:$rp`n")
    $env:PGPASSFILE=$passFile; $env:PYTHON_DOTENV_DISABLED='1'; $env:PYTHONPATH=(Join-Path $root 'scripts')
    $env:POSTGRES_HOST=$hostName; $env:POSTGRES_PORT=$port; $env:POSTGRES_USER=$role; $env:POSTGRES_PASSWORD=$rp; $env:POSTGRES_DB=$db
    $env:CAMPAIGN_ROLLBACK_TEST_ENABLED='1'; $env:CAMPAIGN_ROLLBACK_HOST=$hostName; $env:CAMPAIGN_ROLLBACK_PORT=$port; $env:CAMPAIGN_ROLLBACK_DB=$db; $env:CAMPAIGN_ROLLBACK_CLUSTER=$cluster
    $env:CAMPAIGN_ROLLBACK_RUNTIME_URL="postgresql+psycopg://${role}@${hostName}:${port}/${db}"
    $env:CAMPAIGN_ROLLBACK_ADMIN_URL="postgresql+psycopg://postgres@${hostName}:${port}/${db}"; $env:CAMPAIGN_ROLLBACK_PSQL=$psql
    $env:LOADTEST_META_BLOCK='1'; $env:LOADTEST_WORKERS_DISABLED='1'; $env:PUBLISHING_SCHEDULER_ENABLED='0'; $env:WORKER_ENABLED='0'; $env:FACEBOOK_VIDEO_WORKER_ENABLED='0'; $env:FACEBOOK_REEL_WORKER_ENABLED='0'; $env:INSTAGRAM_AUTO_SYNC_ENABLED='0'
    & $python -m pytest -q tests/test_campaign_rollback_postgres.py
    exit $LASTEXITCODE
} finally {
    Remove-Item -LiteralPath $passFile -Force -ErrorAction SilentlyContinue
    foreach ($key in $keys) { [Environment]::SetEnvironmentVariable($key, $saved[$key], 'Process') }
    $ap = $null; $rp = $null
}
