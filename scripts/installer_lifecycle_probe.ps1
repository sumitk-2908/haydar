# Run only on a disposable GitHub-hosted Windows runner.
[CmdletBinding()]
param()
$ErrorActionPreference = "Stop"
if ($env:GITHUB_ACTIONS -ne "true" -or $env:RUNNER_ENVIRONMENT -ne "github-hosted" -or $env:RUNNER_OS -ne "Windows") {
    throw "Installer lifecycle checks require a disposable GitHub-hosted Windows runner."
}
$dist = (Resolve-Path -LiteralPath "dist").Path
$setup = Join-Path $dist "Haydar-Setup-x64.exe"
$app = Join-Path $env:LOCALAPPDATA "Haydar"
$profileDir = Join-Path $env:USERPROFILE ".haydar"
$link = Join-Path ([Environment]::GetFolderPath("Programs")) "Haydar\Haydar.lnk"
$key = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{7A9B5C2E-6F81-4B0A-9E3D-1C5E8A4B2F10}_is1"
$logs = Join-Path $env:RUNNER_TEMP "haydar-lifecycle"
$portable = Join-Path $logs "portable"
foreach ($path in @($app, $link, $key, $profileDir, $logs)) {
    if (Test-Path -LiteralPath $path) { throw "Expected a fresh runner. Found $path" }
}
New-Item -ItemType Directory -Path $logs | Out-Null

function Invoke-PackageStep($exe, $stepName, $options) {
    $log = Join-Path $logs "$stepName.log"
    $arguments = @("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/LOG=`"$log`"") + $options
    $process = Start-Process -FilePath $exe -ArgumentList $arguments -Wait -PassThru
    if ($process.ExitCode -ne 0) { throw "$stepName failed with $($process.ExitCode)" }
}

function Test-HaydarPackage($dir) {
    $cli = Join-Path $dir "haydar-cli.exe"
    & $cli --version
    if ($LASTEXITCODE -ne 0) { throw "CLI version failed in $dir" }
    $ocr = & $cli ocr-status 2>&1
    if ($LASTEXITCODE -ne 0 -or !$ocr -or $ocr -match "Python OCR adapter is not installed") {
        throw "OCR check failed in $dir. $ocr"
    }
    python scripts/packaged_startup_probe.py --exe (Join-Path $dir "haydar.exe")
    if ($LASTEXITCODE -ne 0) { throw "GUI startup failed in $dir" }
}

function Assert-Registration($version) {
    if (!(Test-Path -LiteralPath $key) -or !(Test-Path -LiteralPath $link)) {
        throw "Missing uninstall entry or Start Menu shortcut."
    }
    $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
    if ($shortcut.TargetPath -ne (Join-Path $app "haydar.exe")) { throw "Wrong shortcut target." }
    if ((Get-ItemPropertyValue -LiteralPath $key -Name DisplayVersion) -ne $version) {
        throw "Expected installed version $version"
    }
}

$env:HAYDAR_HOME = Join-Path $logs "cli-profile"
Expand-Archive -LiteralPath "$dist\haydar-win-x64.zip" -DestinationPath $portable
Test-HaydarPackage $portable
Invoke-PackageStep $setup "install" @("/CURRENTUSER")
$releaseVersion = Get-ItemPropertyValue -LiteralPath $key -Name DisplayVersion
if (!$releaseVersion -or $releaseVersion -eq "0.0.0") { throw "Missing release version" }
Assert-Registration $releaseVersion
Test-HaydarPackage $app
Invoke-PackageStep "$app\unins000.exe" "remove-clean-install" @()
if ((Test-Path -LiteralPath $key) -or (Test-Path -LiteralPath $app)) { throw "Clean uninstall failed" }

# Build an older registration and placeholder files with the same AppId. This
# fixture stays on the runner and none of its placeholder binaries are run.
$fixture = Join-Path $logs "fixture"
New-Item -ItemType Directory -Path "$fixture\installer", "$fixture\dist\haydar" -Force | Out-Null
Copy-Item -LiteralPath "installer\haydar.iss" -Destination "$fixture\installer"
foreach ($name in @("haydar.exe", "haydar-cli.exe")) {
    Set-Content -LiteralPath "$fixture\dist\haydar\$name" -Value "upgrade fixture"
}
& "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" "/DAppVersion=0.0.0" "$fixture\installer\haydar.iss"
if ($LASTEXITCODE) { throw "Could not build upgrade fixture" }
Invoke-PackageStep "$fixture\dist\Haydar-Setup-x64.exe" "install-fixture" @("/CURRENTUSER")
Assert-Registration "0.0.0"
New-Item -ItemType Directory -Path "$profileDir\db" -Force | Out-Null
$sentinels = @("$profileDir\config.json", "$profileDir\db\sample.index")
foreach ($path in $sentinels) { Set-Content -LiteralPath $path -Value '{"sample":true}' -NoNewline }
function Assert-Profile {
    foreach ($path in $sentinels) {
        if ((Get-Content -LiteralPath $path -Raw) -cne '{"sample":true}') { throw "Changed $path" }
    }
}
Invoke-PackageStep $setup "upgrade" @("/CURRENTUSER")
Assert-Registration $releaseVersion
Assert-Profile
Test-HaydarPackage $app
Invoke-PackageStep "$app\unins000.exe" "uninstall" @()
foreach ($path in @($key, $link, $app)) {
    if (Test-Path -LiteralPath $path) { throw "Uninstall left $path" }
}
Assert-Profile
