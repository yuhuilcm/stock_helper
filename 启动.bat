@echo off
chcp 65001 >nul
cd /d "%~dp0"

where pyw >nul 2>nul
if %errorlevel%==0 (
    start "" pyw "%~dp0app.py"
    exit /b
)

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0app.py"
    exit /b
)

echo 未找到 Python，请先安装 Python 3.10 或更高版本，并勾选 Add Python to PATH。
pause
