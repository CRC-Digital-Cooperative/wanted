# Build the Windows app and check that it starts. Run from the repo root on Windows:
#   pwsh packaging/build_windows.ps1 -Version v2026.12.06
# Needs Python 3.12 with pyinstaller and tzdata installed (pip install pyinstaller tzdata).
# Output: dist/Wanted-Windows.zip (fixed name, so crcdigital.me can link to releases/latest/download/Wanted-Windows.zip) (unzip anywhere, double-click Wanted.exe).
param([string]$Version = "dev")
$ErrorActionPreference = "Stop"

python packaging/make_icon.py packaging/wanted.ico
python -m PyInstaller packaging/wanted.spec --noconfirm --clean
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }
Copy-Item packaging/README-Windows.txt dist/Wanted/README.txt

# Smoke test: start it in a throwaway folder, load the page, restart it from
# Settings the way a user would, and load the page again.
$tmp_root = if ($env:RUNNER_TEMP) { $env:RUNNER_TEMP } else { $env:TEMP }
$home_dir = Join-Path $tmp_root "wanted-smoke"
Remove-Item -Recurse -Force $home_dir -ErrorAction SilentlyContinue
New-Item -ItemType Directory $home_dir | Out-Null
$env:WANTED_HOME = $home_dir
$env:WANTED_NO_BROWSER = "1"
$port = 8791
$proc = Start-Process -FilePath "dist/Wanted/Wanted.exe" -ArgumentList "--port", "$port" -PassThru `
  -RedirectStandardOutput "$home_dir/out.log" -RedirectStandardError "$home_dir/err.log"

function Wait-Page([string]$what) {
  for ($i = 0; $i -lt 60; $i++) {
    try {
      $r = Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:$port/" -TimeoutSec 3
      if ($r.StatusCode -eq 200) { return $r.Content }
    } catch { Start-Sleep -Milliseconds 500 }
  }
  Get-Content "$home_dir/out.log", "$home_dir/err.log" -ErrorAction SilentlyContinue
  throw "Wanted.exe did not answer ($what)"
}

try {
  $page = Wait-Page "first start"
  if ($page -notmatch "close the Wanted window and open Wanted.exe again") { throw "Restart hint is not the Windows one" }
  if ($page -match "__RESTART_HOW__") { throw "Restart hint placeholder was not filled in" }

  $headers = @{ "Origin" = "http://127.0.0.1:$port"; "X-Requested-With" = "XMLHttpRequest" }
  $save = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:$port/api/settings/save/look" `
    -ContentType "application/json" -Headers $headers -Body '{"theme":"dark"}'
  if (-not $save.ok) { throw "Saving a setting failed" }
  if (-not (Test-Path "$home_dir/config.ini")) { throw "config.ini was not written next to the app home" }

  $r = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:$port/api/settings/restart" `
    -ContentType "application/json" -Headers $headers -Body '{}'
  if (-not $r.ok) { throw "Restart was refused" }
  Start-Sleep -Seconds 3
  Wait-Page "after restart" | Out-Null
  Write-Host "Smoke test passed: page loads, settings save, restart works."
} finally {
  # Stop only the copy this script built and started (and the one its restart launched), never
  # another Wanted.exe the same person is running from somewhere else.
  $smoke_exe = (Resolve-Path "dist/Wanted/Wanted.exe").Path
  Get-Process -Name Wanted -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -and ($_.Path -eq $smoke_exe) } |
    Stop-Process -Force
}

New-Item -ItemType Directory -Force dist | Out-Null
$zip = "dist/Wanted-Windows.zip"
Remove-Item $zip -ErrorAction SilentlyContinue
Compress-Archive -Path dist/Wanted -DestinationPath $zip
Write-Host "Built $zip"
