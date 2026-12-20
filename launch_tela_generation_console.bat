@echo off
chcp 65001 >nul
title Tela Generation Console
if exist "%~dp0config.bat" call "%~dp0config.bat"
if "%TELA_UI_PORT%"=="" set "TELA_UI_PORT=8766"
set "TELA_UI_URL=http://127.0.0.1:%TELA_UI_PORT%/"

powershell -NoProfile -Command "try { $r = Invoke-WebRequest -Uri '%TELA_UI_URL%' -UseBasicParsing -TimeoutSec 2; exit 0 } catch { exit 1 }"
if not errorlevel 1 goto open

echo Tela Generation Console server is not running. Starting it...
start "Tela Generation Console server" /min cmd /c "%~dp0start_tela_ui.bat"

set /a TRIES=0
:waitloop
set /a TRIES+=1
powershell -NoProfile -Command "Start-Sleep -Seconds 1; try { $r = Invoke-WebRequest -Uri '%TELA_UI_URL%' -UseBasicParsing -TimeoutSec 2; exit 0 } catch { exit 1 }"
if not errorlevel 1 goto open
if %TRIES% LSS 30 goto waitloop

echo.
echo Tela Generation Console did not start within 30 seconds.
echo Check server.err.log in this folder.
pause
exit /b 1

:open
echo Opening %TELA_UI_URL%
if not "%TELA_UI_NO_BROWSER%"=="1" start "" "%TELA_UI_URL%"
exit /b 0
