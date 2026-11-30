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
if (-not (Test-Path (Join-Path $venv "Scripts\python.exe"))) { & cmd /c "$py -m venv `"$venv`"" }
& (Join-Path $venv "Scripts\python.exe") -m pip install -q --upgrade pip
& (Join-Path $venv "Scripts\python.exe") -m pip install -q -r (Join-Path $Dir "requirements.txt")

# --- first-time settings
$cfg = Join-Path $Dir "config.json"
if (-not (Test-Path $cfg)) {
  $movies = Read-Host "Where are your movies? (you can add more folders later in config.json) [D:\Movies]"
  if (-not $movies) { $movies = "D:\Movies" }
  @{ movie_folders = @($movies.Trim('"')) } | ConvertTo-Json | Set-Content -Encoding UTF8 $cfg
}
$key = (& (Join-Path $venv "Scripts\python.exe") (Join-Path $Dir "mc_agent.py") --show-key | Select-Object -Last 1).Trim()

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

$ip = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" } | Select-Object -First 1).IPAddress
Write-Host ""
Write-Host "  All set! In YT Buddy: ⚙ -> Media center, then enter:" -ForegroundColor Green
Write-Host "    Address:  http://${ip}:$Port"
Write-Host "    Key:      $key"
Write-Host ""
Write-Host "  Settings: $cfg   (movie folders, which window is which screen)"
Write-Host "  Log:      $Dir\agent.log"
