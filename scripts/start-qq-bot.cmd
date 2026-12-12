@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul 2>&1

for %%I in ("%~dp0..") do set "ROOT=%%~fI"
set "NO_PAUSE=0"
set "SKIP_APP=0"
for %%A in (%*) do (
    if /i "%%~A"=="--no-pause" set "NO_PAUSE=1"
    if /i "%%~A"=="--no-app" set "SKIP_APP=1"
)

if not defined MAAPETIT_NAPCAT_DIR (
    if exist "%ROOT%\..\NapCat\napcat.bat" (
        for %%I in ("%ROOT%\..\NapCat") do set "MAAPETIT_NAPCAT_DIR=%%~fI"
    ) else if exist "%ROOT%\NapCat\napcat.bat" (
        for %%I in ("%ROOT%\NapCat") do set "MAAPETIT_NAPCAT_DIR=%%~fI"
    )
)

if not defined MAAPETIT_APP_EXE (
    if exist "%ROOT%\..\MaaPetit-App\MaaPetit.exe" (
        for %%I in ("%ROOT%\..\MaaPetit-App\MaaPetit.exe") do set "MAAPETIT_APP_EXE=%%~fI"
    ) else if exist "%ROOT%\MaaPetit.exe" (
        for %%I in ("%ROOT%\MaaPetit.exe") do set "MAAPETIT_APP_EXE=%%~fI"
    )
)

echo ==================================================
echo   MaaPetit QQ Bot 一键启动
echo   工作目录: %ROOT%
echo ==================================================

if "%SKIP_APP%"=="0" (
    tasklist /fi "imagename eq MaaPetit.exe" 2>nul | find /i "MaaPetit.exe" >nul
    if errorlevel 1 (
        if defined MAAPETIT_APP_EXE if exist "!MAAPETIT_APP_EXE!" (
            echo [1/3] 启动 MaaPetit 桌面客户端...
            start "" "!MAAPETIT_APP_EXE!"
        ) else (
            echo [1/3] 未发现 MaaPetit.exe，跳过客户端启动（可设置 MAAPETIT_APP_EXE）
        )
    ) else (
        echo [1/3] MaaPetit 客户端已在运行，跳过
    )
) else (
    echo [1/3] 已指定 --no-app，跳过客户端启动
)

set "NAPCAT_UP=0"
netstat -ano -p tcp 2>nul | findstr /r /c:":3001 .*LISTENING" >nul && set "NAPCAT_UP=1"
netstat -ano -p tcp 2>nul | findstr /r /c:":6099 .*LISTENING" >nul && set "NAPCAT_UP=1"
if "!NAPCAT_UP!"=="1" (
    echo [2/3] NapCat.Shell 已在运行，跳过
) else if defined MAAPETIT_NAPCAT_DIR if exist "!MAAPETIT_NAPCAT_DIR!\napcat.bat" (
    echo [2/3] 后台启动 NapCat.Shell（!MAAPETIT_NAPCAT_DIR!）...
    start "MaaPetit-NapCat" /min /d "!MAAPETIT_NAPCAT_DIR!" cmd /c "napcat.bat"
    timeout /t 2 /nobreak >nul
) else (
    echo [2/3] 未找到 NapCat 目录，跳过（可设置 MAAPETIT_NAPCAT_DIR 指向含 napcat.bat 的目录）
)

netstat -ano -p tcp 2>nul | findstr /r /c:":18080 .*LISTENING" >nul
if errorlevel 1 (
    echo [3/3] 后台启动 MaaPetit QQ 机器人服务...
    start "MaaPetit-QQ-Bot" /min /d "%ROOT%" cmd /c "scripts\maapetit-qq.cmd serve"
    timeout /t 2 /nobreak >nul
) else (
    echo [3/3] MaaPetit QQ 机器人服务已在运行，跳过
)

echo.
echo 已完成启动检查：
echo   - NapCat WebUI : http://127.0.0.1:6099/webui
echo   - OneBot WS    : ws://127.0.0.1:3001
echo   - QQ Webhook   : http://127.0.0.1:18080/health
echo   - 停止服务请运行: scripts\stop-qq-bot.cmd
echo.
if "%NO_PAUSE%"=="0" pause
exit /b 0
