@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ============================================
echo  Quest2OpenXR - Windows EXE 一键打包
echo ============================================

where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 未找到 Python，请先安装 Python 3.10+ 并勾选 Add to PATH
    pause
    exit /b 1
)

python -c "import requests, PyInstaller" >nul 2>nul
if errorlevel 1 (
    echo [准备] 安装依赖 requests 与 pyinstaller ...
    python -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [错误] 依赖安装失败
        pause
        exit /b 1
    )
)

echo [提示] 默认内嵌 overport CLI；追加 --with-runtime 可内嵌运行时实现完全离线
python build_exe.py %*
if errorlevel 1 (
    echo [错误] 打包失败
    pause
    exit /b 1
)

echo.
echo [完成] 可执行文件位于 dist\Quest2OpenXR.exe
pause
