[CmdletBinding()]
param([ValidatePattern('^(10|25|50|100)(,(10|25|50|100))*$')][string]$Users = '10,25,50,100')
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$runner = Join-Path $PSScriptRoot 'run_instagram_publishing_postgres.ps1'
if (-not $env:INSTAGRAM_BUSINESS_TEST_DATABASE_URL -and -not $env:INSTAGRAM_ACCOUNT_TEST_DATABASE_URL) {
    $password = Read-Host 'Restricted instagram_test_runner password' -AsSecureString
    if (-not $password.Length) { throw 'Test password required.' }
    $credential = [System.Net.NetworkCredential]::new('instagram_test_runner', $password)
    $env:INSTAGRAM_BUSINESS_TEST_DATABASE_URL = 'postgresql+psycopg://instagram_test_runner:' +
        [Uri]::EscapeDataString($credential.Password) + '@127.0.0.1:5432/instagram_migration011_test'
    $env:INSTAGRAM_ACCOUNT_TEST_DATABASE_URL = $env:INSTAGRAM_BUSINESS_TEST_DATABASE_URL
    $owned = $true
}
try {
    & powershell -ExecutionPolicy Bypass -File $runner -OwnershipTests
    if ($LASTEXITCODE -ne 0) { throw 'OwnershipTests failed.' }
    & powershell -ExecutionPolicy Bypass -File $runner -LoginLoadTest -Users $Users
    if ($LASTEXITCODE -ne 0) { throw 'LoginLoadTest failed.' }
} finally {
    if ($owned) {
        $env:INSTAGRAM_BUSINESS_TEST_DATABASE_URL = $null
        $env:INSTAGRAM_ACCOUNT_TEST_DATABASE_URL = $null
        $credential = $null
        if ($password) { $password.Dispose() }
    }
}
