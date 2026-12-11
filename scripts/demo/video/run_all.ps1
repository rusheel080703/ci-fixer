<#
Demo video, one entry point. Rusheel starts it once in his own PowerShell window (NOT from a
Claude Code tool call: phase B calls the model and runs for tens of minutes).

  powershell -ExecutionPolicy Bypass -File scripts\demo\video\run_all.ps1

Order: preflight (read-only) -> phase A -> phase B -> phase C -> tts.py -> assemble.py -> summary.
Stops at the first failing step. Two steps need Rusheel at the run page (the script beeps and
prints "Rusheel: click Reject now" / "Rusheel: click Approve now"); nothing else is manual and the
script never clicks a decision. Log: data\demo\video\run_all.log (plus the transcript beside it).

Before starting: Windows display 1920x1080 at 100%, Do Not Disturb on, leave the PC alone except
for the two clicks.

  -SkipPhaseA   reuse phase A's clips (only if `phase_a.py --check-done` finds all of them and
                facts.phase_a is "done"); phase B still starts a NEW run id.
#>
param([switch]$SkipPhaseA)
$ErrorActionPreference = 'Stop'
$root = Resolve-Path (Join-Path $PSScriptRoot '..\..\..')
Set-Location -LiteralPath $root
$out = Join-Path $root 'data\demo\video'
New-Item -ItemType Directory -Force $out | Out-Null
Start-Transcript -Path (Join-Path $out 'run_all.transcript.txt') -Append | Out-Null
$script:transcribing = $true
# Stopped once, from the finally block below (a failing step exits through it).
function Stop-RunTranscript { if ($script:transcribing) { $script:transcribing = $false; Stop-Transcript | Out-Null } }
$py = Join-Path $root '.venv-video\Scripts\python.exe'
$env:PYTHONUNBUFFERED = '1'

function Invoke-Step([string]$Name, [scriptblock]$Body) {
    Write-Host "`n=== $Name ===" -ForegroundColor Cyan
    & $Body
    if ($LASTEXITCODE -ne 0) {
        Write-Host "STOPPED at $Name (exit $LASTEXITCODE). See data\demo\video\run_all.log" -ForegroundColor Red
        exit $LASTEXITCODE
    }
}

try {
    Invoke-Step 'preflight' { & $py scripts\demo\video\preflight.py }
    if ($SkipPhaseA) {
        Invoke-Step 'phase A skipped: checking its clips' { & $py scripts\demo\video\phase_a.py --check-done }
    } else {
        Invoke-Step 'phase A (no model calls)' { & powershell -ExecutionPolicy Bypass -File scripts\demo\video\phase_a.ps1 }
    }
    Write-Host "`nPhase B starts the live run. Stay near the PC: you will be asked to click Reject (note is on the clipboard) and later Approve on the run page." -ForegroundColor Yellow
    Invoke-Step 'phase B (live black-17)' { & powershell -ExecutionPolicy Bypass -File scripts\demo\video\phase_b.ps1 }
    Invoke-Step 'phase C (sandbox policy)' { & powershell -ExecutionPolicy Bypass -File scripts\demo\video\phase_c.ps1 }
    Invoke-Step 'tts' { & $py scripts\demo\video\tts.py }
    & $py scripts\demo\video\assemble.py
    $assembleExit = $LASTEXITCODE
} finally {
    $final = Join-Path $out 'final.mp4'
    $factsPath = Join-Path $out 'facts.json'
    Write-Host "`n=== summary ===" -ForegroundColor Cyan
    if (Test-Path $final) {
        $ffprobe = (Get-Command ffprobe -ErrorAction SilentlyContinue).Source
        if (-not $ffprobe) { $ffprobe = (Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages\Gyan.FFmpeg*\*\bin\ffprobe.exe" | Select-Object -Last 1).FullName }
        $sec = [double](& $ffprobe -v error -show_entries format=duration -of default=nw=1:nk=1 $final)
        Write-Host ("final.mp4: {0}" -f $final)
        Write-Host ("length:    {0:mm\:ss} ({1:N1} s)" -f [TimeSpan]::FromSeconds($sec), $sec)
    } else { Write-Host "final.mp4: not produced" }
    if (Test-Path $factsPath) {
        Write-Host "facts.json: $factsPath"
        $f = Get-Content -Raw $factsPath | ConvertFrom-Json
        Get-Content -Raw $factsPath | Write-Host
        Write-Host ("S2 before: {0}   S2 after: {1}" -f ($f.s2_before -join ', '), ($f.s2_after -join ', '))
        if ($f.aborted) { Write-Host ("ABORTED: {0}" -f $f.aborted) -ForegroundColor Red }
    }
    Stop-RunTranscript
}
exit $assembleExit
