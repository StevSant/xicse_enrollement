$ErrorActionPreference = 'Continue'

$projectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$uvPath = Join-Path $env:USERPROFILE '.local\bin\uv.exe'
$logPath = Join-Path $projectDir 'scheduled-run.log'
$retryDelaySeconds = 30

Set-Location -LiteralPath $projectDir

$target = (Get-Date).Date.AddHours(18)
if ((Get-Date) -ge $target) {
    $target = $target.AddDays(1)
}
$waitSeconds = [Math]::Ceiling(($target - (Get-Date)).TotalSeconds)
"[$(Get-Date -Format o)] Waiting until $($target.ToString('o')) ($waitSeconds seconds)" | Add-Content -LiteralPath $logPath
if ($waitSeconds -gt 0) {
    Start-Sleep -Seconds $waitSeconds
}

$attempt = 0
while ($true) {
    $attempt++
    "[$(Get-Date -Format o)] Starting attempt $attempt`: uv run .\main.py" | Add-Content -LiteralPath $logPath
    & $uvPath run .\main.py *>> $logPath
    $exitCode = $LASTEXITCODE
    "[$(Get-Date -Format o)] Attempt $attempt finished with exit code $exitCode" | Add-Content -LiteralPath $logPath

    if ($exitCode -eq 0) {
        "[$(Get-Date -Format o)] Enrollment completed successfully; stopping retries." | Add-Content -LiteralPath $logPath
        exit 0
    }

    "[$(Get-Date -Format o)] Enrollment did not complete; retrying in $retryDelaySeconds seconds." | Add-Content -LiteralPath $logPath
    Start-Sleep -Seconds $retryDelaySeconds
}

