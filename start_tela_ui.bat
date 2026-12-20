@echo off
cd /d %~dp0
if exist "%~dp0config.bat" call "%~dp0config.bat"
where py >nul 2>nul
if not errorlevel 1 (
  py -3 "%~dp0tela_ui_server.py" >> "%~dp0server.log" 2>> "%~dp0server.err.log"
) else (
  python "%~dp0tela_ui_server.py" >> "%~dp0server.log" 2>> "%~dp0server.err.log"
)
