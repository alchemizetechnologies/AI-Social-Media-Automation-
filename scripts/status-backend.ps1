[CmdletBinding()]
param([string]$RuntimePath)
$root=Split-Path -Parent $PSScriptRoot
$runtime=(Join-Path $root '.runtime'); if($RuntimePath){$runtime=$RuntimePath}
& (Join-Path $root '.venv\Scripts\python.exe') (Join-Path $PSScriptRoot 'backend_supervisor.py') status --runtime $runtime --health
exit $LASTEXITCODE
