@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动 AgentVault 本地控制台...
python -m agentvault serve --open
pause
