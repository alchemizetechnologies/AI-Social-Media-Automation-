$ErrorActionPreference = 'Stop'
$script:seen = @()
function Invoke-WebRequest {
    param([string]$Uri,[string]$Method,[hashtable]$Headers,[switch]$UseBasicParsing,[int]$TimeoutSec,[string]$Body,[string]$ContentType,[object]$WebSession)
    $script:seen += [pscustomobject]@{Uri=$Uri; Method=$Method; Headers=$Headers; Body=$Body; ContentType=$ContentType; WebSession=$WebSession}
    [pscustomobject]@{StatusCode=if($Uri -match 'unauth') {401} elseif($Uri -match 'csrf') {403} else {200}}
}
function Status([string]$name,[string]$url,[int[]]$expected,[string]$method='Get',[hashtable]$headers=@{},[string]$body=$null,[string]$contentType=$null,[object]$webSession=$null) {
    $params=@{Uri=$url;Method=$method;Headers=$headers;UseBasicParsing=$true;TimeoutSec=5}
    if($webSession){$params.WebSession=$webSession}
    if($method.ToUpperInvariant() -notin @('GET','HEAD') -and -not [string]::IsNullOrEmpty($body)){ $params.Body=$body; if($contentType){$params.ContentType=$contentType} }
    $response=Invoke-WebRequest @params
    if($expected -notcontains [int]$response.StatusCode){throw "unexpected"}
}
$session=New-Object Microsoft.PowerShell.Commands.WebRequestSession
Status -name 'health' -url 'http://127.0.0.1:8001/' -expected @(200)
Status -name 'swagger' -url 'http://127.0.0.1:8001/docs' -expected @(200)
Status -name 'redoc' -url 'http://127.0.0.1:8001/redoc' -expected @(200)
Status -name 'unauthenticated' -url 'http://127.0.0.1:8001/unauth' -expected @(401)
Status -name 'authenticated read' -url 'http://127.0.0.1:8001/campaigns' -expected @(200) -webSession $session
Status -name 'missing csrf' -url 'http://127.0.0.1:8001/csrf' -expected @(403) -method Post -body '{"name":"x"}' -contentType 'application/json' -webSession $session
$script:seen | ForEach-Object {
    if($_.Method -in @('GET','HEAD') -and $_.Body){throw 'GET/HEAD body present'}
}
$mutation=$script:seen | Where-Object Method -EQ 'Post' | Select-Object -First 1
if($mutation.Body -ne '{"name":"x"}' -or $mutation.ContentType -ne 'application/json' -or -not $mutation.WebSession){throw 'mutation parameters invalid'}
Write-Output ("MOCK_HTTP_OK requests={0}" -f $script:seen.Count)
