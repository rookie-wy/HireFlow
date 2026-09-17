@echo off
REM ===========================================================================
REM  HireFlow local dev one-click launcher (Windows entry point)
REM
REM      dev_up.bat             start everything  (= dev_up.bat start)
REM      dev_up.bat status      show container / port / health status
REM      dev_up.bat stop        stop app services
REM      dev_up.bat init        generate backend\.env and agent\.env (once)
REM
REM  NOTE: keep this file ASCII-only. cmd.exe reads .bat bytes with the active
REM        code page and mangles non-ASCII content (seen as "'xxx' is not
REM        recognized as an internal or external command"). All Chinese output
REM        comes from deploy\dev_up.py, which reconfigures stdout to UTF-8.
REM ===========================================================================
chcp 65001 >nul 2>&1
cd /d "%~dp0.."

if exist "agent\.venv\Scripts\python.exe" goto :venv
where py >nul 2>&1 && goto :py
goto :plain

:venv
"agent\.venv\Scripts\python.exe" "deploy\dev_up.py" %*
goto :done

:py
py -3 "deploy\dev_up.py" %*
goto :done

:plain
python "deploy\dev_up.py" %*

:done
set "RC=%ERRORLEVEL%"
echo.
if "%RC%"=="0" echo [DONE] exit code 0
if not "%RC%"=="0" echo [FAILED] exit code %RC% -- see messages above and logs\ directory
echo Press any key to close this window...
pause >nul
