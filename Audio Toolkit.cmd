@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "PATH=%CD%\.build\bin;%PATH%"
set "VENV_PY=%CD%\.build\venv\Scripts\python.exe"
if exist "%VENV_PY%" (
    "%VENV_PY%" -c "import sys; sys.exit(sys.version_info < (3,12))" >nul 2>&1
    if not errorlevel 1 goto ready
)
py -3 -c "import sys; sys.exit(sys.version_info < (3,12))" >nul 2>&1
if not errorlevel 1 (
    py -3 -m venv ".build\venv"
    if errorlevel 1 goto failed
    goto ready
)
python -c "import sys; sys.exit(sys.version_info < (3,12))" >nul 2>&1
if errorlevel 1 (
    echo 请安装 64 位 Python 3.12 或以上版本，并勾选 Add Python to PATH。
    goto failed
)
python -m venv ".build\venv"
if errorlevel 1 goto failed
:ready
set "PYTHONPATH=%CD%\src"
"%VENV_PY%" -m audio_toolkit.bootstrap
if errorlevel 1 goto failed
"%VENV_PY%" -m audio_toolkit %*
if errorlevel 1 goto failed
popd
exit /b 0
:failed
echo 运行未完成，请检查上方提示。
popd
if "%~1"=="" pause
exit /b 1
