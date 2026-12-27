$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$backendRoot = Join-Path $projectRoot 'backend'
$frontendRoot = Join-Path $projectRoot 'frontend'
$runtimeRoot = Join-Path $projectRoot 'runtime'
$pythonPath = Join-Path $backendRoot '.conda-env/python.exe'
$vitePath = Join-Path $frontendRoot 'node_modules/vite/bin/vite.js'
if (-not (Test-Path -LiteralPath $pythonPath) -or -not (Test-Path -LiteralPath (Join-Path $frontendRoot 'node_modules'))) {
  throw '请先运行 .\setup.ps1 安装新项目环境。'
}
New-Item -ItemType Directory -Force -Path $runtimeRoot | Out-Null
$backend = Start-Process -FilePath $pythonPath -ArgumentList @('manage.py','runserver','127.0.0.1:8185','--noreload') -WorkingDirectory $backendRoot -WindowStyle Hidden -RedirectStandardOutput (Join-Path $runtimeRoot 'backend.out.log') -RedirectStandardError (Join-Path $runtimeRoot 'backend.err.log') -PassThru
$frontend = Start-Process -FilePath 'node.exe' -ArgumentList @($vitePath,'--host','127.0.0.1','--port','5185','--strictPort') -WorkingDirectory $frontendRoot -WindowStyle Hidden -RedirectStandardOutput (Join-Path $runtimeRoot 'frontend.out.log') -RedirectStandardError (Join-Path $runtimeRoot 'frontend.err.log') -PassThru
$worker = Start-Process -FilePath $pythonPath -ArgumentList @('manage.py','knowledge_worker') -WorkingDirectory $backendRoot -WindowStyle Hidden -RedirectStandardOutput (Join-Path $runtimeRoot 'worker.out.log') -RedirectStandardError (Join-Path $runtimeRoot 'worker.err.log') -PassThru
@{ backend = $backend.Id; frontend = $frontend.Id; worker = $worker.Id } | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $runtimeRoot 'processes.json') -Encoding utf8
for ($attempt = 0; $attempt -lt 20; $attempt++) {
  try {
    $response = Invoke-WebRequest -Uri 'http://127.0.0.1:8185/api/health/' -UseBasicParsing -TimeoutSec 2
    if ($response.StatusCode -eq 200) { break }
  } catch { Start-Sleep -Milliseconds 500 }
}
if (-not $response -or $response.StatusCode -ne 200) { throw '后端启动失败，请查看 runtime/backend.err.log。' }
$response = $null
for ($attempt = 0; $attempt -lt 20; $attempt++) {
  try {
    $response = Invoke-WebRequest -Uri 'http://127.0.0.1:5185/' -UseBasicParsing -TimeoutSec 2
    if ($response.StatusCode -eq 200) { break }
  } catch { Start-Sleep -Milliseconds 500 }
}
if (-not $response -or $response.StatusCode -ne 200) { throw '前端启动失败，请查看 runtime/frontend.err.log。' }
Write-Host '花园街区已启动：http://127.0.0.1:5185/'
