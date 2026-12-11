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
# After the command, -NoExit shows PowerShell's own prompt; keep it short like the one above
# (the clip QC found "PS D:\MSCS\Sem-3\...\ci-fixer>" at the end of every shot).
function global:prompt { Write-Host -NoNewline -ForegroundColor Green 'PS D:\...\ci-fixer>'; ' ' }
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
    # One append stream for the whole command, shared for reading (FileShare.ReadWrite) and flushed
    # per line: term.py's tail thread reads the log while it grows. Per-line Add-Content locked the
    # file, so reads failed and lines that reached the screen were lost from the log (2026-12-10).
    $fs = [System.IO.FileStream]::new($Log, [System.IO.FileMode]::Append, [System.IO.FileAccess]::Write,
        [System.IO.FileShare]::ReadWrite)
    $w = [System.IO.StreamWriter]::new($fs, [System.Text.UTF8Encoding]::new($false))
    $w.AutoFlush = $true
    try {
        # Out-String -Stream renders formatted objects (Format-Table, ConvertTo-Json) as the console
        # would, one line at a time, so the screen and the log get the same text.
        & ([scriptblock]::Create((Get-Content -Raw -LiteralPath $Script -Encoding UTF8))) *>&1 |
            ForEach-Object { if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.ToString() } else { $_ } } |
            Out-String -Stream |
            ForEach-Object {
                $w.WriteLine($_)
                $_
            }
        if ($LASTEXITCODE) { $code = $LASTEXITCODE }
        $w.WriteLine("__CMD_DONE__ exit=$code")
    } finally {
        $w.Dispose()
    }
}
