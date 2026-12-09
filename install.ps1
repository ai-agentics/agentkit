# agentkit installer for Windows (PowerShell 5.1+ or 7): uv + task, the kit, any overlays, then `ak install`.
#
#   git clone https://github.com/ai-agentics/agentkit $HOME\agentkit; & $HOME\agentkit\install.ps1 [-Overlay NAME=URL,...]
#
# -Overlay NAME=URL   clone a private or employer overlay repo to <Kit>-NAME and link it as overlays\NAME.   -Kit DIR   where the kit lives.
# uv and task: installed with winget when present, otherwise downloaded from astral.sh and the go-task releases
# (unpinned network installs: read them first, or install both yourself; set AK_NO_DOWNLOAD=1 to install nothing: it stops before winget or any download if uv or task is missing).
# Symlinks need Developer Mode (Settings > For developers); without it `ak link` refuses before writing anything.
# Exit codes: 0 installed and healthy; 10 installed, but `ak doctor` reported problems; 5 installed, but some paths were
# skipped (not from agentkit); anything else: not installed.
# Untested on real Windows so far: report problems and fix them here.
param([string[]]$Overlay = @(), [string]$Kit = "")
$ErrorActionPreference = "Stop"

$Bin = Join-Path $HOME ".local\bin"
$KitUrl = if ($env:AK_KIT_URL) { $env:AK_KIT_URL } else { "https://github.com/ai-agentics/agentkit.git" }
if (-not $Kit) {
  if (Test-Path (Join-Path $PSScriptRoot "agentkit.json")) { $Kit = $PSScriptRoot }
  else { $Kit = Join-Path $HOME "agentkit" }
}
function Say($m) { Write-Host "==> $m" -ForegroundColor Cyan }
function Fail($m, $code = 1) { Write-Host "install.ps1: $m" -ForegroundColor Red; exit $code }
New-Item -ItemType Directory -Force -Path $Bin | Out-Null
$env:Path = "$Bin;$env:Path"
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { Fail "git is required (winget install Git.Git)" 3 }

function MayInstall($what) { if ($env:AK_NO_DOWNLOAD -eq "1") { Fail "$what is missing and AK_NO_DOWNLOAD=1: install it yourself, then re-run" 3 } }
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
  MayInstall "uv"
  if (Get-Command winget -ErrorAction SilentlyContinue) {
    Say "installing uv with winget"; winget install --id astral-sh.uv -e
    if ($LASTEXITCODE -ne 0) { Fail "winget install uv failed" 3 }
  } else {
    Say "downloading the official uv installer from astral.sh"
    $env:UV_INSTALL_DIR = $Bin; $env:INSTALLER_NO_MODIFY_PATH = "1"
    Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
  }
}
if (-not (Get-Command task -ErrorAction SilentlyContinue)) {
  MayInstall "task"
  if (Get-Command winget -ErrorAction SilentlyContinue) {
    Say "installing task with winget"; winget install --id Task.Task -e
    if ($LASTEXITCODE -ne 0) { Fail "winget install task failed" 3 }
  } else {
    Say "downloading task from the go-task releases"
    $arch = if ([Environment]::Is64BitOperatingSystem) { if ($env:PROCESSOR_ARCHITECTURE -eq "ARM64") { "arm64" } else { "amd64" } } else { "386" }
    $zip = Join-Path $env:TEMP "task.zip"
    Invoke-WebRequest "https://github.com/go-task/task/releases/latest/download/task_windows_$arch.zip" -OutFile $zip
    Expand-Archive $zip -DestinationPath $Bin -Force
    Remove-Item $zip
  }
}
# winget puts new tools on the machine PATH, not this session's.
$env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User") + ";$Bin"

function Clone($url, $dir) {
  $bundled = ($dir -eq $PSScriptRoot) -and (Test-Path (Join-Path $dir "agentkit.json")) -and (Test-Path (Join-Path $dir "Taskfile.yml"))
  if ((Test-Path (Join-Path $dir ".git")) -or $bundled) { Say "have $dir"; return }
  Say "cloning $url -> $dir"
  if ((Get-Command gh -ErrorAction SilentlyContinue) -and $url.StartsWith("https://github.com/")) {
    gh repo clone ($url.Substring(19) -replace "\.git$", "") $dir -- --quiet
  } else { git clone --quiet $url $dir }
  if ($LASTEXITCODE -ne 0) { Fail "cannot clone $url" 6 }
}
$script:Warn = $false
function MustAk() {
  uv run --quiet --script (Join-Path $Kit "tools\ak.py") @args
  if ($LASTEXITCODE -eq 10) { $script:Warn = $true }
  elseif ($LASTEXITCODE -ne 0) { Fail "ak $($args[0]) failed with exit $LASTEXITCODE; nothing was reported as installed" $LASTEXITCODE }
}
New-Item -ItemType Directory -Force -Path (Split-Path $Kit -Parent) | Out-Null
Clone $KitUrl $Kit
foreach ($o in $Overlay) {
  $name, $url = $o -split "=", 2
  if (-not $name -or -not $url) { Fail "bad -Overlay '$o' (want NAME=URL)" 2 }
  Clone $url "$Kit-$name"
  Say "overlay $name"
  MustAk overlay $name $url --dir "$Kit-$name"
}

Say "ak install"
MustAk install

$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (-not ($userPath -split ";" -contains $Bin)) {
  [Environment]::SetEnvironmentVariable("Path", "$Bin;$userPath", "User")
  Say "added $Bin to your user PATH; open a new terminal"
}
if ($script:Warn) { Say "installed, but ak doctor reported problems (see above)"; exit 10 }
Say "done: try 'ak list SCOPE=p', 'ak doctor', then 'cop-p', 'cc-p' or 'pi-p' to start an agent"
