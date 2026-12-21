[CmdletBinding()]
param([switch]$SkipHealthCheck,[string]$RuntimePath,[switch]$TestMode)
$root=Split-Path -Parent $PSScriptRoot
$runtime=(Join-Path $root '.runtime'); if($RuntimePath){$runtime=$RuntimePath}
$args=@('start','--runtime',$runtime)
if($SkipHealthCheck){$args += '--skip-health'}
if($TestMode){$args += '--test'}
& (Join-Path $root '.venv\Scripts\python.exe') (Join-Path $PSScriptRoot 'backend_supervisor.py') @args
exit $LASTEXITCODE
