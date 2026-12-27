@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul
cd /d "%~dp0"

set "ROOT=%~dp0"
set "JAVA=%ROOT%tools\jdk17\bin\java.exe"
set "CACHE=%ROOT%offline_cache"
set "RUNTIME=%ROOT%assets\libraries-3.3.0.zip"
set "CLI_JAR=%ROOT%assets\overportcli-1.2.3-all.jar"

echo ============================================================
echo   Quest2OpenXR + CV10 OpenXR - Offline Converter
echo   overport 3.3.0 + OpenXR queries fix (guide section 2)
echo ============================================================
echo.

if not exist "%JAVA%" (
    echo [ERROR] Java not found: %JAVA%
    pause
    exit /b 1
)
for %%F in ("%CLI_JAR%" "%RUNTIME%" "%ROOT%cv10_patch.py" "%ROOT%quest2openxr.py" "%ROOT%tools\android\apktool.jar" "%ROOT%tools\android\apksigner.jar" "%ROOT%tools\android\zipalign.exe" "%ROOT%tools\android\debug.keystore") do (
    if not exist %%~F (
        echo [ERROR] Missing bundled file: %%~F
        pause
        exit /b 1
    )
)

set "PY="
for %%P in (python.exe) do set "PY=%%~$PATH:P"
if not defined PY (
    echo [ERROR] Python 3.10+ not found in PATH.
    pause
    exit /b 1
)

if "%~1"=="" (
    echo Usage: drag a Quest .apk onto this .bat file, or run:
    echo   convert_offline.bat "path\to\game.apk"
    echo.
    echo Bundled: Java 17 + overport CLI 1.2.3 + OpenXR runtime 3.3.0
    echo          + apktool / zipalign / apksigner / debug.keystore
    echo No internet connection required.
    echo.
    echo Output: ^<game^>.openxr.apk next to the input APK.
    pause
    exit /b 1
)

set "INPUT=%~1"
set "ORIG_NAME=%~nx1"
set "ORIG_DIR=%~dp1"
if not exist "%INPUT%" (
    echo [ERROR] Input APK not found: %INPUT%
    pause
    exit /b 1
)

REM Pure-ASCII staging path avoids Java CLI encoding issues with CJK paths.
set "STAGE=%TEMP%\q2xr_stage"
if exist "%STAGE%" rmdir /s /q "%STAGE%"
mkdir "%STAGE%" || exit /b 1
copy /y "%INPUT%" "%STAGE%\game.apk" >nul || exit /b 1

echo [INFO] Input : %ORIG_NAME%
echo [INFO] Stage : %STAGE%\game.apk
echo.

echo ---------- Step 1/2: overport OpenXR patch ----------
"%PY%" "%ROOT%quest2openxr.py" convert ^
    --input "%STAGE%\game.apk" ^
    --output "%STAGE%" ^
    --cache-dir "%CACHE%" ^
    --runtime-zip "%RUNTIME%" ^
    --java "%JAVA%" ^
    --version 3.3.0 ^
    --offline
if errorlevel 1 (
    echo [ERROR] overport conversion failed.
    pause
    exit /b 1
)

set "PATCHED=%STAGE%\game.output.apk"
if not exist "!PATCHED!" set "PATCHED=%STAGE%\game.openxr.apk"
if not exist "!PATCHED!" (
    echo [ERROR] overport produced no APK.
    pause
    exit /b 1
)

echo.
echo ---------- Step 2/2: CV10 OpenXR queries + integrity + sign ----------
set "FINAL=%ORIG_DIR%%~n1.openxr.apk"
"%PY%" "%ROOT%cv10_patch.py" --input "!PATCHED!" --output "!FINAL!"
if errorlevel 1 (
    echo [ERROR] CV10 queries patch failed.
    pause
    exit /b 1
)

echo.
echo ============================================================
echo [DONE] Output: !FINAL!
echo.
echo Next steps for CV10 / Monado (see quest-to-openxr-porting-guide.md):
echo   1. Push OBB:  /sdcard/Android/obb/^<pkg^>/main.^<ver^>.^<pkg^>.obb
echo   2. adb uninstall ^<pkg^> ^&^& adb install -r "!FINAL!"
echo   3. adb shell am force-stop org.cv10.pocketxr
echo   4. Run deploy_cv10.bat ^<pkg^> [OBB path] for one-shot deploy + verify
echo ============================================================
pause
