param(
    [int]$Port = 8000,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$Root = $PSScriptRoot
$CacheDir = Join-Path $Root ".cache"

# Enforce 100% D: drive containment at runtime
$env:UV_CACHE_DIR = Join-Path $CacheDir "uv"
$env:UV_PYTHON_INSTALL_DIR = Join-Path $CacheDir "python"
$env:PIP_CACHE_DIR = Join-Path $CacheDir "pip"
$env:npm_config_cache = Join-Path $CacheDir "npm"
$env:HF_HOME = Join-Path $CacheDir "hf"
$env:TEMP = Join-Path $CacheDir "tmp"
$env:TMP = Join-Path $CacheDir "tmp"
$env:AI_TRANSLATOR_ROOT = $Root

$PythonExe = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    throw "Virtual environment not found. Run .\setup.ps1 first."
}

if (-not $NoBrowser) {
    Start-Job -ScriptBlock {
        param($Url)
        Start-Sleep -Seconds 2
        Start-Process $Url
    } -ArgumentList "http://127.0.0.1:$Port" | Out-Null
}

Write-Host "Starting Local AI Novel Translator at http://127.0.0.1:$Port" -ForegroundColor Cyan
Set-Location (Join-Path $Root "backend")
& $PythonExe -m uvicorn app.main:app --host 127.0.0.1 --port $Port
