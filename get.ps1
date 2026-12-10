# Install or update Beastfly. On Windows, in PowerShell:
#
#   irm https://raw.githubusercontent.com/faarisaahmed/Beastfly/main/get.ps1 | iex
#
# Downloads the latest release into %LOCALAPPDATA%\beastfly\app (replacing any
# older copy there) and runs its install.ps1, which puts `beastfly` on your
# PATH. Your mods, profiles and settings live elsewhere and are never touched.
#
# Everything is inside a script block so that an error stops the install
# without closing the PowerShell window it was pasted into.
& {
    $ErrorActionPreference = "Stop"
    $ProgressPreference = "SilentlyContinue"
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

    $url = "https://github.com/faarisaahmed/Beastfly/releases/latest/download/beastfly.zip"
    $dir = Join-Path $env:LOCALAPPDATA "beastfly\app"
    $tmp = Join-Path $env:LOCALAPPDATA ("beastfly\.get-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force -Path $tmp | Out-Null
    try {
        Write-Host "Downloading Beastfly..."
        $zip = Join-Path $tmp "beastfly.zip"
        Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $zip
        $unpacked = Join-Path $tmp "new"
        Expand-Archive -Force -Path $zip -DestinationPath $unpacked
        $src = Get-ChildItem -Directory -Path $unpacked | Select-Object -First 1
        if (-not $src -or -not (Test-Path (Join-Path $src.FullName "install.ps1"))) {
            throw "The download doesn't look like Beastfly - nothing was changed."
        }
        if (Test-Path $dir) { Remove-Item -Recurse -Force $dir }
        Move-Item -Path $src.FullName -Destination $dir
        & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $dir "install.ps1")
    } catch {
        Write-Host "Beastfly wasn't installed: $($_.Exception.Message)" -ForegroundColor Red
    } finally {
        Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
    }
}
