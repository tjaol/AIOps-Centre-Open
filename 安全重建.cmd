@echo off
rem Safe rebuild (ADR-206): see scripts\safe-rebuild.ps1
rem   pulls the latest code from GitHub (ADR-237), waits until nothing is running, backs up, builds new images
rem   while the old ones serve, switches, checks, and goes back to the previous version when the check fails.
rem   安全重建.cmd                    wait up to 60 minutes for a quiet moment
rem   安全重建.cmd -WaitMinutes 180   wait up to 3 hours
rem   安全重建.cmd -NoPull            rebuild the code that is on this computer, without pulling
chcp 65001 >nul
rem The pull can replace this very file while it runs, and cmd reads a batch file line by line as it goes.
rem A block in parentheses is read whole before it starts, and exit /b leaves without reading the file again.
(
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\safe-rebuild.ps1" %*
  pause
  exit /b
)
