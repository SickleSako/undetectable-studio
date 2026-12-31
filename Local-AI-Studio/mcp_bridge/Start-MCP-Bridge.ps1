param([switch]$Background,[switch]$Stop,[switch]$Restart,[string]$BindHost="",[int]$Port=0)
$ErrorActionPreference="Stop"
$Root=Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$PythonExe=Join-Path $Root "Local-AI-Detector\.venv\Scripts\python.exe"
$ServerPy=Join-Path $PSScriptRoot "bridge_server.py"
$PidFile=Join-Path $PSScriptRoot "bridge.pid"
function Stop-OwnedBridgeTree([System.Diagnostics.Process]$Bridge) {
    # Keep process handles open so PID reuse cannot redirect a stop to a different process.
    $owned = [System.Collections.Generic.List[System.Diagnostics.Process]]::new()
    $owned.Add($Bridge)
    for ($i = 0; $i -lt $owned.Count; $i++) {
        $parent = $owned[$i]
        if ($parent.HasExited) { continue }
        foreach ($info in (Get-CimInstance Win32_Process -Filter "ParentProcessId=$($parent.Id)")) {
            $child = Get-Process -Id $info.ProcessId -ErrorAction SilentlyContinue
            if (-not $child) { continue }
            try {
                $null = $child.Handle
                $created = $child.StartTime.ToUniversalTime()
            } catch {
                if ($child.HasExited) { continue }
                throw
            }
            # CIM timestamps have microsecond precision, Process.StartTime has 100 ns ticks.
            if ($created -lt $parent.StartTime.ToUniversalTime() -or
                [Math]::Abs($created.Ticks - $info.CreationDate.ToUniversalTime().Ticks) -ge 10) { continue }
            $owned.Add($child)
        }
    }
    $owned.Reverse()
    foreach ($process in $owned) {
        if (-not $process.HasExited) {
            try { $process.Kill() } catch { if (-not $process.HasExited) { throw } }
        }
        if (-not $process.WaitForExit(8000)) { throw "Bridge process $($process.Id) did not stop" }
    }
}

$Task=Get-ScheduledTask -TaskName "LocalAIStudio-MCP-Bridge" -ErrorAction SilentlyContinue
if ($Task) {
    $expected = [regex]::Escape($ServerPy)
    $valid = @($Task.Actions | Where-Object { $_.Arguments -match $expected -and $_.Execute -match 'pythonw?\.exe$' })
    if ($valid.Count -ne 1 -or $Task.Actions.Count -ne 1) { throw "Unrecognized scheduled task identity" }
    if ($Task.State -eq "Running") {
        if (-not ($Stop -or $Restart)) { return }
        Stop-ScheduledTask -InputObject $Task
        $deadline=(Get-Date).AddSeconds(10)
        while ((Get-ScheduledTask -TaskName $Task.TaskName).State -eq "Running") {
            if ((Get-Date) -gt $deadline) { throw "Previous scheduled instance is still running" }
            Start-Sleep -Milliseconds 250
        }
    }
    if ($Stop) { return }
    if ($Restart -or $Background) { Start-ScheduledTask -InputObject $Task; return }
}
if (Test-Path -LiteralPath $PidFile) {
    $record=Get-Content -Raw -LiteralPath $PidFile | ConvertFrom-Json
    if (-not $record.pid -or -not $record.created) { throw "Unverified legacy PID record. Refusing to stop a process." }
    $p=Get-Process -Id $record.pid -ErrorAction SilentlyContinue
    if ($p) {
        $null=$p.Handle
        $info=Get-CimInstance Win32_Process -Filter "ProcessId=$($p.Id)"
        if ($p.StartTime.ToUniversalTime().Ticks.ToString() -ne $record.created -or $info.CommandLine -notmatch [regex]::Escape($ServerPy) -or $p.Path -ne $PythonExe) { throw "PID ownership mismatch" }
        if (-not ($Stop -or $Restart)) { return }
        Stop-OwnedBridgeTree $p
    }
    Remove-Item -LiteralPath $PidFile
}
if ($Stop) { return }
$arguments=@("-u",$ServerPy)
if ($BindHost) { $arguments+=@("--host",$BindHost) }
if ($Port -gt 0) { $arguments+=@("--port","$Port") }
if ($Background -or $Restart) {
    $arguments[1]='"'+$ServerPy+'"'
    $proc=Start-Process -FilePath $PythonExe -ArgumentList $arguments -WindowStyle Hidden -WorkingDirectory $PSScriptRoot -PassThru -RedirectStandardOutput (Join-Path $PSScriptRoot "bridge.stdout.log") -RedirectStandardError (Join-Path $PSScriptRoot "bridge.stderr.log")
    @{pid=$proc.Id;created=$proc.StartTime.ToUniversalTime().Ticks.ToString()} | ConvertTo-Json | Set-Content -LiteralPath $PidFile
} else {
    & $PythonExe @arguments
}
