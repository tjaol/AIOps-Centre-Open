@echo off
rem Phone access (ADR-145): see scripts\phone-access.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\phone-access.ps1" off
pause
