# Copy of the launcher used for the M5 run from the executor-v1 clone; kept for reference.
# M5 eval executor (frozen at executor-v1). Started by the author with Start-Process from the author's own PowerShell.
Set-Location -LiteralPath 'D:\MSCS\Sem-3\Agentic AI\Capstone Project\ci-fixer-eval'
$env:CIFIXER_EVAL_TAG = 'executor-v1'
$env:PYTHONUNBUFFERED = '1'
$Host.UI.RawUI.WindowTitle = 'cifixer M5 executor (executor-v1)'
cmd /c '.venv\Scripts\python.exe -m cifixer.executor.app >> data\m5\executor.log 2>&1'
"executor exit $LASTEXITCODE at $(Get-Date -Format o)" | Out-File -Append -Encoding ascii data\m5\executor_exit.txt
