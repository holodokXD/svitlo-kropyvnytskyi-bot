@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0.."
set PYTHONIOENCODING=utf-8

call "%~dp0find_python.bat"
if not defined PY (
    echo [x] Python не найден.
    echo     Установи Python 3.13+ с python.org и запусти снова.
    pause
    exit /b 1
)

echo Перевірка без Telegram: Кропивницький, черга 1.1
echo.
"%PY%" -m power_bot.bot --test 1.1
echo.
pause
endlocal
