# Installation

Haydar targets 64-bit Windows 10 and 11. The packaged app includes its Python runtime and ripgrep. Allow space for the program, the model download and an index that grows with your files. First setup requires an internet connection.

## Download and run

Choose one package from [GitHub Releases](https://github.com/sumitk-2908/haydar/releases). Download the matching `.sha256` file and `verify.ps1` from the same release.

| Package | How to run it after verification |
| --- | --- |
| `Haydar-Setup-x64.exe` | Run the per-user installer, then launch **Haydar** from Start. The default location is `%LOCALAPPDATA%\Haydar`. |
| `haydar-win-x64.zip` | Extract the entire archive into a folder and run `haydar.exe` there. |

Both programs, `haydar.exe` and the optional `haydar-cli.exe`, share the `_internal` directory. Keep the folder together, including when moving a portable copy.

### Verify your download

The release includes `SHA256SUMS.txt` with one SHA-256 digest per package, PowerShell script and notices file. Before running a downloaded script, compare its digest with the entry for that filename on the official release.

```powershell
Get-FileHash .\verify.ps1 -Algorithm SHA256
Get-FileHash .\Haydar-Setup-x64.exe -Algorithm SHA256
```

If the digest differs, do not run the file. Recheck the release URL and version, download again and report persistent mismatches.

Open PowerShell in the download folder. Run the command for the package you chose.

```powershell
.\verify.ps1 -Path .\Haydar-Setup-x64.exe
```

```powershell
.\verify.ps1 -Path .\haydar-win-x64.zip
```

Look for **OK**. If the check fails, stop and download the package and checksum again. You can also compare the output of `Get-FileHash .\Haydar-Setup-x64.exe -Algorithm SHA256` with the first value in the matching checksum file.

!!! warning "Unsigned packages"
    The installer and portable executables are unsigned. Windows may display a SmartScreen warning. A matching checksum verifies that the file agrees with the published hash. It cannot establish the publisher's identity or detect replacement of both the file and its checksum.

### Optional PowerShell installation

The release's `install.ps1` downloads the installer and checksum, verifies the download, then runs the installer silently. It prompts before replacing an installation it finds in the default location. Use `-Version` with a release tag to select a specific build. Use `-Yes` only when you intend to skip that prompt.

```powershell
.\install.ps1
```

## First launch and upgrades

Open **Haydar** and follow the [quick start](quick-start.md). Settings and index data live outside the program directory in `%USERPROFILE%\.haydar`. Portable copies also use this profile by default. Quit Haydar from the system tray before replacing program files.

## Uninstall

- **Installer** — remove Haydar from Windows **Installed apps**.
- **Portable ZIP** — quit Haydar and remove the extracted application folder.
- **PowerShell** — `.\uninstall.ps1` handles the default installation and removes the watcher's Startup entry. It preserves your profile by default. The `-RemoveData` switch uses the installed CLI to back up and delete the default profile. Review [what stays on disk](configuration.md#index-health-and-removal) before choosing it. If both switches are supplied, `-KeepData` takes precedence.

For optional image search, see [Image text search](quick-start.md#image-text-search).
