# Install bingecone for the current user (Windows). No admin rights needed.
#   powershell -ExecutionPolicy Bypass -File install.ps1 [-Uninstall]
param([switch]$Uninstall)
$ErrorActionPreference = "Stop"

$dir = Join-Path $env:LOCALAPPDATA "Programs\bingecone"
$classes = "HKCU:\Software\Classes"
$extensions = ".mkv", ".mp4", ".avi", ".mov", ".webm", ".m4v", ".ts", ".wmv",
              ".flv", ".mpg", ".mpeg", ".3gp", ".ogv"
$menus = @("$classes\Directory\shell", "$classes\Directory\Background\shell") +
         ($extensions | ForEach-Object { "$classes\SystemFileAssociations\$_\shell" })

function Get-UserPath { @([Environment]::GetEnvironmentVariable("Path", "User") -split ";" | Where-Object { $_ }) }

if ($Uninstall) {
    foreach ($menu in $menus) {
        foreach ($verb in "bingecone", "bingecone-skip") {
            if (Test-Path "$menu\$verb") { Remove-Item "$menu\$verb" -Recurse -Force }
        }
    }
    $rest = Get-UserPath | Where-Object { $_ -ne $dir }
    [Environment]::SetEnvironmentVariable("Path", ($rest -join ";"), "User")
    if (Test-Path $dir) { Remove-Item $dir -Recurse -Force }
    Write-Host "bingecone removed (cache kept in $env:LOCALAPPDATA\bingecone)"
    return
}

# the Microsoft Store "python" stub prints nothing, so ask Python where it lives
$python = $null
foreach ($name in "python", "py") {
    if (Get-Command $name -ErrorAction SilentlyContinue) {
        try { $python = & $name -c "import sys; print(sys.executable)" 2>$null } catch {}
        if ($python) { break }
    }
}
if (-not $python) { throw "Python 3 not found. Run: winget install Python.Python.3.13" }
$pythonw = Join-Path (Split-Path $python) "pythonw.exe"

New-Item -ItemType Directory -Force $dir | Out-Null
Copy-Item (Join-Path $PSScriptRoot "bingecone.py") $dir -Force
Set-Content (Join-Path $dir "bingecone.cmd") "@`"$python`" `"%~dp0bingecone.py`" %*" -Encoding Default

$path = Get-UserPath
if ($path -notcontains $dir) {
    [Environment]::SetEnvironmentVariable("Path", (($path + $dir) -join ";"), "User")
}

# right-click menu: folders, folder background, video files
$script = Join-Path $dir "bingecone.py"
$verbs = @(
    @{ id = "bingecone";      label = "Bingecone (continue series)";    options = "" },
    @{ id = "bingecone-skip"; label = "Bingecone + skip intro/credits"; options = "--skip " }
)
foreach ($menu in $menus) {
    $arg = if ($menu -like "*Background*") { "%V" } else { "%1" }
    foreach ($v in $verbs) {
        $key = "$menu\$($v.id)"
        New-Item "$key\command" -Force | Out-Null
        Set-ItemProperty $key -Name "(default)" -Value $v.label
        Set-ItemProperty "$key\command" -Name "(default)" -Value "`"$pythonw`" `"$script`" $($v.options)`"$arg`""
    }
}

& $python -m pip install --user --quiet numpy
if ($LASTEXITCODE -ne 0) { Write-Warning "numpy not installed; intros will not be skipped" }
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    Write-Warning "ffmpeg not found (needed for auto-skip): winget install Gyan.FFmpeg"
}
Write-Host "installed to $dir"
Write-Host "open a new terminal, then run: bingecone -h"
