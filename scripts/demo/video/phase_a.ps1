<#
Demo video phase A: runs phase_a.py in .venv-video (see that file's docstring). Exit code = the driver's.
  powershell -ExecutionPolicy Bypass -File scripts\demo\video\phase_a.ps1 [args passed through]
#>
$root = Resolve-Path (Join-Path $PSScriptRoot '..\..\..')
Set-Location -LiteralPath $root
& .venv-video\Scripts\python.exe scripts\demo\video\phase_a.py @args
exit $LASTEXITCODE
