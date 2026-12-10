<#
Creates .venv-video (demo video tools only; the project's .venv and pyproject.toml are not touched)
and installs ffmpeg through winget if it is missing.

  powershell -ExecutionPolicy Bypass -File scripts\demo\video\setup_video_env.ps1
#>
$ErrorActionPreference = 'Stop'
$root = Resolve-Path (Join-Path $PSScriptRoot '..\..\..')
Set-Location -LiteralPath $root
if (-not (Test-Path '.venv-video\Scripts\python.exe')) { py -3.12 -m venv .venv-video }
& .venv-video\Scripts\python.exe -m pip install --quiet --upgrade pip
& .venv-video\Scripts\python.exe -m pip install --quiet -r scripts\demo\video\requirements-video.txt
if ($LASTEXITCODE -ne 0) { throw "pip install failed ($LASTEXITCODE)" }
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    winget install --id Gyan.FFmpeg -e --accept-source-agreements --accept-package-agreements
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')
}
(& ffmpeg -hide_banner -version | Select-Object -First 1)
& .venv-video\Scripts\python.exe -c "import playwright, edge_tts, fitz, pygments, rapidfuzz; from winrt.windows.media.ocr import OcrEngine; print('video venv ok')"
