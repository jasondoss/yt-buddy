# YT Buddy agent installer, for the Windows media center.
# In PowerShell on that PC (no admin needed; it asks once for the firewall rule):
#   irm https://raw.githubusercontent.com/jasondoss/yt-buddy/main/agent/install.ps1 | iex
# Safe to run again: it keeps your config.json (key, movie folders, screens) and progress.
$ErrorActionPreference = "Stop"
$Repo   = if ($env:YTB_REPO)   { $env:YTB_REPO }   else { "jasondoss/yt-buddy" }
$Branch = if ($env:YTB_BRANCH) { $env:YTB_BRANCH } else { "main" }
$Dir    = Join-Path $env:LOCALAPPDATA "YTBuddyAgent"
$Port   = 8095

function Say($m) { Write-Host "==> $m" -ForegroundColor Cyan }
# Windows PowerShell turns anything a program writes to stderr (even a harmless warning) into a fatal error,
# so run programs with that switched off and check their exit codes instead.
function Run { param([scriptblock]$Cmd, [string]$What)
  $old = $ErrorActionPreference; $ErrorActionPreference = "Continue"
  try { $out = & $Cmd 2>&1 | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] } } finally { $ErrorActionPreference = $old }
  if ($LASTEXITCODE -ne 0) { throw "$What failed (exit code $LASTEXITCODE)" }
  return $out
}
$env:PYTHONWARNINGS = "ignore"
New-Item -ItemType Directory -Force -Path $Dir | Out-Null

# --- Python
Say "Looking for Python 3"
$py = $null
foreach ($c in @("py -3", "python")) {
  try { $v = & cmd /c "$c --version 2>&1"; if ($v -match "Python 3\.(\d+)" -and [int]$Matches[1] -ge 9) { $py = $c; break } } catch {}
}
if (-not $py) {
  Say "No Python found; installing it with winget"
  winget install -e --id Python.Python.3.12 --silent --accept-package-agreements --accept-source-agreements
  $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
  $py = "py -3"
}

# --- the agent itself (from this folder if you're running a checkout, otherwise from GitHub)
Say "Getting the agent"
$here = if ($PSScriptRoot) { $PSScriptRoot } else { "" }
foreach ($f in @("mc_agent.py", "requirements.txt")) {
  if ($here -and (Test-Path (Join-Path $here $f)) -and ($here -ne $Dir)) { Copy-Item (Join-Path $here $f) $Dir -Force }
  elseif (-not $here -or $here -ne $Dir) {
    Invoke-WebRequest -UseBasicParsing "https://raw.githubusercontent.com/$Repo/$Branch/agent/$f" -OutFile (Join-Path $Dir $f)
  }
}

# --- stop a running copy before we touch its packages
Get-CimInstance Win32_Process -Filter "Name like 'python%'" | Where-Object { $_.CommandLine -like "*mc_agent.py*" } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

Say "Installing Python packages"
$venv = Join-Path $Dir "venv"
$vpy = Join-Path $venv "Scripts\python.exe"
if (-not (Test-Path $vpy)) { Run { cmd /c "$py -m venv `"$venv`"" } "Making the Python environment" | Out-Null }
Run { & $vpy -m pip install -q --disable-pip-version-check -r (Join-Path $Dir "requirements.txt") } "Installing packages" | Out-Null

# --- first-time settings
$cfg = Join-Path $Dir "config.json"
if (-not (Test-Path $cfg)) {
  $movies = Read-Host "Where are your movies? (you can add more folders later in config.json) [D:\Movies]"
  if (-not $movies) { $movies = "D:\Movies" }
  @{ movie_folders = @($movies.Trim('"')) } | ConvertTo-Json | Set-Content -Encoding UTF8 $cfg
}
$key = ((Run { & $vpy (Join-Path $Dir "mc_agent.py") --show-key } "Reading the agent key") | Select-Object -Last 1).ToString().Trim()

# --- firewall: only let your network in
$rule = "YT Buddy agent"
if (-not (Get-NetFirewallRule -DisplayName $rule -ErrorAction SilentlyContinue)) {
  $from = Read-Host "IP of the YT Buddy container, so only it can reach the agent (blank = anything on your LAN)"
  $remote = if ($from) { $from } else { "LocalSubnet" }
  if ($remote -eq "LocalSubnet") { Write-Host "    Tip: YT Buddy on another VLAN? Run this again with its IP, after deleting the '$rule' firewall rule." -ForegroundColor DarkGray }
  Say "Adding a firewall rule (Windows will ask for permission)"
  $cmd = "New-NetFirewallRule -DisplayName '$rule' -Direction Inbound -Protocol TCP -LocalPort $Port -RemoteAddress $remote -Action Allow -Profile Any"
  Start-Process powershell -Verb RunAs -Wait -WindowStyle Hidden -ArgumentList "-NoProfile", "-Command", $cmd
}

# --- start at logon (it has to run in your session to see your windows, so no Windows service)
Say "Making it start when you log in"
$pyw = Join-Path $venv "Scripts\pythonw.exe"
$lnk = Join-Path ([Environment]::GetFolderPath("Startup")) "YT Buddy agent.lnk"
$sh = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
$sh.TargetPath = $pyw
$sh.Arguments = "`"$(Join-Path $Dir 'mc_agent.py')`""
$sh.WorkingDirectory = $Dir
$sh.Description = "Lets YT Buddy switch screens and play movies"
$sh.Save()

Say "Starting it"
Start-Process -FilePath $pyw -ArgumentList "`"$(Join-Path $Dir 'mc_agent.py')`"" -WorkingDirectory $Dir
Start-Sleep -Seconds 3
try {
  $st = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/status" -Headers @{ "X-Agent-Key" = $key }
  Write-Host "    Running (v$($st.version)). It sees: $(($st.screens | Where-Object running | ForEach-Object label) -join ', ')" -ForegroundColor Green
} catch { Write-Host "    It didn't answer yet. Check $Dir\agent.log" -ForegroundColor Yellow }

# the adapter with a default gateway is the real network (skips VirtualBox/Hyper-V/VPN adapters)
$ip = (Get-NetIPConfiguration | Where-Object { $_.IPv4DefaultGateway -and $_.NetAdapter.Status -eq "Up" } |
       Select-Object -First 1).IPv4Address.IPAddress | Select-Object -First 1
if (-not $ip) { $ip = "<this PC's IP>" }
Write-Host ""
Write-Host "  All set! In YT Buddy: Settings (gear) -> Media center, then enter:" -ForegroundColor Green
Write-Host "    Address:  http://${ip}:$Port"
Write-Host "    Key:      $key"
Write-Host ""
Write-Host "  Settings: $cfg   (movie folders, which window is which screen)"
Write-Host "  Log:      $Dir\agent.log"
