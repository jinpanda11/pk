@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动 AutoCoverMaster...
python "启动.py"
if errorlevel 1 pause
