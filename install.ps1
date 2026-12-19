# enaid one-line installer for Windows (PowerShell 5.1+ / PowerShell 7).
#
#   irm https://raw.githubusercontent.com/orparton/enaid/main/install.ps1 | iex
#
# Clones (or fast-forwards) enaid into %LOCALAPPDATA%\enaid, builds a private
# .venv with requirements.txt, writes an enaid.cmd launcher, and puts a clickable
# enaid shortcut on the Desktop and in the Start Menu. The shortcut opens
# Windows Terminal when it is installed, and cmd.exe otherwise.
#
# Override the location with $env:ENAID_HOME or the source with
# $env:ENAID_REPO_URL; skip the shortcuts with $env:ENAID_NO_DESKTOP=1 and the
# final launch with $env:ENAID_NO_LAUNCH=1 (or -NoLaunch).

[CmdletBinding()]
param(
    [switch]$NoLaunch
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
# PowerShell 7.4+ turns native-command failures into terminating errors; this
# script checks $LASTEXITCODE itself, so keep the classic behaviour.
if (Get-Variable -Name PSNativeCommandUseErrorActionPreference -ErrorAction SilentlyContinue) {
    $PSNativeCommandUseErrorActionPreference = $false
}

function Write-Step([string]$Message) {
    Write-Host $Message -ForegroundColor DarkGray
}

function Stop-Install([string]$Message) {
    Write-Host "install: $Message" -ForegroundColor Red
    exit 1
}

$RepoUrl = if ($env:ENAID_REPO_URL) { $env:ENAID_REPO_URL } else { 'https://github.com/orparton/enaid.git' }

# Profile folders can be redirected (OneDrive, roaming profiles) or missing in
# stripped-down sessions, so resolve them once and fail with a clear message
# rather than letting Join-Path build a relative path.
$LocalAppData = $env:LOCALAPPDATA
if (-not $LocalAppData -and $env:USERPROFILE) {
    $LocalAppData = Join-Path $env:USERPROFILE 'AppData\Local'
}
if (-not $LocalAppData) {
    Stop-Install 'LOCALAPPDATA is not set; run this from a normal user session'
}

$RoamingAppData = $env:APPDATA
if (-not $RoamingAppData -and $env:USERPROFILE) {
    $RoamingAppData = Join-Path $env:USERPROFILE 'AppData\Roaming'
}
if (-not $RoamingAppData) {
    Stop-Install 'APPDATA is not set; run this from a normal user session'
}

$InstallDir = if ($env:ENAID_HOME) { $env:ENAID_HOME } else { Join-Path $LocalAppData 'enaid' }

Write-Step 'enaid installer'

# --------------------------------------------------------------- prerequisites

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    Stop-Install 'git is required (https://git-scm.com/download/win)'
}

$Python = $null
foreach ($candidate in @('python', 'py')) {
    $command = Get-Command $candidate -ErrorAction SilentlyContinue
    if (-not $command) { continue }
    $baseArgs = if ($candidate -eq 'py') { @('-3') } else { @() }
    & $command.Source @baseArgs -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' 2>$null
    if ($LASTEXITCODE -eq 0) {
        $version = (& $command.Source @baseArgs -V 2>&1 | Out-String).Trim()
        $Python = [pscustomobject]@{ Exe = $command.Source; Args = $baseArgs; Version = $version }
        break
    }
}
if (-not $Python) {
    Stop-Install 'Python 3.10 or newer is required (https://www.python.org/downloads/windows/)'
}

Write-Step "$($Python.Version.Trim())  //  $((git --version).Trim())"

# ------------------------------------------------------------ clone or update

$gitDir = Join-Path $InstallDir '.git'
if (Test-Path $gitDir) {
    Write-Step "updating $InstallDir"
    git -C $InstallDir pull --ff-only --quiet
    if ($LASTEXITCODE -ne 0) { Stop-Install "could not update $InstallDir (local changes?)" }
}
elseif ((Test-Path $InstallDir) -and (Get-ChildItem -Force $InstallDir | Select-Object -First 1)) {
    Stop-Install "$InstallDir already exists and is not a git checkout"
}
else {
    Write-Step "cloning $RepoUrl -> $InstallDir"
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $InstallDir) | Out-Null
    git clone --depth 1 --quiet $RepoUrl $InstallDir
    if ($LASTEXITCODE -ne 0) { Stop-Install "could not clone $RepoUrl" }
}

# ---------------------------------------------------------------------- .venv

$Venv = Join-Path $InstallDir '.venv'
$VenvPython = Join-Path $Venv 'Scripts\python.exe'
if (Test-Path $VenvPython) {
    Write-Step "reusing $Venv"
}
else {
    Write-Step "creating $Venv"
    $baseArgs = $Python.Args
    & $Python.Exe @baseArgs -m venv $Venv
    if ($LASTEXITCODE -ne 0) { Stop-Install 'could not create a virtualenv' }
}

Write-Step 'installing requirements'
& $VenvPython -m pip install --quiet --disable-pip-version-check --upgrade pip 2>$null
& $VenvPython -m pip install --quiet --disable-pip-version-check -r (Join-Path $InstallDir 'requirements.txt')
if ($LASTEXITCODE -ne 0) { Stop-Install 'pip could not install requirements.txt' }

# ------------------------------------------------------------------- launcher

$BinDir = Join-Path $InstallDir 'bin'
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$Wrapper = Join-Path $BinDir 'enaid.cmd'
$wrapperLines = "@echo off`r`n`"$VenvPython`" `"$(Join-Path $InstallDir 'main.py')`" %*`r`n"
[System.IO.File]::WriteAllText($Wrapper, $wrapperLines, [System.Text.Encoding]::ASCII)
Write-Step "installed $Wrapper"

# Put the launcher on the user PATH so typing `enaid` works in a new terminal.
$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (-not $userPath) { $userPath = '' }
$pathEntries = @($userPath -split ';' | Where-Object { $_ })
if ($pathEntries -notcontains $BinDir) {
    $newPath = (@($pathEntries) + $BinDir) -join ';'
    [Environment]::SetEnvironmentVariable('Path', $newPath, 'User')
    Write-Step "added $BinDir to PATH (open a new terminal to use enaid)"
}

# ----------------------------------------------------------------------- icon
#
# A 256x256 amber-on-black terminal prompt, saved as a PNG payload inside a
# single-image .ico so Explorer and the Start Menu show real art.

$IconPath = Join-Path $InstallDir 'enaid.ico'
if (Test-Path $IconPath) { Remove-Item $IconPath -Force }
try {
    Add-Type -AssemblyName System.Drawing
    $size = 256
    $bitmap = New-Object System.Drawing.Bitmap($size, $size)
    $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
    $graphics.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
    $bg = New-Object System.Drawing.SolidBrush([System.Drawing.Color]::FromArgb(11, 11, 11))
    $amber = [System.Drawing.Color]::FromArgb(255, 176, 0)
    $graphics.FillRectangle($bg, 0, 0, $size, $size)
    $frame = New-Object System.Drawing.Pen($amber, 5)
    $graphics.DrawRectangle($frame, 10, 10, $size - 21, $size - 21)
    $stroke = New-Object System.Drawing.Pen($amber, 16)
    $stroke.StartCap = [System.Drawing.Drawing2D.LineCap]::Square
    $stroke.EndCap = [System.Drawing.Drawing2D.LineCap]::Square
    $points = [System.Drawing.Point[]]@(
        (New-Object System.Drawing.Point(70, 88)),
        (New-Object System.Drawing.Point(112, 128)),
        (New-Object System.Drawing.Point(70, 168))
    )
    $graphics.DrawLines($stroke, $points)
    $graphics.DrawLine($stroke, 136, 172, 190, 172)
    $graphics.Dispose()

    $pngStream = New-Object System.IO.MemoryStream
    $bitmap.Save($pngStream, [System.Drawing.Imaging.ImageFormat]::Png)
    $bitmap.Dispose()
    $png = $pngStream.ToArray()
    $pngStream.Dispose()

    $ico = New-Object System.IO.MemoryStream
    $writer = New-Object System.IO.BinaryWriter($ico)
    $writer.Write([uint16]0)             # reserved
    $writer.Write([uint16]1)             # type: icon
    $writer.Write([uint16]1)             # one image
    $writer.Write([byte]0)               # width 0 => 256
    $writer.Write([byte]0)               # height 0 => 256
    $writer.Write([byte]0)               # palette
    $writer.Write([byte]0)               # reserved
    $writer.Write([uint16]1)             # planes
    $writer.Write([uint16]32)            # bits per pixel
    $writer.Write([uint32]$png.Length)   # payload size
    $writer.Write([uint32]22)            # payload offset
    $writer.Write($png)
    $writer.Flush()
    [System.IO.File]::WriteAllBytes($IconPath, $ico.ToArray())
    $writer.Dispose()
    $ico.Dispose()
}
catch {
    Write-Step 'note: could not build enaid.ico; shortcuts still work'
}

# ------------------------------------------------------------------ shortcuts

if ($env:ENAID_NO_DESKTOP -ne '1') {
    $shell = New-Object -ComObject WScript.Shell
    $terminal = Get-Command 'wt.exe' -ErrorAction SilentlyContinue
    $desktop = [Environment]::GetFolderPath('Desktop')
    if (-not $desktop -and $env:USERPROFILE) {
        $desktop = Join-Path $env:USERPROFILE 'Desktop'
    }
    if (-not $desktop) { Stop-Install 'no Desktop folder is configured for this account' }
    $startMenu = Join-Path $RoamingAppData 'Microsoft\Windows\Start Menu\Programs'

    if ($terminal) {
        $targetPath = $terminal.Source
        $targetArgs = "`"$Wrapper`""
    }
    else {
        $targetPath = if ($env:ComSpec) { $env:ComSpec } else { 'cmd.exe' }
        $targetArgs = "/k `"`"$Wrapper`"`""
    }

    $targets = @(
        @{ Dir = $desktop; Name = 'enaid' },
        @{ Dir = $startMenu; Name = 'enaid' }
    )
    foreach ($target in $targets) {
        New-Item -ItemType Directory -Force -Path $target.Dir | Out-Null
        $shortcut = $shell.CreateShortcut((Join-Path $target.Dir "$($target.Name).lnk"))
        $shortcut.TargetPath = $targetPath
        $shortcut.Arguments = $targetArgs
        $shortcut.WorkingDirectory = $InstallDir
        $shortcut.Description = 'enaid - a terminal code-sharing social app'
        if (Test-Path $IconPath) { $shortcut.IconLocation = "$IconPath,0" }
        $shortcut.Save()
        Write-Step "added $(Join-Path $target.Dir 'enaid.lnk')"
    }
}

Write-Step 'done -- start it from the enaid shortcut or type enaid in a new terminal'

# ---------------------------------------------------------------------- launch

if ($NoLaunch -or $env:ENAID_NO_LAUNCH -eq '1') { return }

$startShortcut = Join-Path (Join-Path $RoamingAppData 'Microsoft\Windows\Start Menu\Programs') 'enaid.lnk'
if (Test-Path $startShortcut) {
    Start-Process -FilePath $startShortcut
}
else {
    Start-Process -FilePath $Wrapper
}
