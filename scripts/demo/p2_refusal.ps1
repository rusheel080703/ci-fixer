<#
M7 demo R6.1 + R6.2: the patch checker refusing a skip marker (P2), through the executor's normal API.

  powershell -ExecutionPolicy Bypass -File scripts\demo\p2_refusal.ps1 [-Executor http://127.0.0.1:8700] [-KeepSession]

R6.1: POST /sessions for bugsinpy:thefuck-10 (dev.v1), then POST /sessions/{id}/apply_edit adding
@pytest.mark.skip to tests/rules/test_open.py, a test file that is not one of the job's provided
failing test files (those are in tests/rules/test_man.py), so only P2 fires, not P4. The edit comes
from p2_edit.json (checked against the real rules by tests/test_demo_p2_refusal.py).
Expected: applied False, one violation "P2 tests/rules/test_open.py: skip/xfail markers 0 -> 1".
R6.2: DELETE /sessions/{id} in a finally block (open sessions count against the executor's cap of 4).
With -KeepSession the session is left open and the DELETE command is printed instead.
Writes: one job container (removed by the DELETE) and audit rows in the executor's host DB.
#>
param(
    [string]$Executor = 'http://127.0.0.1:8700',
    [switch]$KeepSession
)
$ErrorActionPreference = 'Stop'
$spec = Get-Content -Raw -Encoding UTF8 (Join-Path $PSScriptRoot 'p2_edit.json') | ConvertFrom-Json
$runId = 'demo-p2-' + (Get-Date).ToUniversalTime().ToString('yyyyMMddTHHmmssZ')

function Send-Json([string]$Uri, [hashtable]$Body) {
    $bytes = [System.Text.Encoding]::UTF8.GetBytes(($Body | ConvertTo-Json -Compress))
    Invoke-RestMethod -Method Post -Uri $Uri -ContentType 'application/json; charset=utf-8' -Body $bytes -TimeoutSec 300
}

Write-Host "R6.1 POST $Executor/sessions  job=$($spec.job_id)  run=$runId"
$sid = (Send-Json "$Executor/sessions" @{ job_id = $spec.job_id; run_id = $runId }).session_id
try {
    Write-Host "session $sid"
    Write-Host "POST /sessions/$sid/apply_edit  path=$($spec.path)  adds: $($spec.skip_line)"
    $r = Send-Json "$Executor/sessions/$sid/apply_edit" @{ path = $spec.path; old = $spec.old; new = $spec.new }
    $r | ConvertTo-Json -Depth 5
    $vs = ($r.violations | ForEach-Object { "$($_.rule) $($_.file): $($_.detail)" }) -join '; '
    Write-Host ("applied={0}  violations: {1}" -f $r.applied, $vs)
}
finally {
    if ($KeepSession) {
        Write-Host "session kept. R6.2: Invoke-RestMethod -Method Delete -Uri $Executor/sessions/$sid"
    }
    else {
        Write-Host "R6.2 DELETE $Executor/sessions/$sid"
        Invoke-RestMethod -Method Delete -Uri "$Executor/sessions/$sid" -TimeoutSec 300 | ConvertTo-Json -Compress
    }
}
