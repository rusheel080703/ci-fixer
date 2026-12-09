# Copy of the launcher used for the M5 run from the executor-v1 clone; kept for reference.
# M5 driver, jobs.v1 blocks 1-4. Started by the author with Start-Process from the author's own PowerShell.
# Relaunches the driver only after a 12 h block timeout (author's ruling 2026-12-06), at most 6 times.
# A timeout is: driver exit code 124 AND this launch's new driver_stdout.log text contains
# "TIMEOUT after 43200 s" (the marker scripts/m5_run.py _openshell_rc writes). Any other exit
# (0 done, 2 model down, 3 infra exhausted, 4 freeze violation/refused, 5 harness error, 1 crash) stops.
Set-Location -LiteralPath 'D:\MSCS\Sem-3\Agentic AI\Capstone Project\ci-fixer-eval'
$env:PYTHONUNBUFFERED = '1'
$Host.UI.RawUI.WindowTitle = 'cifixer M5 driver (jobs.v1 blocks 1-4)'
$MaxRelaunches = 6
$Marker = 'TIMEOUT after 43200 s'
$Out = 'data\m5\driver_stdout.log'
$Relog = 'data\m5\relaunch.log'

function Write-Relaunch([string]$msg) {
    "$(Get-Date -Format o) $msg" | Out-File -Append -Encoding ascii $Relog
}

# Orphan sessions (author's ruling 2026-12-06): the executor keeps open sessions in memory with no TTL
# and refuses a 5th (MAX_SESSIONS = 4). A run killed by the block timeout never deletes its session.
# Before every launch, with the driver stopped, read the host DB read-only for session_created rows with
# no matching session_deleted and delete each through DELETE /sessions/{id}. 200 = deleted; 404 = not
# open in this executor process (e.g. from before its start), logged and skipped; anything else stops.
$OrphanQuery = @'
import json, sqlite3
c = sqlite3.connect("file:data/host.sqlite?mode=ro", uri=True)
open_ = {}
for kind, detail in c.execute("select kind, detail_json from audit_events where kind in "
                              "('session_created', 'session_deleted') order by id"):
    sid = json.loads(detail)["session_id"]
    if kind == "session_created":
        open_[sid] = 1
    else:
        open_.pop(sid, None)
print("\n".join(open_))
'@

function Remove-OrphanSessions {
    $ids = @($OrphanQuery | .venv\Scripts\python.exe - | Where-Object { $_ -match '^[0-9a-f]{32}$' })
    if ($LASTEXITCODE -ne 0) { Write-Relaunch "orphan query failed (exit $LASTEXITCODE); not launching"; return $false }
    foreach ($id in $ids) {
        try {
            Invoke-WebRequest -UseBasicParsing -Method Delete -TimeoutSec 600 "http://127.0.0.1:8700/sessions/$id" | Out-Null
            Write-Relaunch "orphan session $id deleted (200)"
        } catch {
            $code = if ($_.Exception.Response) { [int]$_.Exception.Response.StatusCode } else { 0 }
            if ($code -eq 404) { Write-Relaunch "orphan session $id not open in this executor (404); skipped" }
            else { Write-Relaunch "orphan session $id delete failed ($code $($_.Exception.Message)); not launching"; return $false }
        }
    }
    Write-Relaunch "orphan check: $($ids.Count) unmatched session(s) handled"
    return $true
}

$relaunches = 0
while ($true) {
    if (-not (Remove-OrphanSessions)) { break }
    $before = if (Test-Path $Out) { (Get-Item $Out).Length } else { 0 }
    cmd /c '.venv\Scripts\python.exe -u scripts\m5_run.py --tag executor-v1 --schedule evals/m5/schedule.json --blocks 1-4 --workers 1 --series m5 >> data\m5\driver_stdout.log 2>&1'
    $rc = $LASTEXITCODE
    "driver exit $rc at $(Get-Date -Format o)" | Out-File -Append -Encoding ascii data\m5\driver_exit.txt

    $fs = [System.IO.File]::Open((Resolve-Path $Out), 'Open', 'Read', 'ReadWrite')
    try {
        [void]$fs.Seek($before, 'Begin')
        $new = (New-Object System.IO.StreamReader($fs)).ReadToEnd()
    } finally { $fs.Close() }
    $timedOut = ($rc -eq 124) -and $new.Contains($Marker)

    if (-not $timedOut) {
        Write-Relaunch "driver exit $rc (timeout marker: $($new.Contains($Marker))); not relaunching; relaunches used $relaunches"
        break
    }
    if ($relaunches -ge $MaxRelaunches) {
        Write-Relaunch "driver exit 124 (block timeout); relaunch limit $MaxRelaunches reached; stopping"
        break
    }
    $relaunches++
    Write-Relaunch "driver exit 124 (block timeout); relaunch $relaunches of $MaxRelaunches"
}
