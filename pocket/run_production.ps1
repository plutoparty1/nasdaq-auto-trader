param([switch]$NoBrowser, [switch]$SkipStartup)
$ErrorActionPreference = 'Stop'
$pocketHome = $PSScriptRoot
$pocketConfig = Get-Content -LiteralPath (Join-Path $pocketHome 'server-settings.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$pocketPython = [IO.Path]::GetFullPath((Join-Path $pocketHome $pocketConfig.python_path))
$pocketPythonw = Join-Path (Split-Path -Parent $pocketPython) 'pythonw.exe'
$pocketLaunch = Join-Path $pocketHome 'launch.py'
$pocketUrl = 'http://127.0.0.1:' + $pocketConfig.port
& $pocketPython -X utf8 $pocketLaunch --verify
if ($LASTEXITCODE -ne 0) { throw 'Release verification failed. See the review report.' }
$pocketHealth = $null
try { $pocketHealth = Invoke-RestMethod "$pocketUrl/api/health" -TimeoutSec 3 } catch {}
if (-not ($pocketHealth -and $pocketHealth.service -eq 'NasdaqPocket' -and $pocketHealth.build_id -eq $pocketConfig.build_id -and $pocketHealth.worker_alive)) {
    $pocketListeners = @(Get-NetTCPConnection -State Listen -LocalPort $pocketConfig.port -ErrorAction SilentlyContinue)
    if ($pocketListeners.Count -gt 0) {
        if (@($pocketListeners | Where-Object LocalAddress -ne '127.0.0.1').Count -gt 0) { throw 'Unexpected listener address. No process was stopped.' }
        $pocketOwnerId = $pocketListeners[0].OwningProcess
        $pocketOwner = Get-CimInstance Win32_Process -Filter "ProcessId=$pocketOwnerId"
        $pocketAllowedExe = @([IO.Path]::GetFullPath($pocketPython),[IO.Path]::GetFullPath($pocketPythonw))
        $pocketAllowedExe += [IO.Path]::GetFullPath((Join-Path $pocketHome '.venv\Scripts\python.exe'))
        $pocketAllowedExe += [IO.Path]::GetFullPath((Join-Path $pocketHome '.venv\Scripts\pythonw.exe'))
        foreach ($pocketVenvFile in @((Join-Path (Split-Path -Parent (Split-Path -Parent $pocketPython)) 'pyvenv.cfg'),(Join-Path $pocketHome '.venv\pyvenv.cfg'))) {
          $pocketVenvConfig = Get-Content -LiteralPath $pocketVenvFile -Encoding UTF8
          foreach ($pocketLine in $pocketVenvConfig) {
            if ($pocketLine -match '^home\s*=\s*(.+)$') {
                $pocketAllowedExe += [IO.Path]::GetFullPath((Join-Path $Matches[1] 'python.exe'))
                $pocketAllowedExe += [IO.Path]::GetFullPath((Join-Path $Matches[1] 'pythonw.exe'))
            }
          }
        }
        $pocketOldProfile = Join-Path $pocketHome '.pocket-state\production'
        $pocketNewProfile = [IO.Path]::GetFullPath((Join-Path $pocketHome $pocketConfig.production_dir))
        $pocketOwned = $pocketOwner -and ($pocketAllowedExe -contains $pocketOwner.ExecutablePath) -and
            (($pocketOwner.CommandLine.Contains('nasdaq_auto_trader.web') -and
              ($pocketOwner.CommandLine.Contains($pocketOldProfile) -or $pocketOwner.CommandLine.Contains($pocketNewProfile))) -or
             $pocketOwner.CommandLine.Contains($pocketLaunch))
        if (-not $pocketOwned) { throw 'The port belongs to an unverified process. Close that server manually; no process was stopped.' }
        $pocketRuntime = Invoke-WebRequest "$pocketUrl/runtime.js" -UseBasicParsing -TimeoutSec 5
        if ($pocketRuntime.Content -notmatch '^window\.POCKET_RUNTIME=(.+);$') { throw 'Unidentified web service. No process was stopped.' }
        $pocketToken = ($Matches[1] | ConvertFrom-Json).token
        if (-not (Test-Path -LiteralPath (Join-Path $pocketNewProfile 'migration-activated.json'))) {
            $pocketOldConsentPath = Join-Path $pocketOldProfile 'operating_state\NasdaqAutoTrader\pocket_web\recurring-consent.json'
            if (Test-Path -LiteralPath $pocketOldConsentPath) {
                $pocketOldConsent = Get-Content -LiteralPath $pocketOldConsentPath -Raw -Encoding UTF8 | ConvertFrom-Json
                @{enabled=$pocketOldConsent.enabled;consent_id=$pocketOldConsent.consent_id;started_at=$pocketOldConsent.started_at;expires_at=$pocketOldConsent.expires_at} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $pocketNewProfile 'migration-source-period.json') -Encoding UTF8
            }
        }
        Invoke-RestMethod "$pocketUrl/api/off" -Method Post -ContentType 'application/json' -Body '{}' -Headers @{'X-Pocket-Token'=$pocketToken} -TimeoutSec 25 | Out-Null
        Stop-Process -Id $pocketOwnerId -ErrorAction Stop
        Start-Sleep -Seconds 2
    }
}
$pocketBootstrap = Join-Path $pocketHome 'watchdog-bootstrap.py'
$pocketLegacyWatchdog = Join-Path $pocketHome 'nasdaq_auto_trader\pocket_watchdog.py'
$pocketBootstrapHash = (Get-FileHash -LiteralPath $pocketBootstrap -Algorithm SHA256).Hash
$pocketCurrentHash = (Get-FileHash -LiteralPath $pocketLegacyWatchdog -Algorithm SHA256).Hash
if ($pocketCurrentHash -ne $pocketConfig.legacy_watchdog_sha256 -and $pocketCurrentHash -ne $pocketBootstrapHash) {
    throw 'The legacy watchdog was edited after review. No source was overwritten.'
}
if ($pocketCurrentHash -ne $pocketBootstrapHash) {
    Copy-Item -LiteralPath $pocketBootstrap -Destination $pocketLegacyWatchdog
}
& $pocketPython -X utf8 (Join-Path $pocketHome 'migrate_state.py')
if ($LASTEXITCODE -ne 0) { throw 'Safety ledger migration failed. No new server was started.' }
$pocketStartupState = 'skipped'
if (-not $SkipStartup) {
    $pocketTaskName = 'NasdaqPocket-Production-20261018'
    try {
        $pocketUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
        $pocketArguments = '-X utf8 "' + $pocketLaunch + '" --watch'
        $pocketExisting = Get-ScheduledTask -TaskName $pocketTaskName -ErrorAction SilentlyContinue
        if ($pocketExisting -and (@($pocketExisting.Actions).Count -ne 1 -or $pocketExisting.Actions[0].Execute -ne $pocketPythonw -or $pocketExisting.Actions[0].Arguments -ne $pocketArguments)) {
            throw 'The task name already belongs to another action.'
        }
        $pocketAction = New-ScheduledTaskAction -Execute $pocketPythonw -Argument $pocketArguments -WorkingDirectory $pocketHome
        $pocketTrigger = New-ScheduledTaskTrigger -AtLogOn -User $pocketUser
        $pocketRetryTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
        $pocketPrincipal = New-ScheduledTaskPrincipal -UserId $pocketUser -LogonType Interactive -RunLevel Limited
        $pocketTaskSettings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
        Register-ScheduledTask -TaskName $pocketTaskName -Action $pocketAction -Trigger @($pocketTrigger,$pocketRetryTrigger) -Principal $pocketPrincipal -Settings $pocketTaskSettings -Force -Description 'Reviewed local Nasdaq web runtime; trading requires separate bound user consent.' | Out-Null
        $pocketStartupState = 'scheduled_task_registered'
    } catch {
        # Current-user login fallback does not need administrator rights.
        $pocketStartup = [Environment]::GetFolderPath('Startup')
        $pocketShortcut = Join-Path $pocketStartup 'NasdaqPocket-Production-20261018.lnk'
        $pocketShell = New-Object -ComObject WScript.Shell
        $pocketLink = $pocketShell.CreateShortcut($pocketShortcut)
        $pocketLink.TargetPath = $pocketPythonw
        $pocketLink.Arguments = '-X utf8 "' + $pocketLaunch + '" --watch'
        $pocketLink.WorkingDirectory = $pocketHome
        $pocketLink.WindowStyle = 7
        $pocketLink.Save()
        $pocketStartupState = 'current_user_startup_shortcut_created'
    }
}
if ($pocketStartupState -eq 'scheduled_task_registered') {
    Start-ScheduledTask -TaskName $pocketTaskName
} else {
    Start-Process -FilePath $pocketPythonw -ArgumentList @('-X','utf8',('"'+$pocketLaunch+'"'),'--watch') -WorkingDirectory $pocketHome -WindowStyle Hidden
}
@{at=(Get-Date).ToUniversalTime().ToString('o');startup=$pocketStartupState;build_id=$pocketConfig.build_id} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $pocketHome '.pocket-state\startup-status.json') -Encoding UTF8
$pocketReady = $false
for ($pocketIndex=0; $pocketIndex -lt 30; $pocketIndex++) {
    try {
        $pocketResult = Invoke-RestMethod "$pocketUrl/api/health" -TimeoutSec 2
        if ($pocketResult.build_id -eq $pocketConfig.build_id -and $pocketResult.worker_alive) { $pocketReady=$true; break }
    } catch {}
    Start-Sleep -Seconds 2
}
if (-not $pocketReady) { throw 'The new worker is not healthy yet. Check .pocket-state\web-server-error.log.' }
if (-not $NoBrowser) { Start-Process $pocketUrl }
Write-Host ('Ready: ' + $pocketUrl + ' / ' + $pocketStartupState)
Write-Host 'Review the displayed limits and click the live consent button in the web app.'
