[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$pgBin = 'C:\Program Files\PostgreSQL\18\bin'
$runtime = Join-Path ([IO.Path]::GetTempPath()) ('campaign-api-smoke-' + [guid]::NewGuid().ToString('N'))
$media = Join-Path $runtime 'media'
$sessionFile = Join-Path $runtime 'session.json'
$passFile = Join-Path $runtime 'pgpass'
$api = $null
$ownedCreated = $null
$ownedCommand = $null
$saved = @{}
$keys = @('PYTHON_DOTENV_DISABLED','PYTHONPATH','LOADTEST_META_BLOCK','LOADTEST_WORKERS_DISABLED','POSTGRES_HOST','POSTGRES_PORT','POSTGRES_DB','POSTGRES_USER','POSTGRES_PASSWORD','PGPASSFILE','MEDIA_STORAGE_DIR','BACKEND_SESSION_SIGNING_KEY','PUBLISHING_SCHEDULER_ENABLED','WORKER_ENABLED','FACEBOOK_VIDEO_WORKER_ENABLED','FACEBOOK_REEL_WORKER_ENABLED','INSTAGRAM_AUTO_SYNC_ENABLED','PUBLISHING_FACEBOOK_VIDEO_ENABLED','PUBLISHING_FACEBOOK_REELS_ENABLED','META_VIDEO_SUBMISSION_ENABLED','META_VIDEO_POLLING_ENABLED','CAMPAIGN_SMOKE_ADMIN_PASSWORD','CAMPAIGN_SMOKE_RUNTIME_PASSWORD')
foreach ($key in $keys) { $saved[$key] = [Environment]::GetEnvironmentVariable($key, 'Process') }

function Read-Plain([string]$label) {
    $secure = Read-Host -Prompt $label -AsSecureString
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
}
function PgPass([string]$value) { return $value.Replace('\','\\').Replace(':','\:') }
function Fail([string]$message) { throw $message }
function Status([string]$name, [string]$url, [int[]]$expected, [string]$method = 'Get', [hashtable]$headers = @{}, [string]$body = $null, [string]$contentType = $null, [Microsoft.PowerShell.Commands.WebRequestSession]$webSession = $null) {
    Write-Host ("HTTP {0} {1} expected={2}" -f $method.ToUpperInvariant(), $name, ($expected -join ','))
    $response = $null; $statusCode = $null
    try {
        $params = @{Uri=$url; Method=$method; Headers=$headers; UseBasicParsing=$true; TimeoutSec=5}
        if ($webSession) { $params.WebSession = $webSession }
        if ($method.ToUpperInvariant() -notin @('GET','HEAD') -and -not [string]::IsNullOrEmpty($body)) { $params.Body=$body; if ($contentType) { $params.ContentType=$contentType } }
        $response = Invoke-WebRequest @params
        $statusCode = [int]$response.StatusCode
    } catch {
        if (-not $_.Exception.Response) { throw "Transport failure for ${name}: $($_.Exception.Message)" }
        $response = $_.Exception.Response
        $statusCode = [int]$response.StatusCode
    }
    Write-Host ("HTTP {0} {1} actual={2}" -f $method.ToUpperInvariant(), $name, $statusCode)
    if ($expected -notcontains $statusCode) { throw "Unexpected HTTP status for ${url}: $statusCode" }
    return $response
}
try {
    New-Item -ItemType Directory -Path $media -Force | Out-Null
    $adminPassword = Read-Plain 'PostgreSQL postgres password'
    $runtimePassword = Read-Plain 'PostgreSQL campaign_test_runtime password'
    $saved['PGPASSWORD'] = [Environment]::GetEnvironmentVariable('PGPASSWORD','Process')
    [IO.File]::WriteAllLines($passFile, @(
        "127.0.0.1:55432:socialmedia_campaign_test:postgres:$(PgPass $adminPassword)",
        "127.0.0.1:55432:socialmedia_campaign_test:campaign_test_runtime:$(PgPass $runtimePassword)"))
    $env:PGPASSFILE = $passFile
    $acl = New-Object System.Security.AccessControl.FileSecurity
    $acl.SetAccessRuleProtection($true, $false)
    $rule = New-Object System.Security.AccessControl.FileSystemAccessRule([Security.Principal.WindowsIdentity]::GetCurrent().Name, 'FullControl', 'Allow')
    $acl.AddAccessRule($rule); Set-Acl -LiteralPath $passFile -AclObject $acl
    if ((Get-Acl -LiteralPath $passFile).Access.Count -ne 1) { Fail 'pgpass ACL is not restricted.' }

    if (Get-NetTCPConnection -LocalPort 8001 -State Listen -ErrorAction SilentlyContinue) { Fail 'Port 8001 is already in use.' }
    $env:LOADTEST_META_BLOCK = '1'; $env:LOADTEST_WORKERS_DISABLED = '1'
    $env:CAMPAIGN_SMOKE_ADMIN_PASSWORD = $adminPassword; $env:CAMPAIGN_SMOKE_RUNTIME_PASSWORD = $runtimePassword
    $resolvedRoot = (Resolve-Path -LiteralPath $root).Path
    $env:PYTHON_DOTENV_DISABLED = '1'; $env:PYTHONPATH = "$resolvedRoot$([IO.Path]::PathSeparator)$(Join-Path $resolvedRoot 'scripts')"
    $env:POSTGRES_HOST = '127.0.0.1'; $env:POSTGRES_PORT = '55432'; $env:POSTGRES_DB = 'socialmedia_campaign_test'; $env:POSTGRES_USER = 'campaign_test_runtime'; $env:POSTGRES_PASSWORD = $runtimePassword
    $env:MEDIA_STORAGE_DIR = $media
    $env:BACKEND_SESSION_SIGNING_KEY = [Convert]::ToBase64String((1..48 | ForEach-Object { [byte](Get-Random -Minimum 0 -Maximum 256) }))
    foreach ($key in @('PUBLISHING_SCHEDULER_ENABLED','WORKER_ENABLED','FACEBOOK_VIDEO_WORKER_ENABLED','FACEBOOK_REEL_WORKER_ENABLED','INSTAGRAM_AUTO_SYNC_ENABLED','PUBLISHING_FACEBOOK_VIDEO_ENABLED','PUBLISHING_FACEBOOK_REELS_ENABLED','META_VIDEO_SUBMISSION_ENABLED','META_VIDEO_POLLING_ENABLED')) { Set-Item "Env:$key" '0' }
    $blocked = & $python (Join-Path $PSScriptRoot 'campaign_api_smoke_helper.py') probe
    if ($LASTEXITCODE -ne 0 -or (($blocked -join '').Trim() -ne 'META_BLOCKED_OK')) { Fail 'Meta network blocking was not verified.' }

    & $python (Join-Path $PSScriptRoot 'campaign_api_smoke_helper.py') create $sessionFile
    if ($LASTEXITCODE -ne 0) { Fail 'Synthetic session creation failed.' }
    $api = Start-Process -FilePath $python -ArgumentList '-m','uvicorn','main:app','--host','127.0.0.1','--port','8001' -WorkingDirectory $root -PassThru -WindowStyle Hidden
    $deadline = [DateTime]::UtcNow.AddSeconds(30); $proc = $null
    do {
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $($api.Id)" -ErrorAction SilentlyContinue
        if (-not $proc) { Fail 'API process exited before readiness.' }
        if ($proc.CommandLine -notmatch 'uvicorn.*main:app.*8001') { Fail 'API process ownership check failed.' }
        try { $health = Invoke-WebRequest 'http://127.0.0.1:8001/' -UseBasicParsing -TimeoutSec 2; if ([int]$health.StatusCode -eq 200) { break } } catch { }
        Start-Sleep -Milliseconds 250
    } while ([DateTime]::UtcNow -lt $deadline)
    if (-not $health -or [int]$health.StatusCode -ne 200) { Fail 'API readiness timeout.' }
    $ownedCreated = $proc.CreationDate; $ownedCommand = $proc.CommandLine
    $baselineFile = Join-Path $runtime 'baseline-main.py'
    $baselineText = git -C $root show HEAD:main.py | Out-String
    if ($LASTEXITCODE -ne 0) { Fail 'Committed API baseline is unavailable.' }
    [IO.File]::WriteAllText($baselineFile, $baselineText, (New-Object Text.UTF8Encoding($false)))
    $baselineJson = & $python (Join-Path $PSScriptRoot 'campaign_api_smoke_helper.py') manifest "$baselineFile|/"
    if ($LASTEXITCODE -ne 0) { Fail 'Committed route manifest could not be generated.' }
    $baselineRoutesFile = Join-Path $runtime 'baseline-routes.json'
    [IO.File]::WriteAllText($baselineRoutesFile, ($baselineJson -join "`n"), (New-Object Text.UTF8Encoding($false)))
    $campaignJson = & $python (Join-Path $PSScriptRoot 'campaign_api_smoke_helper.py') manifest "$(Join-Path $root 'campaign_routes.py')|/campaigns"
    if ($LASTEXITCODE -ne 0) { Fail 'Campaign route manifest could not be generated.' }
    $campaignRoutesFile = Join-Path $runtime 'campaign-routes.json'
    [IO.File]::WriteAllText($campaignRoutesFile, ($campaignJson -join "`n"), (New-Object Text.UTF8Encoding($false)))
    $httpOutput = & $python (Join-Path $PSScriptRoot 'campaign_api_smoke_helper.py') http 'http://127.0.0.1:8001' $sessionFile $baselineRoutesFile $campaignRoutesFile
    if ($LASTEXITCODE -ne 0 -or (($httpOutput -join '') -notmatch 'HTTP_SMOKE_OK')) { Fail 'Python HTTP smoke verification failed.' }
    Write-Host 'Campaign API smoke verification passed.'
}
finally {
    if ($api) {
        $current = Get-CimInstance Win32_Process -Filter "ProcessId = $($api.Id)" -ErrorAction SilentlyContinue
        if ($current -and $ownedCreated -and $ownedCommand -and
            $current.CreationDate -eq $ownedCreated -and $current.CommandLine -eq $ownedCommand) {
            Stop-Process -Id $api.Id -Force -ErrorAction SilentlyContinue
        }
    }
    if (Test-Path $sessionFile) {
        try {
            $cleanupOutput = & $python (Join-Path $PSScriptRoot 'campaign_api_smoke_helper.py') cleanup $sessionFile 2>&1
            if ($LASTEXITCODE -ne 0) { Write-Warning ("Synthetic cleanup failed: " + (($cleanupOutput -join ' ') -replace '(postgresql[^ ]+|session|csrf|token|password)=[^ ]+', '$1=<redacted>')) }
        } catch { Write-Warning 'Synthetic cleanup invocation failed; continuing shutdown and environment restoration.' }
    }
    if (Test-Path $runtime) { Remove-Item -LiteralPath $runtime -Recurse -Force -ErrorAction SilentlyContinue }
    foreach ($key in $keys) { [Environment]::SetEnvironmentVariable($key, $saved[$key], 'Process') }
    [Environment]::SetEnvironmentVariable('PGPASSWORD', $saved['PGPASSWORD'], 'Process')
}
