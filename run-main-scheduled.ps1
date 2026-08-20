$ErrorActionPreference = 'Continue'

$projectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$uvPath = Join-Path $env:USERPROFILE '.local\bin\uv.exe'
$logPath = Join-Path $projectDir 'scheduled-run.log'

Set-Location -LiteralPath $projectDir

"[$(Get-Date -Format o)] Starting: uv run .\main.py" | Add-Content -LiteralPath $logPath
& $uvPath run .\main.py *>> $logPath
$exitCode = $LASTEXITCODE
"[$(Get-Date -Format o)] Finished with exit code $exitCode" | Add-Content -LiteralPath $logPath

exit $exitCode
