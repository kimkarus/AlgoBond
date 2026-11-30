@echo off
setlocal
if not exist "%~dp0start_dashboard.py" goto unpack
set "ALGOBOND_PYTHON_OPTIONS="
set "ALGOBOND_PYTHON=%~dp0runtime\python.exe"
if exist "%ALGOBOND_PYTHON%" goto run

set "ALGOBOND_PYTHON=%~dp0.venv\Scripts\python.exe"
if exist "%ALGOBOND_PYTHON%" (
    "%ALGOBOND_PYTHON%" -I -B -c "import sqlite3,sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
    if not errorlevel 1 goto run
)

set "ALGOBOND_PYTHON=py"
set "ALGOBOND_PYTHON_OPTIONS=-3"
py -3 -I -B -c "import sqlite3,sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
if not errorlevel 1 goto run

set "ALGOBOND_PYTHON=python"
set "ALGOBOND_PYTHON_OPTIONS="
python -I -B -c "import sqlite3,sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
if not errorlevel 1 goto run

:unpack
echo Extract the full AlgoBond Windows UI ZIP and launch this file from the extracted folder.
pause
exit /b 1

:run
"%ALGOBOND_PYTHON%" %ALGOBOND_PYTHON_OPTIONS% -B -X faulthandler "%~dp0start_dashboard.py" %*
set "ALGOBOND_EXIT=%ERRORLEVEL%"
if not "%ALGOBOND_EXIT%"=="0" pause
exit /b %ALGOBOND_EXIT%
