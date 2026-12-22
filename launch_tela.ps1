# Tela Generation Console launcher (v64)
# Finds the *actual* Tela server URL and verifies via /health that the
# responder is Tela itself (app id) before opening the browser.
# If another app occupies the preferred port (8766), it is never opened;
# Tela's fallback port (written by the server to tela_ui_runtime.json,
# or found by scanning the fallback range) is opened instead.
param(
  [string]$BaseDir = $PSScriptRoot,
  [string]$StartBat = "",
  [string]$HostName = "",
  [int]$PreferredPort = 0
)
$ErrorActionPreference = "Continue"
if (-not $StartBat) { $StartBat = Join-Path $BaseDir "start_tela_ui.bat" }
if (-not $HostName) {
  $HostName = if ($env:TELA_UI_HOST) { $env:TELA_UI_HOST } else { "127.0.0.1" }
}
if ($PreferredPort -le 0) {
  $PreferredPort = if ($env:TELA_UI_PORT) { [int]$env:TELA_UI_PORT } else { 8766 }
}
$AppId = "tela-generation-console"

function Test-TcpOpen([string]$HostName, [int]$Port) {
  # Fast pre-check so scanning the fallback range stays quick even when
  # closed ports would otherwise stall on HTTP timeouts.
  $client = New-Object System.Net.Sockets.TcpClient
  try {
    $iar = $client.BeginConnect($HostName, $Port, $null, $null)
    if (-not $iar.AsyncWaitHandle.WaitOne(200)) { return $false }
    $client.EndConnect($iar); return $true
  } catch { return $false } finally { $client.Close() }
}

function Test-TelaHealth([string]$Url) {
  # Returns $true only if $Url/health answers as Tela itself.
  $uri = [Uri]$Url
  if (-not (Test-TcpOpen $uri.Host $uri.Port)) { return $false }
  try {
    $h = Invoke-RestMethod -Uri ($Url.TrimEnd('/') + "/health") -TimeoutSec 2
  } catch { return $false }
  if ($h.app -eq $AppId) { return $true }
  # Older Tela versions have no app id; accept their health shape.
  if ($h.ok -eq $true -and $h.boot_id -and $null -ne $h.mock) { return $true }
  return $false
}

function Find-TelaUrl([switch]$Quick) {
  # 1) Runtime file written by the server with its actual bind/port.
  $runtime = Join-Path $BaseDir "tela_ui_runtime.json"
  if (Test-Path $runtime) {
    try {
      $r = Get-Content $runtime -Raw | ConvertFrom-Json
      if ($r.app -eq $AppId -and $r.port) {
        foreach ($h in @($HostName, $r.bind, "127.0.0.1") | Select-Object -Unique) {
          if (-not $h -or $h -eq "0.0.0.0") { continue }
          $url = "http://${h}:$($r.port)/"
          if (Test-TelaHealth $url) { return $url }
        }
      }
    } catch {}
  }
  # 2) Scan the preferred port and the server's fallback range.
  #    Quick mode (waiting for a just-started server) checks only the
  #    preferred port; the runtime file above carries the fallback port.
  $ports = if ($Quick) { @($PreferredPort) } else { $PreferredPort..($PreferredPort + 20) }
  foreach ($port in $ports) {
    $url = "http://${HostName}:${port}/"
    if (Test-TelaHealth $url) { return $url }
  }
  return $null
}

$url = Find-TelaUrl
if (-not $url) {
  Write-Host "Tela Generation Console server is not running. Starting it..."
  Start-Process -FilePath "cmd.exe" -ArgumentList "/c", "`"$StartBat`"" -WindowStyle Minimized
  for ($i = 0; $i -lt 60 -and -not $url; $i++) {
    Start-Sleep -Seconds 1
    $url = Find-TelaUrl -Quick
  }
}
if (-not $url) {
  Write-Host ""
  Write-Host "Tela Generation Console did not start within 60 seconds."
  Write-Host "Check server.err.log in $BaseDir"
  if ($env:TELA_UI_NO_PAUSE -ne "1") { Pause }
  exit 1
}
Write-Host "Opening $url"
if ($env:TELA_UI_NO_BROWSER -ne "1") { Start-Process $url }
exit 0
