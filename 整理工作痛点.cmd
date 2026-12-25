@echo off
rem Work brief (ADR-152): reads only your own words in local Codex / Claude Code chats, on this PC. See scripts\work-brief.py
chcp 65001 >nul
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 "%~dp0scripts\work-brief.py" %*
) else (
  python "%~dp0scripts\work-brief.py" %*
)
pause
