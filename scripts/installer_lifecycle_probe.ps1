# Run only on a disposable GitHub-hosted Windows runner.
[CmdletBinding()]
param([switch]$LegacyUpgrade)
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
    $process = Start-Process -FilePath $exe -WindowStyle Hidden -ArgumentList $arguments -Wait -PassThru
    if ($process.ExitCode -ne 0) { throw "$stepName failed with $($process.ExitCode)" }
}

function Test-HaydarPackage($dir) {
    $cli = Join-Path $dir "haydar-cli.exe"
    $reported = & $cli --version
    if ($LASTEXITCODE -ne 0 -or "$reported".Trim() -cne "Haydar v$expectedVersion") {
        throw "CLI version mismatch in $dir. $reported"
    }
    $ocr = & $cli ocr-status 2>&1
    if ($LASTEXITCODE -ne 0 -or !$ocr -or $ocr -match "Python OCR adapter is not installed") {
        throw "OCR check failed in $dir. $ocr"
    }
    python scripts/packaged_startup_probe.py --exe (Join-Path $dir "haydar.exe") --expected-version $expectedVersion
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
$expectedVersion = python -c "import runpy; print(runpy.run_path('src/haydar/__init__.py')['__version__'])"
if ($LASTEXITCODE -or !$expectedVersion) { throw "Missing source version" }
Expand-Archive -LiteralPath "$dist\haydar-win-x64.zip" -DestinationPath $portable
Test-HaydarPackage $portable
Invoke-PackageStep $setup "install" @("/CURRENTUSER")
$releaseVersion = Get-ItemPropertyValue -LiteralPath $key -Name DisplayVersion
if ($releaseVersion -cne $expectedVersion) { throw "Installer version mismatch" }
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
Invoke-PackageStep $setup "reinstall" @("/CURRENTUSER")
Assert-Registration $releaseVersion
Assert-Profile
Invoke-PackageStep "$app\unins000.exe" "remove-reinstall" @()
Assert-Profile
if (!$LegacyUpgrade) { return }

# The runner guard above and the fresh-directory checks are mandatory. Keep
# the placeholder profile intact for diagnostics and start with a clean home.
if (Test-Path -LiteralPath $app) { throw "Unexpected files after uninstall" }
$startup = Join-Path ([Environment]::GetFolderPath("Startup")) "haydar_watcher.bat"
if (Test-Path -LiteralPath $startup) { throw "Unexpected Startup watcher" }
Move-Item -LiteralPath $profileDir -Destination "$logs\placeholder-profile"
New-Item -ItemType Directory -Path $app | Out-Null
$pins = @{
    "haydar.exe" = "533815A53016E6881440BC71E1BC9E604E955D0D9F0AB2F49E50F739B1A1B666"
    "haydar-cli.exe" = "47324142603D7839ADBEB53A82DAD30CA60CE83EE259A583F2BD776CCE3958ED"
}
foreach ($name in $pins.Keys) {
    $url = "https://github.com/sumitk-2908/haydar/releases/download/v0.8.0/$name"
    Invoke-WebRequest -Uri $url -OutFile "$app\$name"
    Invoke-WebRequest -Uri "$url.sha256" -OutFile "$app\$name.sha256"
    $sidecar = ((Get-Content -Raw -LiteralPath "$app\$name.sha256").Trim() -split '\s+')[0]
    if ($sidecar -ne $pins[$name] -or (Get-FileHash -LiteralPath "$app\$name").Hash -ne $pins[$name]) {
        throw "Unverified legacy executable $name"
    }
}
$env:HAYDAR_HOME = $profileDir
$legacy = Join-Path $logs "legacy-app"
Copy-Item -LiteralPath $app -Destination $legacy -Recurse
$docs = Join-Path $env:USERPROFILE "Haydar upgrade documents"
New-Item -ItemType Directory -Path $docs | Out-Null
Set-Content -LiteralPath "$docs\quartz.txt" -Value "Quartz crystals in the orchard."
$original = (Get-FileHash -LiteralPath "$docs\quartz.txt").Hash
$priorPath = [Environment]::GetEnvironmentVariable("Path", "User")
[Environment]::SetEnvironmentVariable("Path", "$priorPath;$app", "User")
Set-Content -LiteralPath $startup -Value ('@"' + $app + '\haydar-cli.exe" watch')
& "$app\haydar-cli.exe" init --yes --folders $docs
if ($LASTEXITCODE -or !(Test-Path "$profileDir\db\haydar_cache.db")) { throw "Legacy indexing failed" }
Copy-Item -LiteralPath $profileDir -Destination "$logs\legacy-backup" -Recurse
# Prevent replacement of one executable. A failed upgrade must leave the
# profile intact and must not report success with a mixture of old and new files.
$locked = [IO.File]::Open("$app\haydar-cli.exe", "Open", "Read", "Read")
try {
    $attempt = Start-Process -FilePath $setup -WindowStyle Hidden -Wait -PassThru -ArgumentList @(
        "/CURRENTUSER", "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
        "/NOCLOSEAPPLICATIONS", "/LOG=`"$logs\locked-upgrade.log`""
    )
    if (!$attempt.ExitCode) { throw "Locked upgrade unexpectedly reported success" }
} finally {
    $locked.Dispose()
}
foreach ($name in $pins.Keys) {
    if ((Get-FileHash -LiteralPath "$app\$name").Hash -ne $pins[$name]) {
        throw "Locked upgrade did not restore $name"
    }
}
if ((Get-FileHash "$profileDir\config.json").Hash -ne (Get-FileHash "$logs\legacy-backup\config.json").Hash) {
    throw "Locked upgrade changed settings"
}
Invoke-PackageStep $setup "upgrade-080" @("/CURRENTUSER")
Assert-Registration $releaseVersion
Test-HaydarPackage $app
& "$app\haydar-cli.exe" reindex --yes
if ($LASTEXITCODE) { throw "Candidate rebuild failed" }
Rename-Item -LiteralPath "$docs\quartz.txt" -NewName "renamed.txt"
& "$portable\haydar-cli.exe" reindex --yes
if ($LASTEXITCODE) { throw "Portable rebuild failed" }
$env:HF_HUB_OFFLINE = "1"
foreach ($dir in @($app, $portable)) {
    $answer = & "$dir\haydar-cli.exe" search quartz --mode semantic
    if ($LASTEXITCODE -or !("$answer" -match 'renamed\.txt') -or "$answer" -match 'quartz\.txt') {
        throw "Shared profile search failed in $dir"
    }
}
if ((Get-FileHash -LiteralPath "$docs\renamed.txt").Hash -ne $original) { throw "Document changed" }
Invoke-PackageStep "$app\unins000.exe" "uninstall-080-upgrade" @()
if (!(Test-Path "$profileDir\config.json")) { throw "Lost upgraded profile" }
& "$portable\haydar-cli.exe" uninstall --remove-data --profile $profileDir --yes
if ($LASTEXITCODE -or (Test-Path "$profileDir\config.json") -or (Test-Path $startup)) {
    throw "Explicit cleanup failed"
}
if ((Get-FileHash -LiteralPath "$docs\renamed.txt").Hash -ne $original) { throw "Lost document" }
# Restore the matching old profile separately. Never open the new profile with
# the old executable. Reapply the latest scope before querying the backup.
$env:HAYDAR_HOME = "$logs\legacy-backup"
Rename-Item -LiteralPath "$docs\renamed.txt" -NewName "quartz.txt"
$restored = Get-Content -Raw -LiteralPath "$env:HAYDAR_HOME\config.json" | ConvertFrom-Json
$restored.folders = @($docs)
$restored.excluded_patterns = @("private")
$restored | ConvertTo-Json -Depth 32 | Set-Content -Encoding utf8NoBOM -LiteralPath "$env:HAYDAR_HOME\config.json"
$answer = & "$legacy\haydar-cli.exe" search quartz --mode semantic
if ($LASTEXITCODE -or "$answer" -notmatch 'quartz\.txt') { throw "Legacy snapshot restore failed" }
[Environment]::SetEnvironmentVariable("Path", $priorPath, "User")
