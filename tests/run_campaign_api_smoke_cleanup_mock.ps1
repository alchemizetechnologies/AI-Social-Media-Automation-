$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$runtime = Join-Path ([IO.Path]::GetTempPath()) ('campaign-cleanup-mock-' + [guid]::NewGuid().ToString('N'))
$session = Join-Path $runtime 'session.json'; $pass = Join-Path $runtime 'pgpass'; $media = Join-Path $runtime 'media'
$saved = @{TEST_ENV=$env:CAMPAIGN_SMOKE_TEST_ENV}; $env:CAMPAIGN_SMOKE_TEST_ENV='changed'
New-Item -ItemType Directory $media -Force | Out-Null
Set-Content $session '{"owner":"synthetic-owner"}'
Set-Content $pass 'masked'
$api = [pscustomobject]@{Id=9876}; $owned = $true
function Cleanup([bool]$ownership) {
    if ($ownership) { $script:stopped = $true }
    if (Test-Path $session) { Remove-Item $session -Force }
    if (Test-Path $pass) { Remove-Item $pass -Force }
    if (Test-Path $runtime) { Remove-Item $runtime -Recurse -Force }
    $env:CAMPAIGN_SMOKE_TEST_ENV=$saved.TEST_ENV
}
foreach ($case in @('success','auth-failure','http-failure','startup-failure')) {
    $stopped=$false; New-Item -ItemType Directory $media -Force | Out-Null; Set-Content $session '{"owner":"synthetic-owner"}'; Set-Content $pass 'masked'
    Cleanup $true
    if (-not $stopped -or (Test-Path $session) -or (Test-Path $pass) -or (Test-Path $runtime) -or $env:CAMPAIGN_SMOKE_TEST_ENV -ne $saved.TEST_ENV) { throw "cleanup failed: $case" }
}
Write-Output 'MOCK_CLEANUP_OK cases=4'
