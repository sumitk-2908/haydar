# install.ps1 - download, verify, and install Haydar on Windows.
#
# Installs the onedir Haydar package into %LOCALAPPDATA%\Haydar via the
# per-user Inno Setup installer (no admin required), containing haydar.exe
# and the co-located optional haydar-cli.exe.
[CmdletBinding()]
param(
    [string]$Repo = "sumitk-2908/haydar",
    [string]$Version = "latest",
    [switch]$Yes
)

$ErrorActionPreference = "Stop"

function Normalize-Version ([string]$ver) {
    if ([string]::IsNullOrWhiteSpace($ver)) { return "" }
    $ver = $ver.Trim().ToLowerInvariant()
    if ($ver -match "^(?:.*? )?v?([\d\.]+(?:-[a-z0-9]+)?)$") { return $matches[1] }
    return $ver
}

function Get-TempRoot {
    foreach ($candidate in @($env:TEMP, $env:TMP, [IO.Path]::GetTempPath())) {
        if (-not [string]::IsNullOrWhiteSpace($candidate) -and (Test-Path -LiteralPath $candidate -PathType Container)) {
            return $candidate
        }
    }
    throw "No usable temporary directory is available."
}

$installDir = if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA "Haydar" } else { throw "LOCALAPPDATA is not available." }
$guiPath = Join-Path $installDir "haydar.exe"
$cliPath = Join-Path $installDir "haydar-cli.exe"
$installerAsset = "Haydar-Setup-x64.exe"
$checksumAsset = "$installerAsset.sha256"

if ((Test-Path -LiteralPath $guiPath) -or (Test-Path -LiteralPath $cliPath)) {
    Write-Host "Found existing installation in $installDir." -ForegroundColor Cyan
    Write-Host "Your indexed data and settings in %USERPROFILE%\.haydar are kept." -ForegroundColor DarkGray
    if (-not $Yes) {
        $interactive = $true
        try { $null = $Host.UI.RawUI.WindowSize } catch { $interactive = $false }
        if (-not $interactive) { throw "Noninteractive use requires -Yes; the existing installation was not changed." }
        $choices = [Management.Automation.Host.ChoiceDescription[]] @(
            [Management.Automation.Host.ChoiceDescription]::new("&No", "Keep the existing installation"),
            [Management.Automation.Host.ChoiceDescription]::new("&Yes", "Replace the existing installation")
        )
        if ($Host.UI.PromptForChoice("Existing Installation", "Replace the existing installation?", $choices, 0) -ne 1) {
            Write-Host "Installation cancelled; no files were changed." -ForegroundColor Yellow
            exit 0
        }
    }
}

$base = if ($Version -eq "latest") { "https://github.com/$Repo/releases/latest/download" } else { "https://github.com/$Repo/releases/download/$Version" }
$stage = Join-Path (Get-TempRoot) "haydar_install_$([Guid]::NewGuid().ToString('N'))"

try {
    New-Item -ItemType Directory -Force -Path $stage | Out-Null
    $stagedInstaller = Join-Path $stage $installerAsset
    $stagedSum = Join-Path $stage $checksumAsset

    Write-Host "Downloading $installerAsset ..." -ForegroundColor Cyan
    Invoke-WebRequest -Uri "$base/$installerAsset" -OutFile $stagedInstaller
    Invoke-WebRequest -Uri "$base/$checksumAsset" -OutFile $stagedSum

    $expected = ((Get-Content -LiteralPath $stagedSum -Raw).Trim() -split '\s+')[0]
    if ($expected -notmatch '^[0-9a-fA-F]{64}$') { throw "The checksum for $installerAsset is not a valid SHA-256 value." }
    $actual = (Get-FileHash -LiteralPath $stagedInstaller -Algorithm SHA256).Hash
    if ($actual -ne $expected) { throw "Checksum mismatch for $installerAsset." }
    Write-Host "Verified $installerAsset." -ForegroundColor Green

    Write-Host "Installing Haydar to $installDir ..." -ForegroundColor Cyan
    $proc = Start-Process -FilePath $stagedInstaller -ArgumentList @("/VERYSILENT", "/NORESTART", "/CURRENTUSER", "/DIR=`"$installDir`"") -Wait -PassThru
    if ($proc.ExitCode -ne 0) { throw "Installer exited with code $($proc.ExitCode)." }

    Write-Host "Installed Haydar to $installDir." -ForegroundColor Green
    Write-Host ""
    Write-Host "Launch Haydar:" -ForegroundColor Green
    Write-Host "  $guiPath" -ForegroundColor Green
    Write-Host "It completes first-run setup and indexing once, then opens warm instant search." -ForegroundColor DarkGray
    Write-Host "haydar-cli.exe is co-located alongside it for optional automation and scripting." -ForegroundColor DarkGray
} catch {
    Write-Error $_
    exit 1
} finally {
    Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
}
