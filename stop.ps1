$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$processFile = Join-Path $projectRoot 'runtime/processes.json'
if (-not (Test-Path -LiteralPath $processFile)) { return }
$ids = Get-Content -LiteralPath $processFile -Raw | ConvertFrom-Json
foreach ($processId in @($ids.backend, $ids.frontend, $ids.worker)) {
  if (-not $processId) { continue }
  Get-Process -Id $processId -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
}
Remove-Item -LiteralPath $processFile -ErrorAction SilentlyContinue
Write-Host '花园街区已停止。'
