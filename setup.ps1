$ErrorActionPreference = "Stop"

$Root = $PSScriptRoot
$CacheDir = Join-Path $Root ".cache"
$Dirs = @(
    $CacheDir,
    (Join-Path $CacheDir "uv"),
    (Join-Path $CacheDir "python"),
    (Join-Path $CacheDir "pip"),
    (Join-Path $CacheDir "npm"),
    (Join-Path $CacheDir "hf"),
    (Join-Path $CacheDir "tmp"),
    (Join-Path $Root "bin\llama"),
    (Join-Path $Root "models"),
    (Join-Path $Root "data\uploads"),
    (Join-Path $Root "data\tmp"),
    (Join-Path $Root "exports")
)

foreach ($d in $Dirs) {
    if (-not (Test-Path $d)) {
        New-Item -ItemType Directory -Path $d -Force | Out-Null
    }
}

# Enforce 100% D: drive containment for all caches & temp files
$env:UV_CACHE_DIR = Join-Path $CacheDir "uv"
$env:UV_PYTHON_INSTALL_DIR = Join-Path $CacheDir "python"
$env:PIP_CACHE_DIR = Join-Path $CacheDir "pip"
$env:npm_config_cache = Join-Path $CacheDir "npm"
$env:HF_HOME = Join-Path $CacheDir "hf"
$env:TEMP = Join-Path $CacheDir "tmp"
$env:TMP = Join-Path $CacheDir "tmp"

Write-Host "[1/4] Setting up isolated Python 3.12 virtual environment in .venv..." -ForegroundColor Cyan
$VenvPath = Join-Path $Root ".venv"
if (-not (Test-Path (Join-Path $VenvPath "Scripts\python.exe"))) {
    & uv venv $VenvPath --python 3.12
}

Write-Host "[2/4] Installing backend Python dependencies..." -ForegroundColor Cyan
& uv pip install --python (Join-Path $VenvPath "Scripts\python.exe") -e "$Root\backend[dev]"

Write-Host "[3/4] Checking portable llama.cpp CUDA runtime in bin\llama..." -ForegroundColor Cyan
$LlamaDir = Join-Path $Root "bin\llama"
$LlamaExe = Join-Path $LlamaDir "llama-server.exe"
if (-not (Test-Path $LlamaExe)) {
    Write-Host "Fetching latest llama.cpp CUDA 12.4 Windows release metadata..." -ForegroundColor Yellow
    $Rels = Invoke-RestMethod -Uri "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=8" -Headers @{"User-Agent" = "ai-novel-translator"}
    $TargetRel = $null
    $LlamaAsset = $null
    $CudartAsset = $null
    foreach ($r in $Rels) {
        $la = $r.assets | Where-Object { $_.name -match "^llama-.*-bin-win-cuda-12\.4-x64\.zip$" } | Select-Object -First 1
        $ca = $r.assets | Where-Object { $_.name -match "^cudart-llama-bin-win-cuda-12\.4-x64\.zip$" } | Select-Object -First 1
        if ($la -and $ca) {
            $TargetRel = $r
            $LlamaAsset = $la
            $CudartAsset = $ca
            break
        }
    }
    if (-not $LlamaAsset) {
        throw "Could not find Windows CUDA 12.4 assets in recent ggml-org/llama.cpp releases."
    }

    Write-Host "Downloading $($LlamaAsset.name) and $($CudartAsset.name) ($($TargetRel.tag_name))..." -ForegroundColor Cyan
    $LlamaZip = Join-Path $env:TEMP $LlamaAsset.name
    $CudartZip = Join-Path $env:TEMP $CudartAsset.name

    & curl.exe -L --fail --retry 3 -o $LlamaZip $LlamaAsset.browser_download_url
    if ($LASTEXITCODE -ne 0) { throw "Failed downloading $($LlamaAsset.name)" }
    & curl.exe -L --fail --retry 3 -o $CudartZip $CudartAsset.browser_download_url
    if ($LASTEXITCODE -ne 0) { throw "Failed downloading $($CudartAsset.name)" }

    Expand-Archive -Path $LlamaZip -DestinationPath $LlamaDir -Force
    Expand-Archive -Path $CudartZip -DestinationPath $LlamaDir -Force

    Remove-Item $LlamaZip, $CudartZip -Force -ErrorAction SilentlyContinue
}

if (Test-Path $LlamaExe) {
    Write-Host "llama-server.exe ready at $LlamaExe" -ForegroundColor Green
}

Write-Host "[4/4] Building frontend bundle (if frontend\package.json exists)..." -ForegroundColor Cyan
$PkgJson = Join-Path $Root "frontend\package.json"
if (Test-Path $PkgJson) {
    Push-Location (Join-Path $Root "frontend")
    try {
        if (-not (Test-Path "node_modules")) {
            & npm install --no-audit --no-fund
            if ($LASTEXITCODE -ne 0) { throw "npm install failed" }
        }
        & npm run build
        if ($LASTEXITCODE -ne 0) { throw "npm run build failed" }
    }
    finally {
        Pop-Location
    }
}
else {
    Write-Host "frontend\package.json not created yet; skipping frontend build." -ForegroundColor DarkGray
}

Write-Host "Setup complete. All files stored strictly inside $Root" -ForegroundColor Green
