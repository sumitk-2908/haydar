# Check an unsigned installer or portable ZIP against its adjacent .sha256 file.
# Example: .\verify.ps1 -Path .\haydar-win-x64.zip

[CmdletBinding()]
param(
    [string]$Path = "Haydar-Setup-x64.exe"
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
    Write-Host "File not found: $Path" -ForegroundColor Red
    exit 1
}

$checksumFile = "$Path.sha256"
if (-not (Test-Path -LiteralPath $checksumFile -PathType Leaf)) {
    Write-Host "Checksum file not found: $checksumFile" -ForegroundColor Red
    exit 1
}

$actual = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLower()

$assetName = [IO.Path]::GetFileName($Path)
$line = ([string](Get-Content -LiteralPath $checksumFile -Raw)).Trim()
$escapedName = [regex]::Escape($assetName)
if ($line -notmatch "^([0-9a-f]{64})(?:[ \t]+\*?$escapedName)?$") {
    throw "Invalid SHA-256 checksum or filename for $assetName."
}
$expected = $Matches[1]

if ($actual -eq $expected) {
    Write-Host "OK: $Path matches its SHA-256 checksum." -ForegroundColor Green
    exit 0
} else {
    Write-Host "MISMATCH for $Path" -ForegroundColor Red
    Write-Host "  expected: $expected"
    Write-Host "  actual:   $actual"
    exit 1
}
