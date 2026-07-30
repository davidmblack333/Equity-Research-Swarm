@echo off
setlocal
title Research Swarm
cd /d "%~dp0"

echo ============================================
echo   Research Swarm - 16 agent dashboard
echo ============================================
echo.

rem --- find Python -----------------------------------------------------
set "PY="
python --version >nul 2>&1
if not errorlevel 1 set "PY=python"
if not defined PY (
  py --version >nul 2>&1
  if not errorlevel 1 set "PY=py"
)
if not defined PY (
  echo Python was not found on this computer.
  echo.
  echo Install it from https://python.org/downloads and tick
  echo "Add python.exe to PATH" during setup, then run this again.
  echo.
  pause
  exit /b 1
)

rem --- make sure the SDK is installed ----------------------------------
%PY% -c "import anthropic" >nul 2>&1
if errorlevel 1 (
  echo First run - installing the anthropic package, one moment...
  %PY% -m pip install --quiet --disable-pip-version-check anthropic
  if errorlevel 1 (
    echo.
    echo Could not install the anthropic package. Try manually:
    echo    %PY% -m pip install anthropic
    echo.
    pause
    exit /b 1
  )
  echo Done.
  echo.
)

rem --- say what mode we are in -----------------------------------------
for /f "delims=" %%c in ('%PY% -c "import swarm;print(swarm.credential_source() or \"none\")" 2^>nul') do set "CRED=%%c"
if not defined CRED set "CRED=none"
if "%CRED%"=="none" (
  echo No Claude credentials found, so the dashboard opens in Mock mode:
  echo the 16 agents run, but with PLACEHOLDER content, not real research.
  echo.
  echo For real research, run this once in a terminal:  ant auth login
  echo then start this launcher again.
) else (
  echo Signed in via %CRED% - real runs are available.
)
echo.
echo Opening your browser. Keep this window open while you use it.
echo Press Ctrl+C here, or just close this window, to stop.
echo.

%PY% web.py %*

echo.
echo Dashboard stopped.
pause
