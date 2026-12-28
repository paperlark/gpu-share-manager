@echo off
setlocal
set "ROOT=%~dp0"
set "PYTHONUTF8=1"
if exist "%ROOT%python\python.exe" (
    "%ROOT%python\python.exe" -B "%ROOT%app\cli.py" %*
    goto :done
)
where py >nul 2>nul
if %ERRORLEVEL%==0 (
    py -B "%ROOT%app\cli.py" %*
    goto :done
)
python -B "%ROOT%app\cli.py" %*
:done
exit /b %ERRORLEVEL%
