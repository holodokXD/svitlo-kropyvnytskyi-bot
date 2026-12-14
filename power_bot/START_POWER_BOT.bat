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

"%PY%" -m power_bot.bot
if errorlevel 1 (
    echo.
    echo [x] Бот завершился с ошибкой. Смотри текст выше.
    echo     Если пишет "No module named aiogram" — запусти INSTALL_POWER_BOT.bat
    pause
)
endlocal
