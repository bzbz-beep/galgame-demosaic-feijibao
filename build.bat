@echo off
chcp 65001 >nul
setlocal
python -m pip install -r requirements.txt
if errorlevel 1 exit /b 1
python -m PyInstaller --noconfirm --clean galgame-demosaic.spec
if errorlevel 1 exit /b 1
echo ????: dist\galgame-demosaic.exe
