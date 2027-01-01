param(
    [string]$Version = "1.1.2",
    [string]$Repo = "paperlark/gpu-share-manager",
    [string]$EmbedPythonZip = "",
    [string]$EasyTierWinZip = "",
    [switch]$ForceUpdate,
    [string]$ForceBelow = "",
    [int]$ForceAfterHours = 0
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$fx = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319'
$dist = Join-Path $root 'dist'
$helper = Join-Path $PSScriptRoot 'pack_release.py'
$pyCmd = Get-Command py -ErrorAction SilentlyContinue
if (-not $pyCmd) { $pyCmd = Get-Command python -ErrorAction SilentlyContinue }
if (-not $pyCmd) { $pyCmd = Get-Command python3 -ErrorAction SilentlyContinue }
if (-not $pyCmd) { throw "Python 3 not found in PATH (tried py, python, python3)" }
$pyExe = $pyCmd.Source
New-Item -ItemType Directory -Force -Path $dist | Out-Null

if ([string]::IsNullOrWhiteSpace($EmbedPythonZip)) {
    $cacheDir = Join-Path $dist 'cache'
    New-Item -ItemType Directory -Force -Path $cacheDir | Out-Null
    $EmbedPythonZip = Join-Path $cacheDir 'python-3.12.10-embed-amd64.zip'
    if (-not (Test-Path -LiteralPath $EmbedPythonZip)) {
        Write-Host "[0/6] Downloading official Python 3.12.10 embeddable runtime ..."
        Invoke-WebRequest -UseBasicParsing -Uri 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip' -OutFile $EmbedPythonZip
    }
}
if ([string]::IsNullOrWhiteSpace($EasyTierWinZip)) {
    $cacheDir = Join-Path $dist 'cache'
    New-Item -ItemType Directory -Force -Path $cacheDir | Out-Null
    $EasyTierWinZip = Join-Path $cacheDir 'easytier-windows-x86_64-v2.7.2.zip'
    if (-not (Test-Path -LiteralPath $EasyTierWinZip)) {
        Write-Host "[0/6] Downloading official EasyTier v2.7.2 Windows runtime ..."
        Invoke-WebRequest -UseBasicParsing -Uri 'https://github.com/EasyTier/EasyTier/releases/download/v2.7.2/easytier-windows-x86_64-v2.7.2.zip' -OutFile $EasyTierWinZip
    }
}

Write-Host "[1/6] Building Windows main desktop executable ..."
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root 'app\build.ps1')
if ($LASTEXITCODE -ne 0) { throw "Main exe build failed" }

Write-Host "[2/6] Compiling Windows uninstall.exe ..."
$ico = Join-Path $root 'app\gpu.ico'
$uninstallOut = Join-Path $dist 'uninstall.exe'
$uninstallArgs = @(
    '/nologo', '/codepage:65001', '/optimize+',
    "/win32icon:$ico",
    "/reference:$fx\WPF\WindowsBase.dll",
    "/reference:$fx\WPF\PresentationCore.dll",
    "/reference:$fx\WPF\PresentationFramework.dll",
    "/reference:$fx\System.Xaml.dll",
    '/target:winexe',
    "/out:$uninstallOut",
    (Join-Path $PSScriptRoot 'Uninstall.cs')
)
& "$fx\csc.exe" @uninstallArgs
if ($LASTEXITCODE -ne 0) { throw "uninstall.exe build failed" }

Write-Host "[3/6] Packing clean Windows embedded payload.zip (Python + EasyTier + CLI + Uninstaller + Web UI) ..."
$payloadZip = Join-Path $dist 'payload.zip'
& $pyExe -B $helper pack $root $payloadZip $EmbedPythonZip $uninstallOut $EasyTierWinZip
if ($LASTEXITCODE -ne 0) { throw "payload.zip pack failed" }
Remove-Item -LiteralPath $uninstallOut -Force

Write-Host "[4/6] Compiling GPUShareManager-Setup-v$Version.exe ..."
$setupName = "GPUShareManager-Setup-v$Version.exe"
$setupOut = Join-Path $dist $setupName
$setupArgs = @(
    '/nologo', '/codepage:65001', '/optimize+',
    "/win32icon:$ico",
    '/reference:System.Windows.Forms.dll',
    '/reference:System.IO.Compression.dll',
    "/reference:$fx\WPF\WindowsBase.dll",
    "/reference:$fx\WPF\PresentationCore.dll",
    "/reference:$fx\WPF\PresentationFramework.dll",
    "/reference:$fx\System.Xaml.dll",
    "/resource:$payloadZip,payload.zip",
    '/target:winexe',
    "/out:$setupOut",
    (Join-Path $PSScriptRoot 'Setup.cs')
)
& "$fx\csc.exe" @setupArgs
if ($LASTEXITCODE -ne 0) { throw "Setup.exe build failed" }
Remove-Item -LiteralPath $payloadZip -Force

Write-Host "[5/6] Packing Linux portable package gpu-share-manager-linux-v$Version.tar.gz ..."
$linuxName = "gpu-share-manager-linux-v$Version.tar.gz"
$linuxOut = Join-Path $dist $linuxName
& $pyExe -B $helper pack-linux $root $linuxOut $Version
if ($LASTEXITCODE -ne 0) { throw "Linux tarball pack failed" }

Write-Host "[6/6] Generating dual-platform manifest.json and SHA256SUMS.txt ..."
$fbArg = if ([string]::IsNullOrWhiteSpace($ForceBelow)) { "none" } else { $ForceBelow }
& $pyExe -B $helper manifest $root $setupOut $linuxOut $Version $Repo ($ForceUpdate.IsPresent.ToString()) $fbArg $ForceAfterHours
if ($LASTEXITCODE -ne 0) { throw "manifest generation failed" }
