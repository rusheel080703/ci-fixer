<#
Demo video phase B: runs phase_b.py in .venv-video (see that file's docstring). Exit code = the driver's.
  powershell -ExecutionPolicy Bypass -File scripts\demo\video\phase_b.ps1 [args passed through]
#>
$root = Resolve-Path (Join-Path $PSScriptRoot '..\..\..')
Set-Location -LiteralPath $root
& .venv-video\Scripts\python.exe scripts\demo\video\phase_b.py @args
exit $LASTEXITCODE
