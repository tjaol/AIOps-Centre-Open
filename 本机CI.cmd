@echo off
rem Local CI agent (ADR-154/161/174): runs project CI in WSL as your normal user. See scripts\ci-agent.py
rem   本机CI.cmd                  start it in the background (no window) and at every Windows logon
rem   本机CI.cmd --log            show the background agent's log (live); close the window to stop watching
rem   本机CI.cmd --stop           stop the background agent
rem   本机CI.cmd --foreground     run in this window, as before ADR-174
rem   本机CI.cmd --check          only check the connection and tools
rem   本机CI.cmd --no-autostart   stop starting by itself at logon
chcp 65001 >nul
setlocal
set "STARTUP_DIR=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
set "STARTUP=%STARTUP_DIR%\AIOps-local-CI.vbs"
set "DATA=%LOCALAPPDATA%\AIOps"
set "LOG=%DATA%\local-ci.log"
set "LOCK=%DATA%\local-ci.lock"
set "STOPFLAG=%DATA%\local-ci.stop"
set "HIDDEN=%DATA%\local-ci-hidden.vbs"
if not exist "%DATA%" mkdir "%DATA%"
rem Before ADR-174 the logon entry was a .cmd that opened a minimized window: replace it.
if exist "%STARTUP_DIR%\AIOps-local-CI.cmd" del "%STARTUP_DIR%\AIOps-local-CI.cmd" >nul 2>nul
where wsl >nul 2>nul
if not %errorlevel%==0 (
  echo WSL not found. Install WSL2 Ubuntu first.
  pause
  exit /b 1
)
if /i "%~1"=="--run-hidden" goto run_hidden
if /i "%~1"=="--check" goto check
if /i "%~1"=="--log" goto showlog
if /i "%~1"=="--stop" goto stop
if /i "%~1"=="--no-autostart" goto no_autostart
if /i "%~1"=="--foreground" goto foreground

rem ---- default: start in the background ----
call :deps
call :make_hidden
if not exist "%STARTUP%" (
  copy /y "%HIDDEN%" "%STARTUP%" >nul
  echo 已设为开机自启：每次登录 Windows 都在后台启动本机 CI，不开窗口。不要的话运行：本机CI.cmd --no-autostart
)
call :is_running
if "%RUNNING%"=="1" (
  echo 本机 CI 已经在后台运行。
) else (
  del "%STOPFLAG%" >nul 2>nul
  wscript //nologo "%HIDDEN%"
  echo 本机 CI 已在后台启动，不占窗口。
)
echo   看日志：本机CI.cmd --log     停止：本机CI.cmd --stop
echo   日志文件：%LOG%
timeout /t 8 >nul
exit /b 0

:run_hidden
rem Started by the .vbs with no window. One loop per Windows user: the open handle 9 on the lock file is the lock.
del "%STOPFLAG%" >nul 2>nul
2>nul (
  9>"%LOCK%" (
    call :loop
  )
)
exit /b 0

:loop
rem Wait between restarts: 30 s; an agent that stopped within a minute again and again (WSL not running,
rem Windows shutting down) waits 60, 120, 240, then 300 s. ping, not timeout: timeout gives up at once when
rem the hidden window has no usable console (Dec 11: dozens of restarts within one second).
set "FAST=0"
:loop_again
if exist "%LOG%" for %%A in ("%LOG%") do if %%~zA GTR 5000000 move /y "%LOG%" "%LOG%.old" >nul
>> "%LOG%" echo [%date% %time%] 本机 CI 代理启动（后台）
call :now
set "T0=%NOW%"
wsl --cd "%~dp0." -- env PYTHONUNBUFFERED=1 python3 scripts/ci-agent.py >> "%LOG%" 2>&1
set "RC=%errorlevel%"
if exist "%STOPFLAG%" (
  >> "%LOG%" echo [%date% %time%] 已按 --stop 停止
  exit /b 0
)
call :now
set /a "RAN=NOW-T0"
if %RAN% LSS 0 set /a "RAN+=86400"
if %RAN% LSS 60 (set /a "FAST+=1") else (set "FAST=0")
set "WAIT=30"
if %FAST% GEQ 2 set "WAIT=60"
if %FAST% GEQ 3 set "WAIT=120"
if %FAST% GEQ 4 set "WAIT=240"
if %FAST% GEQ 5 set "WAIT=300"
rem WSL or Docker Desktop restarting ends the agent: start it again after the wait.
>> "%LOG%" echo [%date% %time%] 本机 CI 代理停了，退出码 %RC%，跑了 %RAN% 秒，%WAIT% 秒后自动重启
call :sleep %WAIT%
if exist "%STOPFLAG%" exit /b 0
goto loop_again

:now
rem Seconds since midnight from %time% (" 5:03:00.39" or "05:03:00,39").
set "T=%time: =0%"
for /f "tokens=1-3 delims=:.," %%a in ("%T%") do set /a "NOW=((1%%a-100)*60+1%%b-100)*60+1%%c-100"
exit /b 0

:sleep
set /a "PINGS=%~1+1"
ping -n %PINGS% 127.0.0.1 >nul 2>nul
exit /b 0

:stop
> "%STOPFLAG%" echo stop
wsl -- pkill -f "scripts/ci-agent.py" >nul 2>nul
echo 已停止后台的本机 CI（重新双击 本机CI.cmd 再启动）。开机自启不变；不要自启运行：本机CI.cmd --no-autostart
timeout /t 5 >nul
exit /b 0

:showlog
if not exist "%LOG%" (
  echo 还没有日志：%LOG%
  pause
  exit /b 0
)
powershell -NoProfile -Command "Get-Content -LiteralPath $env:LOG -Encoding UTF8 -Tail 60 -Wait"
exit /b 0

:no_autostart
del "%STARTUP%" >nul 2>nul
echo 已取消开机自启（正在后台跑的不受影响；停止运行：本机CI.cmd --stop）。
timeout /t 5 >nul
exit /b 0

:foreground
call :deps
:again
wsl --cd "%~dp0." -- python3 scripts/ci-agent.py
echo [%time%] 本机 CI 代理停了，30 秒后自动重启（关掉这个窗口即可停止）。
call :sleep 30
goto again

:check
wsl --cd "%~dp0." -- python3 scripts/ci-agent.py --check
pause
exit /b 0

:deps
echo Checking git and python3-venv in WSL (installs them as root if missing, no password needed)...
wsl -u root -- sh -c "command -v git >/dev/null && python3 -c 'import ensurepip, venv' 2>/dev/null || (apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git python3-venv python3-pip)"
exit /b 0

:make_hidden
rem A .vbs runs this file with window style 0 (hidden). UTF-16 with BOM, so the Chinese file name survives.
set "AIOPS_CI_CMD=%~f0"
set "AIOPS_VBS=%HIDDEN%"
powershell -NoProfile -Command "$q=[char]34; Set-Content -Encoding Unicode -LiteralPath $env:AIOPS_VBS -Value ('CreateObject(' + $q + 'WScript.Shell' + $q + ').Run ' + $q + $q + $q + $env:AIOPS_CI_CMD + $q + $q + ' --run-hidden' + $q + ', 0, False')"
rem An existing logon entry gets the current path too (the install folder may have moved).
if exist "%STARTUP%" copy /y "%HIDDEN%" "%STARTUP%" >nul
exit /b 0

:is_running
rem The background loop holds the lock file open; if it cannot be opened for writing, the loop is running.
set "RUNNING=0"
if not exist "%LOCK%" exit /b 0
2>nul ( 9>>"%LOCK%" ver >nul ) || set "RUNNING=1"
exit /b 0
