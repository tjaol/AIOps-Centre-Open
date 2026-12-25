@echo off
rem Automatic upgrade after a merge (ADR-186): see scripts\auto-upgrade.ps1
rem   自动升级.cmd              install (checks every 10 minutes in the background)
rem   自动升级.cmd -Log         show the log
rem   自动升级.cmd -Uninstall   remove
chcp 65001 >nul
if "%~1"=="" (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\auto-upgrade.ps1" -Install
) else (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\auto-upgrade.ps1" %*
)
pause
