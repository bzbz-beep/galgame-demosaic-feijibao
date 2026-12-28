@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo [1/3] 安装构建依赖（需要 Python 3.9+ 且包含 pip）...
python -m pip install -r requirements.txt
if errorlevel 1 goto :err

echo [2/3] 用 PyInstaller 打包单文件 exe...
pyinstaller --noconfirm --clean --onefile --console --name galgame-demosaic --icon app.ico --paths . --add-data "app.ico;." --collect-all UnityPy --collect-all lz4 --collect-all brotli --collect-all etcpak --collect-all texture2ddecoder --collect-all astc_encoder --collect-all fmod_toolkit --hidden-import _brotli --exclude-module PySide6.QtWebEngineCore --exclude-module PySide6.QtWebEngineWidgets --exclude-module PySide6.QtQml --exclude-module PySide6.QtQuick --exclude-module PySide6.Qt3DCore --exclude-module PySide6.QtMultimedia --exclude-module PySide6.QtPdf launcher.py
if errorlevel 1 goto :err

echo [3/3] 完成，输出在 dist\galgame-demosaic.exe
pause
exit /b 0

:err
echo 构建失败，请查看上面的报错信息。
pause
exit /b 1