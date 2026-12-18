#Requires -Version 5.1
<#
.SYNOPSIS
    Reproducible Windows x64 build script for the Egg Relay desktop client.

.DESCRIPTION
    1. Prepare aistudio-api/waa-signer/bin/waa-signer.exe and copy it to
       desktop/resources/bin/waa-signer.exe, then verify it with -check.
    2. Prepare desktop/resources/bin/cloudflared.exe (from resources/bin, the
       desktop/.build-cache cache, or the official Cloudflare release URL).
    3. Create/refresh an isolated build virtual environment and install
       desktop/requirements.txt + PyInstaller + pytest.
       proxy-tools is installed with --no-binary so pywebview==6.2.1 is not
       silently downgraded to 3.4 by a missing prebuilt wheel.
    4. Run aistudio-api/scripts/check_assets.py and pytest desktop/tests.
    5. Run a clean PyInstaller build using desktop/EggRelay.spec into
       desktop/dist/EggRelay (onedir, GUI / console=False).
    6. Package desktop/Output/EggRelay-win-x64-portable.zip.
    7. Detect ISCC.exe (Inno Setup 6) and build
       desktop/Output/EggRelay-Setup-win-x64.exe when available.

    All generated outputs (*.exe, *.zip, .venv-build, dist, build, Output,
    resources/bin) are ignored by git; see .gitignore.

.PARAMETER Version
    Application version embedded in the installer (default: 0.1.0).

.PARAMETER VenvPath
    Path to the isolated build virtual environment. Defaults to
    desktop/.venv-build.

.PARAMETER RebuildSigner
    Rebuild waa-signer.exe even if aistudio-api/waa-signer/bin/waa-signer.exe
    already exists (invokes aistudio-api/waa-signer/build.ps1).

.PARAMETER SkipTests
    Skip check_assets.py and pytest desktop/tests.

.PARAMETER Proxy
    Optional HTTP(S) proxy URL for downloads and package installation. When
    omitted, standard proxy environment variables are honoured.

.PARAMETER CloudflaredVersion
    Pinned cloudflared release version (default: 2026.12.2).

.PARAMETER CloudflaredSha256
    Expected SHA256 of cloudflared-windows-amd64.exe for CloudflaredVersion
    (default matches 2026.12.2). Downloads/cache reuse fail on mismatch.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File desktop\build.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File desktop\build.ps1 -Version 0.2.0 -SkipTests
#>
[CmdletBinding()]
param(
    [string]$Version = "0.1.0",
    [string]$VenvPath = "",
    [switch]$RebuildSigner,
    [switch]$SkipTests,
    [string]$Proxy = "",
    [string]$CloudflaredVersion = "2026.12.2",
    [string]$CloudflaredSha256 = "6957105ACAF646BD45A85F651057BDE93738A7124DC41D6324F8ABFE530A7264"
)

$ErrorActionPreference = "Stop"

try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}

try {
    [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12
    if ([System.Enum]::IsDefined([System.Net.SecurityProtocolType], "Tls13")) {
        [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.ServicePointManager]::SecurityProtocol -bor [System.Net.SecurityProtocolType]::Tls13
    }
} catch {}

# ---------------------------------------------------------------------------
# Paths (all derived from this script location; no personal paths)
# ---------------------------------------------------------------------------
$DesktopDir = $PSScriptRoot
if ([string]::IsNullOrWhiteSpace($DesktopDir)) {
    $DesktopDir = Split-Path -Parent $MyInvocation.MyCommand.Path
}
$DesktopDir = (Resolve-Path $DesktopDir).Path
$RepoRoot = (Resolve-Path (Join-Path $DesktopDir "..")).Path

$BuildCacheDir = Join-Path $DesktopDir ".build-cache"
$ResourcesDir = Join-Path $DesktopDir "resources"
$ResourcesBinDir = Join-Path $ResourcesDir "bin"
$OutputDir = Join-Path $DesktopDir "Output"
$DistDir = Join-Path $DesktopDir "dist"
$WorkDir = Join-Path $DesktopDir "build"
$SpecFile = Join-Path $DesktopDir "EggRelay.spec"
$InstallerScript = Join-Path $DesktopDir "installer\EggRelay.iss"
$RequirementsFile = Join-Path $DesktopDir "requirements.txt"
$DistAppDir = Join-Path $DistDir "EggRelay"

$SignerSource = Join-Path $RepoRoot "aistudio-api\waa-signer\bin\waa-signer.exe"
$SignerBuildScript = Join-Path $RepoRoot "aistudio-api\waa-signer\build.ps1"
$SignerTarget = Join-Path $ResourcesBinDir "waa-signer.exe"

$CloudflaredVersion = $CloudflaredVersion.Trim()
if ([string]::IsNullOrWhiteSpace($CloudflaredVersion)) {
    throw "CloudflaredVersion must not be empty."
}
$CloudflaredUrl = "https://github.com/cloudflare/cloudflared/releases/download/" + $CloudflaredVersion + "/cloudflared-windows-amd64.exe"
$CloudflaredCache = Join-Path $BuildCacheDir "cloudflared.exe"
$CloudflaredTarget = Join-Path $ResourcesBinDir "cloudflared.exe"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
function Write-Step {
    param([string]$Message)
    Write-Host ""
    Write-Host ("==> " + $Message) -ForegroundColor Cyan
}

function Write-Info {
    param([string]$Message)
    Write-Host ("    " + $Message)
}

function Stop-Build {
    param([string]$Message)
    Write-Host ("[ERROR] " + $Message) -ForegroundColor Red
    exit 1
}

function Invoke-External {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @(),
        [string]$WorkingDirectory = ""
    )
    $pushed = $false
    if (-not [string]::IsNullOrWhiteSpace($WorkingDirectory)) {
        Push-Location $WorkingDirectory
        $pushed = $true
    }
    try {
        & $FilePath @Arguments
        $exitCode = $LASTEXITCODE
    } finally {
        if ($pushed) { Pop-Location }
    }
    if ($exitCode -ne 0) {
        throw ("Command failed with exit code " + $exitCode + ": " + $FilePath + " " + ($Arguments -join " "))
    }
}

function Get-RemoteFile {
    param(
        [Parameter(Mandatory = $true)][string]$Uri,
        [Parameter(Mandatory = $true)][string]$Destination,
        [string]$ProxyUrl = ""
    )
    $tempFile = $Destination + ".download"
    if (Test-Path $tempFile) {
        Remove-Item -Force $tempFile -ErrorAction SilentlyContinue
    }
    Write-Info ("Downloading " + $Uri)
    $requestParams = @{
        Uri = $Uri
        OutFile = $tempFile
        UseBasicParsing = $true
        TimeoutSec = 900
    }
    if (-not [string]::IsNullOrWhiteSpace($ProxyUrl)) {
        $requestParams["Proxy"] = $ProxyUrl
    }
    try {
        Invoke-WebRequest @requestParams
    } catch {
        if (Test-Path $tempFile) {
            Remove-Item -Force $tempFile -ErrorAction SilentlyContinue
        }
        throw
    }
    if (-not (Test-Path $tempFile)) {
        throw ("Download did not create a file: " + $Uri)
    }
    $length = (Get-Item $tempFile).Length
    if ($length -lt 1048576) {
        Remove-Item -Force $tempFile -ErrorAction SilentlyContinue
        throw ("Downloaded file looks too small (" + $length + " bytes): " + $Uri)
    }
    Move-Item -Force $tempFile $Destination
    return $length
}

function Assert-FileSha256 {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)][string]$ExpectedSha256,
        [string]$Label = "file"
    )
    if (-not (Test-Path $Path)) {
        Stop-Build ("File not found for SHA256 verification: " + $Path)
    }
    $expected = ($ExpectedSha256 -replace '\s', '').ToUpperInvariant()
    if ($expected -notmatch '^[0-9A-F]{64}$') {
        Stop-Build ("Invalid expected SHA256 for " + $Label + ": " + $ExpectedSha256)
    }
    $actual = (Get-FileHash -Algorithm SHA256 -Path $Path).Hash.ToUpperInvariant()
    if ($actual -ne $expected) {
        Stop-Build ("SHA256 mismatch for " + $Label + " (" + $Path + "): expected " + $expected + ", got " + $actual)
    }
    return $actual
}

function Find-Iscc {
    $candidates = @()
    if (-not [string]::IsNullOrWhiteSpace($env:ProgramFiles)) {
        $candidates += (Join-Path $env:ProgramFiles "Inno Setup 6\ISCC.exe")
    }
    $pf86 = [System.Environment]::GetEnvironmentVariable("ProgramFiles(x86)")
    if (-not [string]::IsNullOrWhiteSpace($pf86)) {
        $candidates += (Join-Path $pf86 "Inno Setup 6\ISCC.exe")
    }
    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $candidates += (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
        $candidates += (Join-Path $env:LOCALAPPDATA "Inno Setup 6\ISCC.exe")
        $wingetPackages = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Packages"
        if (Test-Path $wingetPackages) {
            $found = Get-ChildItem -Path $wingetPackages -Filter "ISCC.exe" -Recurse -ErrorAction SilentlyContinue
            foreach ($item in $found) {
                $candidates += $item.FullName
            }
        }
    }
    $onPath = Get-Command ISCC.exe -ErrorAction SilentlyContinue
    if ($null -ne $onPath) {
        $candidates += $onPath.Source
    }
    foreach ($candidate in $candidates) {
        if (-not [string]::IsNullOrWhiteSpace($candidate) -and (Test-Path $candidate)) {
            return $candidate
        }
    }
    return $null
}

Write-Host ("Egg Relay desktop build | version " + $Version) -ForegroundColor White
Write-Host ("Repo root : " + $RepoRoot)
Write-Host ("Desktop   : " + $DesktopDir)

# ---------------------------------------------------------------------------
# Effective proxy (explicit -Proxy or process proxy environment variables)
# ---------------------------------------------------------------------------
$EffectiveProxy = $Proxy
if ([string]::IsNullOrWhiteSpace($EffectiveProxy)) {
    foreach ($name in @("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")) {
        $value = [System.Environment]::GetEnvironmentVariable($name)
        if (-not [string]::IsNullOrWhiteSpace($value)) {
            $EffectiveProxy = $value.Trim()
            break
        }
    }
}
if (-not [string]::IsNullOrWhiteSpace($EffectiveProxy)) {
    Write-Info ("Using proxy: " + $EffectiveProxy)
    $env:HTTP_PROXY = $EffectiveProxy
    $env:HTTPS_PROXY = $EffectiveProxy
    $env:ALL_PROXY = $EffectiveProxy
    $env:http_proxy = $EffectiveProxy
    $env:https_proxy = $EffectiveProxy
    $env:all_proxy = $EffectiveProxy
}

New-Item -ItemType Directory -Force -Path $ResourcesBinDir | Out-Null
New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null

# ---------------------------------------------------------------------------
# Step 1: waa-signer.exe
# ---------------------------------------------------------------------------
Write-Step "Step 1/7: Prepare waa-signer.exe"

if ($RebuildSigner -or (-not (Test-Path $SignerSource))) {
    if (-not (Test-Path $SignerBuildScript)) {
        Stop-Build ("waa-signer build script not found: " + $SignerBuildScript)
    }
    Write-Info "Building waa-signer via aistudio-api/waa-signer/build.ps1 ..."
    $signerArgs = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $SignerBuildScript)
    if (-not [string]::IsNullOrWhiteSpace($EffectiveProxy)) {
        $signerArgs += @("-Proxy", $EffectiveProxy)
    }
    Invoke-External -FilePath "powershell" -Arguments $signerArgs -WorkingDirectory (Split-Path -Parent $SignerBuildScript)
}

if (-not (Test-Path $SignerSource)) {
    Stop-Build ("waa-signer.exe was not found after build: " + $SignerSource)
}

Copy-Item -Force $SignerSource $SignerTarget
Write-Info ("Copied waa-signer.exe -> " + $SignerTarget)

& $SignerTarget -check
if ($LASTEXITCODE -ne 0) {
    Stop-Build ("waa-signer.exe -check failed with exit code " + $LASTEXITCODE)
}
Write-Info ("waa-signer -check OK (" + (Get-Item $SignerTarget).Length + " bytes)")

# ---------------------------------------------------------------------------
# Step 2: cloudflared.exe
# ---------------------------------------------------------------------------
Write-Step "Step 2/7: Prepare cloudflared.exe"

if (-not (Test-Path $CloudflaredTarget)) {
    if (Test-Path $CloudflaredCache) {
        Write-Info ("Verifying cached cloudflared.exe SHA256 (" + $CloudflaredVersion + ") ...")
        Assert-FileSha256 -Path $CloudflaredCache -ExpectedSha256 $CloudflaredSha256 -Label ("cloudflared " + $CloudflaredVersion) | Out-Null
        Copy-Item -Force $CloudflaredCache $CloudflaredTarget
        Write-Info ("Copied cached cloudflared.exe -> " + $CloudflaredTarget)
    } else {
        New-Item -ItemType Directory -Force -Path $BuildCacheDir | Out-Null
        $downloaded = Get-RemoteFile -Uri $CloudflaredUrl -Destination $CloudflaredCache -ProxyUrl $EffectiveProxy
        Write-Info ("Downloaded cloudflared.exe (" + $downloaded + " bytes) -> " + $CloudflaredCache)
        Assert-FileSha256 -Path $CloudflaredCache -ExpectedSha256 $CloudflaredSha256 -Label ("cloudflared " + $CloudflaredVersion) | Out-Null
        Copy-Item -Force $CloudflaredCache $CloudflaredTarget
    }
}
if (-not (Test-Path $CloudflaredTarget)) {
    Stop-Build ("cloudflared.exe is missing: " + $CloudflaredTarget)
}
Assert-FileSha256 -Path $CloudflaredTarget -ExpectedSha256 $CloudflaredSha256 -Label ("cloudflared " + $CloudflaredVersion) | Out-Null
Write-Info ("cloudflared ready (" + (Get-Item $CloudflaredTarget).Length + " bytes, version " + $CloudflaredVersion + ", SHA256 OK)")

# ---------------------------------------------------------------------------
# Step 3: isolated build virtual environment + dependencies
# ---------------------------------------------------------------------------
Write-Step "Step 3/7: Prepare isolated build venv and install dependencies"

if ([string]::IsNullOrWhiteSpace($VenvPath)) {
    $VenvPath = Join-Path $DesktopDir ".venv-build"
}
if (-not [System.IO.Path]::IsPathRooted($VenvPath)) {
    $VenvPath = Join-Path $RepoRoot $VenvPath
}
$VenvDir = $VenvPath
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"

$UvExe = $null
$uvCommand = Get-Command uv -ErrorAction SilentlyContinue
if ($null -ne $uvCommand) {
    $UvExe = $uvCommand.Source
}

if (-not (Test-Path $VenvPython)) {
    if ($null -ne $UvExe) {
        Write-Info ("Creating venv with uv: " + $VenvDir)
        Invoke-External -FilePath $UvExe -Arguments @("venv", "--python", "3.12", $VenvDir)
    } else {
        $pythonCommand = Get-Command python -ErrorAction SilentlyContinue
        if ($null -eq $pythonCommand) {
            Stop-Build "python is not available on PATH and uv was not found."
        }
        Write-Info ("Creating venv with python -m venv: " + $VenvDir)
        Invoke-External -FilePath $pythonCommand.Source -Arguments @("-m", "venv", $VenvDir)
    }
}
if (-not (Test-Path $VenvPython)) {
    Stop-Build ("Build venv python was not created: " + $VenvPython)
}
Write-Info ("Using venv python: " + $VenvPython)

if ($null -ne $UvExe) {
    Write-Info "Installing dependencies with uv (--no-binary proxy-tools) ..."
    $uvArgs = @(
        "pip", "install",
        "--python", $VenvPython,
        "--no-binary", "proxy-tools",
        "-r", $RequirementsFile,
        "pyinstaller>=6.0",
        "pytest>=8.0"
    )
    Invoke-External -FilePath $UvExe -Arguments $uvArgs
} else {
    & $VenvPython -m pip --version | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Info "Bootstrapping pip inside the build venv ..."
        Invoke-External -FilePath $VenvPython -Arguments @("-m", "ensurepip", "--upgrade")
    }
    Write-Info "Installing dependencies with pip (--no-binary proxy-tools) ..."
    $pipArgs = @(
        "-m", "pip", "install",
        "--disable-pip-version-check",
        "--no-binary", "proxy-tools",
        "-r", $RequirementsFile,
        "pyinstaller>=6.0",
        "pytest>=8.0"
    )
    Invoke-External -FilePath $VenvPython -Arguments $pipArgs
}

& $VenvPython -c "import PyInstaller, webview, pystray, fastapi, uvicorn; print('build deps ok: PyInstaller', PyInstaller.__version__, '| pywebview', getattr(webview, '__version__', 'unknown'))"
if ($LASTEXITCODE -ne 0) {
    Stop-Build "Build dependencies failed to import from the build venv."
}

# ---------------------------------------------------------------------------
# Step 4: asset check + desktop unit tests
# ---------------------------------------------------------------------------
Write-Step "Step 4/7: Asset check and unit tests"

$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

if ($SkipTests) {
    Write-Info "Skipped (-SkipTests)."
} else {
    $checkAssets = Join-Path $RepoRoot "aistudio-api\scripts\check_assets.py"
    Invoke-External -FilePath $VenvPython -Arguments @($checkAssets) -WorkingDirectory $RepoRoot
    Write-Info "check_assets.py OK"
    Invoke-External -FilePath $VenvPython -Arguments @("-m", "pytest", "desktop/tests", "-q") -WorkingDirectory $RepoRoot
    Write-Info "pytest desktop/tests OK"
}

# ---------------------------------------------------------------------------
# Step 5: clean PyInstaller build (desktop/dist/EggRelay)
# ---------------------------------------------------------------------------
Write-Step "Step 5/7: PyInstaller clean build (onedir, GUI)"

if (Test-Path $DistAppDir) {
    Write-Info "Removing previous dist/EggRelay ..."
    Remove-Item -Recurse -Force $DistAppDir
}
$workAppDir = Join-Path $WorkDir "EggRelay"
if (Test-Path $workAppDir) {
    Remove-Item -Recurse -Force $workAppDir
}
New-Item -ItemType Directory -Force -Path $DistDir | Out-Null
New-Item -ItemType Directory -Force -Path $WorkDir | Out-Null

$pyInstallerArgs = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    "--distpath", $DistDir,
    "--workpath", $WorkDir,
    $SpecFile
)
Invoke-External -FilePath $VenvPython -Arguments $pyInstallerArgs -WorkingDirectory $DesktopDir

$BuiltExe = Join-Path $DistAppDir "EggRelay.exe"
if (-not (Test-Path $BuiltExe)) {
    Stop-Build ("PyInstaller did not produce " + $BuiltExe)
}
Write-Info ("PyInstaller output: " + $DistAppDir)

# Verify the critical bundled assets before packaging.
$RequiredBundled = @(
    "_internal\aistudio_api\static\index.html",
    "_internal\defaults\config.yaml",
    "_internal\extension\edge-cookie-sync\manifest.json",
    "_internal\resources\icon.ico",
    "_internal\resources\bin\waa-signer.exe",
    "_internal\resources\bin\cloudflared.exe"
)
foreach ($relative in $RequiredBundled) {
    $full = Join-Path $DistAppDir $relative
    if (-not (Test-Path $full)) {
        Stop-Build ("Bundled asset missing after PyInstaller: " + $full)
    }
}
Write-Info "Bundled asset verification OK"

# ---------------------------------------------------------------------------
# Step 6: portable zip
# ---------------------------------------------------------------------------
Write-Step "Step 6/7: Create portable zip"

$PortableZip = Join-Path $OutputDir "EggRelay-win-x64-portable.zip"
if (Test-Path $PortableZip) {
    Remove-Item -Force $PortableZip
}
Compress-Archive -Path $DistAppDir -DestinationPath $PortableZip -CompressionLevel Optimal -Force
Write-Info ("Portable zip: " + $PortableZip)

# ---------------------------------------------------------------------------
# Step 7: Inno Setup installer (when ISCC.exe is available)
# ---------------------------------------------------------------------------
Write-Step "Step 7/7: Build Inno Setup installer"

$SetupExe = Join-Path $OutputDir "EggRelay-Setup-win-x64.exe"
$Iscc = Find-Iscc
if ($null -eq $Iscc) {
    Write-Host "    Inno Setup 6 (ISCC.exe) was not found." -ForegroundColor Yellow
    Write-Host "    Skipped installer build; portable zip is ready." -ForegroundColor Yellow
    Write-Host "    Install Inno Setup 6 (e.g. winget install -e --id JRSoftware.InnoSetup) and re-run." -ForegroundColor Yellow
} else {
    Write-Info ("Using ISCC: " + $Iscc)
    $isccArgs = @(
        ("/DAppVersion=" + $Version),
        ("/DSourceDir=" + $DistAppDir),
        ("/O" + $OutputDir),
        $InstallerScript
    )
    Invoke-External -FilePath $Iscc -Arguments $isccArgs
    if (-not (Test-Path $SetupExe)) {
        Stop-Build ("Inno Setup did not produce " + $SetupExe)
    }
    Write-Info ("Installer: " + $SetupExe)
}

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
Write-Host ""
Write-Host "================ Build summary ================" -ForegroundColor Green
$exported = @($BuiltExe, $PortableZip, $SetupExe)
foreach ($artifact in $exported) {
    if (Test-Path $artifact) {
        $item = Get-Item $artifact
        $hash = (Get-FileHash -Algorithm SHA256 -Path $artifact).Hash.ToLowerInvariant()
        $sizeMb = [Math]::Round($item.Length / 1MB, 2)
        Write-Host ("ARTIFACT: " + $artifact)
        Write-Host ("  size  : " + $sizeMb + " MB (" + $item.Length + " bytes)")
        Write-Host ("  sha256: " + $hash)
    } else {
        Write-Host ("SKIPPED : " + $artifact) -ForegroundColor Yellow
    }
}
Write-Host ("DIST DIR: " + $DistAppDir)
Write-Host "===============================================" -ForegroundColor Green
exit 0
