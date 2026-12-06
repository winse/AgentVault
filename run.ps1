$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
Write-Host "正在启动 AgentVault 本地控制台..." -ForegroundColor Cyan
python -m agentvault serve --open
