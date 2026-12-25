@echo off
rem sumoLLM: double-click for the panel, or drop a .sumocfg on this file.
rem   sumoLLM.bat menu           questions in this console instead of the panel
rem   sumoLLM.bat check x.sumocfg   what it finds in a scenario, and where the controls can act (check.py)
rem   sumoLLM.bat campaign ...   many seeds, with statistics (campaign.py --help)
rem   sumoLLM.bat --cfg ...      one run (run.py --help)
rem The first time, it makes venv\ here and installs what is missing: Python 3.12 (winget, for this user), the packages of
rem requirements.txt, and SUMO (pip's eclipse-sumo) unless SUMO_HOME names one.
setlocal
set "HERE=%~dp0"
set "VENV=%HERE%venv"
set "PY=%VENV%\Scripts\python.exe"
set "PYTHONPATH="

rem A venv copied from another computer doesn't start: make it again
if exist "%PY%" "%PY%" -c "" >nul 2>&1 && goto packages
call :find_python
if not defined BASE call :install_python
if not defined BASE (
    echo sumoLLM needs Python 3.10 or newer. If it was just installed, open sumoLLM.bat again;
    echo otherwise install it from https://www.python.org/downloads/
    pause
    exit /b 1
)
echo Setting up sumoLLM, the first time only...
%BASE% -m venv --clear "%VENV%" || goto failed

:packages
"%PY%" -c "import importlib.util as u, sys; sys.exit(None in map(u.find_spec, ('ollama', 'openai')))" && goto sumo
echo Installing the Python packages...
"%PY%" -m pip install --disable-pip-version-check -q -r "%HERE%requirements.txt" || goto failed

:sumo
"%PY%" "%HERE%sumo_home.py" >nul 2>&1 && goto start
echo SUMO isn't installed: getting it (about 160 MB)...
"%PY%" -m pip install --disable-pip-version-check -q eclipse-sumo==1.24.0 || goto failed

:start
if "%~1"=="" goto panel
if /i "%~x1"==".sumocfg" goto panel
if /i "%~1"=="menu" "%PY%" "%HERE%run.py" & goto done
if /i "%~1"=="check" "%PY%" "%HERE%check.py" %* & goto done
if /i "%~1"=="campaign" "%PY%" "%HERE%campaign.py" %* & goto done
"%PY%" "%HERE%run.py" %*
exit /b %errorlevel%

:done
if "%~2"=="" pause
exit /b

:panel
if "%~1"=="" ("%PY%" "%HERE%gui.py") else ("%PY%" "%HERE%gui.py" "%~f1")
if errorlevel 1 pause
exit /b

:failed
echo Setup failed: see the messages above.
pause
exit /b 1

:find_python
set "BASE="
for %%V in (3.12 3.13 3.11 3.10 3.14) do if not defined BASE (py -%%V -c "" >nul 2>&1 && set "BASE=py -%%V")
if not defined BASE (python -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1 && set "BASE=python")
exit /b 0

:install_python
rem This console's PATH doesn't learn of the new Python: use it from where a per-user install puts it
where winget >nul 2>&1 || exit /b 0
echo Python 3.10 or newer was not found: installing Python 3.12 for this user...
winget install -e --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set BASE="%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
exit /b 0
