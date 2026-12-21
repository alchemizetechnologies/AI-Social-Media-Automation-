[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$Project = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Project '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw 'Project virtual environment not found.' }
$owned = $false
$temporaryKeys = @{
    PYTHON_DOTENV_DISABLED = '1'
    POSTGRES_HOST = '127.0.0.1'
    POSTGRES_PORT = '1'
    POSTGRES_DB = 'disabled'
    POSTGRES_USER = 'disabled'
    POSTGRES_PASSWORD = 'disabled'
    RUN_INSTAGRAM_ACCOUNT_POSTGRES_TESTS = '1'
    RUN_INSTAGRAM_BUSINESS_POSTGRES_TESTS = '1'
}
$savedValues = @{}
foreach ($key in $temporaryKeys.Keys) {
    $savedValues[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
    [Environment]::SetEnvironmentVariable($key, $temporaryKeys[$key], 'Process')
}
if (-not $env:INSTAGRAM_BUSINESS_TEST_DATABASE_URL -and -not $env:INSTAGRAM_ACCOUNT_TEST_DATABASE_URL) {
    $password = Read-Host 'Restricted instagram_test_runner password' -AsSecureString
    if (-not $password.Length) { throw 'Test password required.' }
    $credential = [System.Net.NetworkCredential]::new('instagram_test_runner', $password)
    $url = 'postgresql+psycopg://instagram_test_runner:' + [Uri]::EscapeDataString($credential.Password) +
        '@127.0.0.1:5432/instagram_migration011_test'
    $env:INSTAGRAM_BUSINESS_TEST_DATABASE_URL = $url
    $env:INSTAGRAM_ACCOUNT_TEST_DATABASE_URL = $url
    $owned = $true
}
try {
    Push-Location $Project
    try {
        & $Python -B -m pytest -v -rs `
            'tests/test_instagram_account_postgres.py' `
            'tests/test_instagram_business_postgres.py'
        if ($LASTEXITCODE -ne 0) { throw 'Original ownership PostgreSQL pytest suites failed; native teardown did not verify clean schemas.' }
        Write-Output 'Native pytest teardown completed; both disposable schemas passed their in-test absence checks.'
    } finally {
        Pop-Location
    }
} finally {
    if ($owned) {
        $env:INSTAGRAM_BUSINESS_TEST_DATABASE_URL = $null
        $env:INSTAGRAM_ACCOUNT_TEST_DATABASE_URL = $null
        $credential = $null
        if ($password) { $password.Dispose() }
    }
    foreach ($key in $temporaryKeys.Keys) {
        [Environment]::SetEnvironmentVariable($key, $savedValues[$key], 'Process')
    }
}
