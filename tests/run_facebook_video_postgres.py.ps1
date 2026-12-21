[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$Project = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Project '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw 'Project virtual environment not found.' }
$owned = $false
$keys = @{
    PYTHON_DOTENV_DISABLED='1'; POSTGRES_HOST='127.0.0.1'; POSTGRES_PORT='1';
    POSTGRES_DB='disabled'; POSTGRES_USER='disabled'; POSTGRES_PASSWORD='disabled';
    RUN_FACEBOOK_VIDEO_POSTGRES_TRIGGER_TESTS='1'; RUN_FACEBOOK_VIDEO_WORKER_POSTGRES_TESTS='1'
}
$saved=@{}
foreach($key in $keys.Keys){$saved[$key]=[Environment]::GetEnvironmentVariable($key,'Process'); [Environment]::SetEnvironmentVariable($key,$keys[$key],'Process')}
if(-not $env:FACEBOOK_VIDEO_TEST_DATABASE_URL -and -not $env:FACEBOOK_VIDEO_WORKER_TEST_DATABASE_URL){
    $password=Read-Host 'Restricted video_test_runner password' -AsSecureString
    if(-not $password.Length){throw 'Test password required.'}
    $credential=[System.Net.NetworkCredential]::new('video_test_runner',$password)
    $escaped=[Uri]::EscapeDataString($credential.Password)
    $env:FACEBOOK_VIDEO_TEST_DATABASE_URL="postgresql+psycopg://video_test_runner:$escaped@127.0.0.1:5432/facebook_video_trigger_test"
    $env:FACEBOOK_VIDEO_WORKER_TEST_DATABASE_URL="postgresql+psycopg://video_test_runner:$escaped@127.0.0.1:5432/facebook_video_worker_test"
    $owned=$true
}
try{
    Push-Location $Project
    try{
        & $Python -B -m pytest -v -rs tests/test_facebook_video_model_foundation.py tests/test_facebook_video_worker.py
        if($LASTEXITCODE -ne 0){throw 'Facebook video PostgreSQL verification failed; native schema cleanup was not accepted.'}
        Write-Output 'Native trigger and worker schema cleanup completed successfully.'
    }finally{Pop-Location}
}finally{
    if($owned){$env:FACEBOOK_VIDEO_TEST_DATABASE_URL=$null;$env:FACEBOOK_VIDEO_WORKER_TEST_DATABASE_URL=$null;$credential=$null;if($password){$password.Dispose()}}
    foreach($key in $keys.Keys){[Environment]::SetEnvironmentVariable($key,$saved[$key],'Process')}
}
