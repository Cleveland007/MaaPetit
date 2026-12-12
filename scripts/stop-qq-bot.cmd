@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul 2>&1

for %%I in ("%~dp0..") do set "ROOT=%%~fI"
set "NO_PAUSE=0"
for %%A in (%*) do (
    if /i "%%~A"=="--no-pause" set "NO_PAUSE=1"
)

if not defined MAAPETIT_NAPCAT_DIR (
    if exist "%ROOT%\..\NapCat\napcat.bat" (
        for %%I in ("%ROOT%\..\NapCat") do set "MAAPETIT_NAPCAT_DIR=%%~fI"
    ) else if exist "%ROOT%\NapCat\napcat.bat" (
        for %%I in ("%ROOT%\NapCat") do set "MAAPETIT_NAPCAT_DIR=%%~fI"
    )
)

echo ==================================================
echo   MaaPetit QQ Bot 一键停止
echo ==================================================

powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'SilentlyContinue';" ^
  "$napcat = if ($env:MAAPETIT_NAPCAT_DIR) { [System.IO.Path]::GetFullPath($env:MAAPETIT_NAPCAT_DIR) } else { '' };" ^
  "$stopped = @();" ^
  "$procs = Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID };" ^
  "foreach ($p in $procs) {" ^
  "  $cl = [string]$p.CommandLine;" ^
  "  $exe = [string]$p.ExecutablePath;" ^
  "  $isBot = ($cl -match 'maapetit\.cli' -and $cl -match '\bqq\b' -and $cl -match '\bserve\b') -or ($cl -match 'maapetit-qq\.cmd.*serve');" ^
  "  $isNap = ($napcat -and (($exe -and $exe.StartsWith($napcat, [System.StringComparison]::OrdinalIgnoreCase)) -or ($cl -and $cl.IndexOf($napcat, [System.StringComparison]::OrdinalIgnoreCase) -ge 0))) -or ($cl -match 'napcat\.bat');" ^
  "  if ($isBot -or $isNap) {" ^
  "    Stop-Process -Id $p.ProcessId -Force;" ^
  "    $stopped += ('PID ' + $p.ProcessId + ' (' + $p.Name + ')');" ^
  "  }" ^
  "}" ^
  "if ($stopped.Count -gt 0) { Write-Host ('已停止: ' + ($stopped -join ', ')) } else { Write-Host '未发现运行中的 QQ 机器人或 NapCat 进程。' }"

echo （注：不会关闭《星布谷地》游戏与 MaaPetit 桌面客户端）
echo.
if "%NO_PAUSE%"=="0" pause
exit /b 0
