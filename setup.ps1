$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$backendRoot = Join-Path $projectRoot 'backend'
$frontendRoot = Join-Path $projectRoot 'frontend'
$envPython = Join-Path $backendRoot '.conda-env/python.exe'
$condaPython = if ($env:CONDA_BASE_PYTHON) { $env:CONDA_BASE_PYTHON } else { 'D:\Anaconda\python.exe' }
if (-not (Test-Path -LiteralPath $envPython)) {
  if (-not (Test-Path -LiteralPath $condaPython)) { throw '未找到 Conda Python。请设置 CONDA_BASE_PYTHON 后重试。' }
  & $condaPython -m conda create --prefix (Join-Path $backendRoot '.conda-env') -y python=3.11 gdal pip
  if ($LASTEXITCODE -ne 0) { throw '创建专用 Conda 环境失败' }
}
& $envPython -c 'import django,dotenv,requests,PIL,jsonschema,filelock,networkx,pypdf;from osgeo import gdal'
if ($LASTEXITCODE -ne 0) {
  & $envPython -m pip install -r (Join-Path $backendRoot 'requirements.txt')
  if ($LASTEXITCODE -ne 0) { throw '安装 Python 依赖失败' }
}
Push-Location $frontendRoot
try {
  npm.cmd ci --no-audit --no-fund
  if ($LASTEXITCODE -ne 0) { throw '安装前端依赖失败' }
} finally { Pop-Location }
Write-Host '花园街区依赖安装完成。'
