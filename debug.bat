@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem Запуск с консолью — видно все ошибки. Используйте, если run.bat молча не открывает окно.
".venv\Scripts\python.exe" main.py %*
pause
