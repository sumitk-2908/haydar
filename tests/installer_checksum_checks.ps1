# Exercise the installer download boundary without a network or a real installer.
param([Parameter(Mandatory)][string]$FixtureDir, [string]$Failure)
$ErrorActionPreference = 'Stop'
$env:TEMP = $FixtureDir
$env:LOCALAPPDATA = $FixtureDir
function Invoke-WebRequest($Uri, $OutFile) {
    if (!$Uri.StartsWith('https://github.com/sumitk-2908/haydar/releases/latest/download/')) {
        throw "Unexpected download source"
    }
    Copy-Item -LiteralPath (Join-Path $FixtureDir ([IO.Path]::GetFileName($Uri))) -Destination $OutFile
    if ($Failure -eq "download") { throw "simulated interruption" }
}
function Start-Process($FilePath, $ArgumentList, [switch]$Wait, [switch]$PassThru) {
    Set-Content -LiteralPath (Join-Path $FixtureDir "launch-requested") -Value $FilePath
    if ($Failure -eq "installer") { throw "simulated interruption" }
    return @{ ExitCode = 0 }
}
& "$PSScriptRoot/../install.ps1" -Yes
