@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem ВЫПУСК НОВОЙ ВЕРСИИ. Сначала поменяйте номер в файле VERSION (например 1.3.0 -> 1.4.0).
if not exist ".venv\Scripts\python.exe" ( echo Сначала запустите run.bat & pause & exit /b 1 )
set PYTHONUTF8=1
".venv\Scripts\python.exe" packaging\release.py
pause
