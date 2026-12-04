@echo off
setlocal
cd /d "%~dp0"
set "COSERVE_NODE_DIR=%~dp0apps\desktop\.desktop-build\local-tools\node-v24.21.0-win-x64"
if not exist "%COSERVE_NODE_DIR%\node.exe" (
    echo The CoServe Node.js runtime is missing.
    pause
    exit /b 1
)
set "PATH=%COSERVE_NODE_DIR%;%PATH%"

curl.exe --fail --silent --max-time 2 http://127.0.0.1:4317/api/dsh/projects >nul 2>&1
if not errorlevel 1 goto desktop

start "CoServe CAStudio" /min /d "%~dp0castudio" "%ComSpec%" /d /k npm.cmd run dev
set "COSERVE_CAD_WAIT=30"

:waitForCad
curl.exe --fail --silent --max-time 2 http://127.0.0.1:4317/api/dsh/projects >nul 2>&1
if not errorlevel 1 goto desktop
set /a COSERVE_CAD_WAIT-=1 >nul
if %COSERVE_CAD_WAIT% LEQ 0 (
    echo CAStudio did not start. Check the CoServe CAStudio window for details.
    pause
    exit /b 1
)
timeout.exe /t 1 /nobreak >nul
goto waitForCad

:desktop
set "DSH_DESKTOP_OPEN_DEVTOOLS=0"
"%COSERVE_NODE_DIR%\node.exe" "%~dp0node_modules\pnpm\bin\pnpm.mjs" run start:desktop
set "COSERVE_EXIT=%errorlevel%"
if not "%COSERVE_EXIT%"=="0" pause
exit /b %COSERVE_EXIT%
