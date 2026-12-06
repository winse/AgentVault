@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在安装打包依赖 (zstandard, psutil, pyinstaller)...
python -m pip install --upgrade pip zstandard psutil pyinstaller
echo 正在构建单文件便携版 AgentVault.exe ...
pyinstaller --noconfirm --clean --onefile ^
  --name AgentVault ^
  --add-data "agentvault\web;agentvault\web" ^
  --collect-all zstandard ^
  --collect-all psutil ^
  agentvault_entry.py
echo 构建完成！产物位于 dist\AgentVault.exe
pause
