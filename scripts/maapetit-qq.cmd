@echo off
setlocal
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

for %%I in ("%~dp0..") do set "MAAPETIT_ROOT=%%~fI"

if "%~1"=="" (
    set "QQ_ARGS=qq serve"
) else (
    set "QQ_ARGS=qq %*"
)

if exist "%MAAPETIT_ROOT%\python\python.exe" (
    set "PYTHONPATH=%MAAPETIT_ROOT%\src;%PYTHONPATH%"
    "%MAAPETIT_ROOT%\python\python.exe" -u -c "import os,sys; sys.path.insert(0, os.path.join(os.environ['MAAPETIT_ROOT'], 'src')); from maapetit.cli.main import main; raise SystemExit(main())" %QQ_ARGS%
    exit /b %ERRORLEVEL%
)

if exist "%MAAPETIT_ROOT%\.venv\Scripts\python.exe" (
    set "PYTHONPATH=%MAAPETIT_ROOT%\src;%PYTHONPATH%"
    "%MAAPETIT_ROOT%\.venv\Scripts\python.exe" -u -m maapetit.cli %QQ_ARGS%
    exit /b %ERRORLEVEL%
)

where uv >nul 2>nul
if %ERRORLEVEL%==0 (
    uv run --project "%MAAPETIT_ROOT%" maapetit-cli %QQ_ARGS%
    exit /b %ERRORLEVEL%
)

set "PYTHONPATH=%MAAPETIT_ROOT%\src;%PYTHONPATH%"
python -u -m maapetit.cli %QQ_ARGS%
exit /b %ERRORLEVEL%
