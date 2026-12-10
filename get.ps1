# Install or update Beastfly. On Windows, in PowerShell:
#
#   irm https://raw.githubusercontent.com/faarisaahmed/Beastfly/main/get.ps1 | iex
#
# Downloads the latest release into %LOCALAPPDATA%\beastfly\app (replacing any
# older copy there) and runs its install.ps1, which puts `beastfly` on your
# PATH. Your mods, profiles and settings live elsewhere and are never touched.
#
# Beastfly is written in Python. If this machine has no usable Python 3.8+,
# a private copy is downloaded into %LOCALAPPDATA%\beastfly\python for
# Beastfly alone - nothing is installed system-wide.
#
# Everything is inside a script block so that an error stops the install
# without closing the PowerShell window it was pasted into.
& {
    $ErrorActionPreference = "Stop"
    $ProgressPreference = "SilentlyContinue"
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

    # BEASTFLY_ZIP lets CI install a build that hasn't been released yet.
    $url = if ($env:BEASTFLY_ZIP) { $env:BEASTFLY_ZIP } else {
        "https://github.com/faarisaahmed/Beastfly/releases/latest/download/beastfly.zip" }
    $root = Join-Path $env:LOCALAPPDATA "beastfly"
    $dir = Join-Path $root "app"
    $private = Join-Path $root "python"
    $privateExe = Join-Path $private "python.exe"

    # python-build-standalone, pinned to one build and checked against its
    # published SHA-256 so the download can't be swapped.
    $pbsUrl = "https://github.com/astral-sh/python-build-standalone/releases/download/20261208/cpython-3.12.16%2B20261208-x86_64-pc-windows-msvc-install_only_stripped.tar.gz"
    $pbsSum = "82436afd216d3c0b6475bca0a89303805e1f06078403daee00704f702759c7d8"

    function Test-Python($command) {
        try {
            & $command -c "import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)" 2>$null | Out-Null
            return $LASTEXITCODE -eq 0
        } catch { return $false }
    }

    New-Item -ItemType Directory -Force -Path $root | Out-Null
    $tmp = Join-Path $root (".get-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force -Path $tmp | Out-Null
    try {
        # The private Python if an earlier install set it up, else the
        # system's, else a fresh private one. The Microsoft Store "python"
        # placeholder fails Test-Python, so it's skipped rather than opened.
        $python = $null
        if (Test-Path $privateExe) { if (Test-Python $privateExe) { $python = $privateExe } }
        if (-not $python -and -not $env:BEASTFLY_PRIVATE_PYTHON) {
            foreach ($candidate in @("py", "python", "python3")) {
                if ((Get-Command $candidate -ErrorAction SilentlyContinue) -and (Test-Python $candidate)) {
                    $python = $candidate
                    break
                }
            }
        }
        if (-not $python) {
            Write-Host "No Python found - downloading a private copy for Beastfly (about 20 MB)..."
            $archive = Join-Path $tmp "python.tar.gz"
            Invoke-WebRequest -UseBasicParsing -Uri $pbsUrl -OutFile $archive
            if ((Get-FileHash -Algorithm SHA256 $archive).Hash.ToLower() -ne $pbsSum) {
                throw "The Python download didn't match its checksum - nothing was changed."
            }
            $unpackedPy = Join-Path $tmp "py"
            New-Item -ItemType Directory -Force -Path $unpackedPy | Out-Null
            & tar.exe -xzf $archive -C $unpackedPy
            if ($LASTEXITCODE -ne 0) { throw "Couldn't unpack Python." }
            if (Test-Path $private) { Remove-Item -Recurse -Force $private }
            Move-Item -Path (Join-Path $unpackedPy "python") -Destination $private
            if (-not (Test-Python $privateExe)) { throw "The private Python doesn't run on this machine." }
            $python = $privateExe
        }

        Write-Host "Downloading Beastfly..."
        $zip = Join-Path $tmp "beastfly.zip"
        if (Test-Path $url) { Copy-Item $url $zip }
        else { Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $zip }
        $unpacked = Join-Path $tmp "new"
        Expand-Archive -Force -Path $zip -DestinationPath $unpacked
        $src = Get-ChildItem -Directory -Path $unpacked | Select-Object -First 1
        if (-not $src -or -not (Test-Path (Join-Path $src.FullName "install.ps1"))) {
            throw "The download doesn't look like Beastfly - nothing was changed."
        }
        if (Test-Path $dir) { Remove-Item -Recurse -Force $dir }
        Move-Item -Path $src.FullName -Destination $dir
        $env:BEASTFLY_PYTHON = $python
        & powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $dir "install.ps1")
    } catch {
        Write-Host "Beastfly wasn't installed: $($_.Exception.Message)" -ForegroundColor Red
    } finally {
        Remove-Item Env:\BEASTFLY_PYTHON -ErrorAction SilentlyContinue
        Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
    }
}
