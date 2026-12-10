<#
Runs inside a demo Windows Terminal pane (started by term.py; not meant to be run by hand).
Prints the prompt and the command as the runbook writes it, runs the real command with its output
tee'd to a UTF-8 log, appends "__CMD_DONE__ exit=<n>" to the log only, then stays open (-NoExit).

-Hidden: a .ps1 (Kind ps) run first and not shown (sets $RunId; never reads .env).
-Script: the .ps1 (Kind ps) or .sh (Kind wsl) that holds the real command.
#>
param(
    [Parameter(Mandatory)] [ValidateSet('ps', 'wsl')] [string]$Kind,
    [Parameter(Mandatory)] [string]$Script,
    [Parameter(Mandatory)] [string]$DisplayFile,
    [Parameter(Mandatory)] [string]$Log,
    [string]$Hidden = ''
)
$ErrorActionPreference = 'Continue'
$env:PYTHONUNBUFFERED = '1'
$env:PYTHONIOENCODING = 'utf-8'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Set-Location -LiteralPath 'D:\MSCS\Sem-3\Agentic AI\Capstone Project\ci-fixer'
if ($Hidden) { . $Hidden }
Clear-Host
$prompt = if ($Kind -eq 'wsl') { 'wsl:ci-fixer$ ' } else { 'PS D:\...\ci-fixer> ' }
$first = $true
foreach ($line in Get-Content -LiteralPath $DisplayFile -Encoding UTF8) {
    if ($first) { Write-Host -NoNewline -ForegroundColor Green $prompt; $first = $false }
    else { Write-Host -NoNewline -ForegroundColor DarkGray '>> ' }
    Write-Host $line
}
if ($Kind -eq 'wsl') {
    # The .sh tees its own output to the log and appends the exit marker.
    & wsl.exe -d Ubuntu-24.04 -- bash -l $Script
} else {
    $code = 0
    # Out-String -Stream renders formatted objects (Format-Table, ConvertTo-Json) as the console
    # would, one line at a time, so the screen and the log get the same text.
    & ([scriptblock]::Create((Get-Content -Raw -LiteralPath $Script -Encoding UTF8))) *>&1 |
        ForEach-Object { if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.ToString() } else { $_ } } |
        Out-String -Stream |
        ForEach-Object {
            Add-Content -LiteralPath $Log -Value $_ -Encoding UTF8
            $_
        }
    if ($LASTEXITCODE) { $code = $LASTEXITCODE }
    Add-Content -LiteralPath $Log -Value "__CMD_DONE__ exit=$code" -Encoding UTF8
}
