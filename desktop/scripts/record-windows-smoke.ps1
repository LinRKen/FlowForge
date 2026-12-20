param(
  [Parameter(Mandatory=$true)][ValidatePattern('^[0-9a-f]{40}$')][string]$StableCommit,
  [Parameter(Mandatory=$true)][ValidatePattern('^[0-9a-f]{40}$')][string]$BetaCommit,
  [Parameter(Mandatory=$true)][string]$EvidencePath
)
$ErrorActionPreference = 'Stop'
if (Test-Path -LiteralPath $EvidencePath) { throw 'Choose a new evidence file.' }
$channels = [ordered]@{ stable = 8765; beta = 8766 }
$names = @{ stable = 'FlowForge'; beta = 'FlowForge Beta' }
function Read-Meta($channel) {
  Invoke-RestMethod "http://127.0.0.1:$($channels[$channel])/api/meta" -TimeoutSec 3
}
function Require-Meta($channel) {
  $meta = Read-Meta $channel
  if ($meta.channel -ne $channel -or $meta.web.port -ne $channels[$channel] -or
      !$meta.repository_root -or !$meta.state_db_path -or !$meta.runtime.boot_id -or
      $meta.runtime.active_tasks -ne 0) { throw "$channel is not an idle EA backend on its own port." }
  return $meta
}
function Confirm-Action([string]$prompt) {
  if ((Read-Host "$prompt Type OK when complete") -cne 'OK') { throw 'Smoke test interrupted.' }
}

$report = [ordered]@{ platform = 'windows'; commits = @{ stable = $StableCommit; beta = $BetaCommit }; channels = [ordered]@{} }
foreach ($channel in $channels.Keys) {
  $meta = Require-Meta $channel
  $name = $names[$channel]
  $exe = Join-Path $env:LOCALAPPDATA "Programs\$name\$name.exe"
  $version = (Get-Item -LiteralPath $exe).VersionInfo.ProductVersion
  if ($version -ne $meta.version) { throw "$name version does not match its backend." }
  $report.channels[$channel] = [ordered]@{
    version = $version; port = $channels[$channel]; repository = $meta.repository_root; data = $meta.state_db_path
  }
}
if ($report.channels.stable.version -notmatch '^0[.][0-9]+[.][0-9]+$') { throw 'Smoke gate requires a final Stable VERSION.' }
if ($report.channels.stable.data -eq $report.channels.beta.data -or
    $report.channels.stable.repository -eq $report.channels.beta.repository) { throw 'Instance paths are not isolated.' }
Confirm-Action 'Open both desktops. Confirm each shows the console and Settings reports its own port: Stable 8765, Beta 8766.'
foreach ($channel in $channels.Keys) {
  $peer = if ($channel -eq 'stable') { 'beta' } else { 'stable' }
  $otherBoot = (Require-Meta $peer).runtime.boot_id
  $first = (Require-Meta $channel).runtime.boot_id
  Confirm-Action "Restart $channel from its tray and wait for the console to reconnect."
  $restart = (Require-Meta $channel).runtime.boot_id
  if ($restart -eq $first -or (Require-Meta $peer).runtime.boot_id -ne $otherBoot) { throw "Restart isolation failed for $channel." }
  Confirm-Action "Stop $channel from its tray. Leave the other app open."
  $offline = $false
  try { $null = Read-Meta $channel } catch { $offline = $true }
  if (!$offline -or (Require-Meta $peer).runtime.boot_id -ne $otherBoot) { throw "Stop isolation failed for $channel." }
  Confirm-Action "Quit and reopen the $channel desktop app. Wait for its console."
  $start = (Require-Meta $channel).runtime.boot_id
  if ($start -eq $first -or $start -eq $restart -or (Require-Meta $peer).runtime.boot_id -ne $otherBoot) { throw "Start isolation failed for $channel." }
  $entry = $report.channels[$channel]
  $entry['initial_boot'] = $first
  $entry['restart_boot'] = $restart
  $entry['start_boot'] = $start
  $entry['peer_boot_unchanged'] = $otherBoot
  $entry['stopped'] = $true
}
[IO.File]::WriteAllText([IO.Path]::GetFullPath($EvidencePath), ($report | ConvertTo-Json -Depth 6), (New-Object System.Text.UTF8Encoding($false)))
Write-Output "Windows Stable + Beta smoke evidence saved: $EvidencePath"
