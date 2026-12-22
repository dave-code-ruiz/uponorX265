<#
.SYNOPSIS
    Build the test virtualenv for uponorX265.

.DESCRIPTION
    Creates a venv (.venv by default), installs a test requirements file
    (requirements_test.txt by default), and — on Windows — puts tests/_win_stubs
    on the interpreter's path via a .pth file.

    That last step is the non-obvious one. The Home Assistant pytest plugin
    (pytest-homeassistant, or pytest-homeassistant-custom-component in the
    HA 2026.8 venv) imports homeassistant.runner while loading, and runner
    imports the POSIX-only `fcntl` and `resource` modules at module scope, so
    pytest cannot even start on Windows. A .pth is used rather than conftest.py
    because plugin entry points load before any conftest is read; .pth files run
    at interpreter startup, which is early enough.

    The two plugins must never share a venv, so when reusing an existing venv
    the script uninstalls both before installing the requested requirements.
    That makes switching an old .venv over to the current requirements safe.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\setup-test-env.ps1

.EXAMPLE
    # Separate venv for the HA 2026.8 compat run; see tests/README.md.
    powershell -ExecutionPolicy Bypass -File scripts\setup-test-env.ps1 -Requirements requirements_test_ha2026_8.txt -Venv .venv-ha2026.8
#>

[CmdletBinding()]
param(
    # Python to build the venv from. pytest-homeassistant requires 3.14.2+.
    [string]$PythonVersion = '3.14',
    # Requirements file to install, relative to the repo root.
    [string]$Requirements = 'requirements_test.txt',
    # Venv directory, relative to the repo root.
    [string]$Venv = '.venv',
    # Recreate the venv from scratch instead of reusing an existing one.
    [switch]$Force
)

$ErrorActionPreference = 'Stop'

$repoRoot = Split-Path -Parent $PSScriptRoot
$venvDir = Join-Path $repoRoot $Venv
$venvPython = Join-Path $venvDir 'Scripts\python.exe'
$requirementsFile = Join-Path $repoRoot $Requirements

if (-not (Test-Path $requirementsFile)) { throw "No such requirements file: $requirementsFile" }

if ($Force -and (Test-Path $venvDir)) {
    Write-Host "Removing existing $venvDir"
    Remove-Item -Recurse -Force $venvDir
}

$reused = Test-Path $venvPython
if (-not $reused) {
    Write-Host "Creating venv at $venvDir (Python $PythonVersion)"
    & py "-$PythonVersion" -m venv $venvDir
    if ($LASTEXITCODE -ne 0) { throw "Failed to create venv with Python $PythonVersion" }
}

Write-Host 'Installing test requirements'
& $venvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw 'Failed to upgrade pip' }
if ($reused) {
    # Whichever plugin the requirements file names gets reinstalled below.
    & $venvPython -m pip uninstall -y pytest-homeassistant pytest-homeassistant-custom-component
    if ($LASTEXITCODE -ne 0) { throw 'Failed to uninstall the existing pytest plugin' }
}
& $venvPython -m pip install -r $requirementsFile
if ($LASTEXITCODE -ne 0) { throw "Failed to install $Requirements" }

# Windows only: the real fcntl/resource exist everywhere else, and the stdlib
# copies take precedence over a .pth path anyway, but there is no reason to
# add the shim on a platform that does not need it.
if ($IsWindows -or $env:OS -eq 'Windows_NT') {
    $stubs = Join-Path $repoRoot 'tests\_win_stubs'
    $sitePackages = Join-Path $venvDir 'Lib\site-packages'
    $pth = Join-Path $sitePackages '_uponor_win_stubs.pth'
    # Forward slashes: a .pth line is used verbatim, and backslashes in it are
    # not unescaped, so a path with e.g. \t in it would silently not resolve.
    # WriteAllText with an explicit BOM-less encoding, because Windows
    # PowerShell 5.1's `-Encoding utf8` always emits a BOM and site.py takes
    # each .pth line as a literal path — a leading U+FEFF makes it not resolve.
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($pth, $stubs.Replace('\', '/') + "`n", $utf8NoBom)
    Write-Host "Wrote $pth -> $stubs"
}

Write-Host ''
Write-Host 'Done. Run the suite with:'
Write-Host "    $Venv\Scripts\python.exe -m pytest"
