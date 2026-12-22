@echo off
chcp 65001 >nul
title Tela Generation Console
if exist "%~dp0config.bat" call "%~dp0config.bat"
rem The PowerShell launcher finds Tela's actual URL (runtime file +
rem fallback-port scan), verifies /health identifies as Tela itself,
rem and only then opens the browser. Another app on 8766 is never opened.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0launch_tela.ps1" -BaseDir "%~dp0" -StartBat "%~dp0start_tela_ui.bat"
exit /b %ERRORLEVEL%
