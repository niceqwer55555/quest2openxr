@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul
cd /d "%~dp0"

REM ============================================================
REM  Quest -> Huawei VR (HVR SDK OpenXR) offline converter
REM  overport 3.3.0  +  HVR SDK loader / LibUpdateClient bridge
REM ============================================================

set "ROOT=%~dp0"
set "PY="
for %%P in (python.exe) do set "PY=%%~$PATH:P"
if not defined PY (
    echo [ERROR] Python 3.10+ not found in PATH.
    pause
    exit /b 1
)

if "%~1"=="" (
    echo Usage: drag a Quest .apk onto this .bat file, or run:
    echo   convert_offline_hvr.bat "path\to\game.apk"
    echo.
    echo Output: ^<game^>.hvr.apk next to the input APK.
    pause
    exit /b 1
)

set "INPUT=%~1"
set "ORIG_DIR=%~dp1"
if not exist "%INPUT%" (
    echo [ERROR] Input APK not found: %INPUT%
    pause
    exit /b 1
)

REM 纯 ASCII 暂存路径，规避 Java CLI 中文路径编码问题
set "STAGE=%TEMP%\q2xr_hvr_stage"
if exist "%STAGE%" rmdir /s /q "%STAGE%"
mkdir "%STAGE%" || exit /b 1
copy /y "%INPUT%" "%STAGE%\game.apk" >nul || exit /b 1

set "QUEST2OPENXR_CACHE=%ROOT%offline_cache"
"%PY%" "%ROOT%oneclick.py" --input "%STAGE%\game.apk" --target hvr --output "%ORIG_DIR%%~n1.hvr.apk"
if errorlevel 1 (
    echo [ERROR] Huawei VR conversion failed.
    pause
    exit /b 1
)

echo.
echo [DONE] Output: %ORIG_DIR%%~n1.hvr.apk
echo Next: python deploy_hvr.py --apk "%ORIG_DIR%%~n1.hvr.apk" --obb ^<obb^>
pause
