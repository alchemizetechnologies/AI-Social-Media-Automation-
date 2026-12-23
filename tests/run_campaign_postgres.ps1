[CmdletBinding()]
param([switch]$ValidateOnly)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Project virtual environment not found.' }
$temporaryPaths = @()
$saved = @{}
$keys = @('PYTHON_DOTENV_DISABLED','PYTHONPATH','CAMPAIGN_POSTGRES_TEST_ENABLED','CAMPAIGN_POSTGRES_TEST_DATABASE_URL','CAMPAIGN_POSTGRES_ADMIN_URL','CAMPAIGN_POSTGRES_RUNTIME_URL','POSTGRES_USER','POSTGRES_PASSWORD','POSTGRES_HOST','POSTGRES_PORT','POSTGRES_DB','PGPASSFILE','PUBLISHING_SCHEDULER_ENABLED','FACEBOOK_VIDEO_WORKER_ENABLED','FACEBOOK_REEL_WORKER_ENABLED','WORKER_ENABLED','PUBLISHING_FACEBOOK_VIDEO_ENABLED','META_VIDEO_SUBMISSION_ENABLED','META_VIDEO_POLLING_ENABLED','PUBLISHING_FACEBOOK_REELS_ENABLED','INSTAGRAM_AUTO_SYNC_ENABLED','LOADTEST_META_BLOCK','LOADTEST_WORKERS_DISABLED','MEDIA_STORAGE_DIR')
foreach ($key in $keys) { $saved[$key] = [Environment]::GetEnvironmentVariable($key, 'Process') }
$exitCode = 1
$mediaRoot = $null
$passFile = $null

function ConvertTo-PgPassField([string]$value) {
    return $value.Replace('\', '\\').Replace(':', '\:')
}
function Read-PasswordPlain([string]$label) {
    $secure = Read-Host -Prompt $label -AsSecureString
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
}

try {
    $saved['PGPASSWORD'] = [Environment]::GetEnvironmentVariable('PGPASSWORD', 'Process')
    [Environment]::SetEnvironmentVariable('PGPASSWORD', $null, 'Process')
    $adminPassword = Read-PasswordPlain 'PostgreSQL postgres password'
    $runtimePassword = Read-PasswordPlain 'PostgreSQL campaign_test_runtime password'
    $passFile = Join-Path ([System.IO.Path]::GetTempPath()) ('campaign-pgpass-' + [guid]::NewGuid().ToString('N'))
    $temporaryPaths += $passFile
    [IO.File]::WriteAllText($passFile, '')
    if (-not (Test-Path -LiteralPath $passFile -PathType Leaf)) { throw 'Could not create temporary password file.' }
    $lines = @(
        "127.0.0.1:55432:socialmedia_campaign_test:postgres:$(ConvertTo-PgPassField $adminPassword)",
        "127.0.0.1:55432:socialmedia_campaign_test:campaign_test_runtime:$(ConvertTo-PgPassField $runtimePassword)"
    )
    $acl = New-Object System.Security.AccessControl.FileSecurity
    $acl.SetAccessRuleProtection($true, $false)
    $rule = New-Object System.Security.AccessControl.FileSystemAccessRule([Security.Principal.WindowsIdentity]::GetCurrent().Name, 'FullControl', 'Allow')
    $acl.AddAccessRule($rule)
    Set-Acl -LiteralPath $passFile -AclObject $acl
    $verifiedAcl = Get-Acl -LiteralPath $passFile
    if (-not $verifiedAcl.AreAccessRulesProtected -or $verifiedAcl.Access.Count -ne 1) { throw 'Temporary password file ACL is not restricted.' }
    [IO.File]::WriteAllLines($passFile, $lines)

    $mediaRoot = Join-Path ([System.IO.Path]::GetTempPath()) ('campaign-media-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $mediaRoot -Force | Out-Null
    $temporaryPaths += $mediaRoot
    if ([IO.Path]::GetFullPath($mediaRoot).TrimEnd('\') -eq [IO.Path]::GetFullPath((Join-Path $root 'uploaded_media')).TrimEnd('\')) { throw 'Refusing original media directory.' }

    $env:PYTHON_DOTENV_DISABLED = '1'; $env:PYTHONPATH = (Join-Path $root 'scripts')
    $env:CAMPAIGN_POSTGRES_TEST_ENABLED = '1'
    $env:CAMPAIGN_POSTGRES_ADMIN_URL = 'postgresql+psycopg://postgres@127.0.0.1:55432/socialmedia_campaign_test'
    $env:CAMPAIGN_POSTGRES_RUNTIME_URL = 'postgresql+psycopg://campaign_test_runtime@127.0.0.1:55432/socialmedia_campaign_test'
    $env:CAMPAIGN_POSTGRES_TEST_DATABASE_URL = $env:CAMPAIGN_POSTGRES_RUNTIME_URL
    $env:POSTGRES_USER = 'campaign_test_runtime'; $env:POSTGRES_PASSWORD = $runtimePassword
    $env:POSTGRES_HOST = '127.0.0.1'; $env:POSTGRES_PORT = '55432'; $env:POSTGRES_DB = 'socialmedia_campaign_test'
    $env:PGPASSFILE = $passFile; $env:MEDIA_STORAGE_DIR = $mediaRoot
    $env:PUBLISHING_SCHEDULER_ENABLED = '0'; $env:FACEBOOK_VIDEO_WORKER_ENABLED = '0'; $env:FACEBOOK_REEL_WORKER_ENABLED = '0'; $env:WORKER_ENABLED = '0'
    $env:PUBLISHING_FACEBOOK_VIDEO_ENABLED = '0'; $env:META_VIDEO_SUBMISSION_ENABLED = '0'; $env:META_VIDEO_POLLING_ENABLED = '0'; $env:PUBLISHING_FACEBOOK_REELS_ENABLED = '0'; $env:INSTAGRAM_AUTO_SYNC_ENABLED = '0'
    $env:LOADTEST_META_BLOCK = '1'; $env:LOADTEST_WORKERS_DISABLED = '1'
    if ($ValidateOnly) { & $python -m pytest -q tests/test_campaign_postgres.py --collect-only } else { & $python -m pytest -q tests/test_campaign_postgres.py }
    $exitCode = $LASTEXITCODE
}
finally {
    try { foreach ($path in $temporaryPaths) { if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Recurse -Force -ErrorAction Stop } } }
    finally { foreach ($key in $keys) { [Environment]::SetEnvironmentVariable($key, $saved[$key], 'Process') } }
    $adminPassword = $null; $runtimePassword = $null
}
exit $exitCode
