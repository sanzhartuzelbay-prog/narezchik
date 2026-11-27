@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem ---------- 1. Ищем Python ----------
set "PY="
py -3 --version >nul 2>&1 && set "PY=py -3"
if not defined PY python --version >nul 2>&1 && set "PY=python"
if not defined PY goto :nopython

rem ---------- 2. Окружение и библиотеки (только при первом запуске или если requirements.txt изменился) ----------
if not exist ".venv\Scripts\python.exe" (
  echo Создаю окружение Python...
  %PY% -m venv .venv || goto :fail
)
fc /b requirements.txt ".venv\requirements.installed" >nul 2>&1
if errorlevel 1 (
  echo Устанавливаю библиотеки, это один раз, пару минут...
  ".venv\Scripts\python.exe" -m pip install --upgrade pip --disable-pip-version-check -q
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt --disable-pip-version-check || goto :fail
  copy /y requirements.txt ".venv\requirements.installed" >nul
)

rem ---------- 3. ffmpeg и mpv ----------
set "NEED="
if not exist "bin\ffmpeg.exe" set "NEED=1"
if not exist "bin\ffprobe.exe" set "NEED=1"
if not exist "bin\libmpv-2.dll" set "NEED=1"
if defined NEED (
  echo Скачиваю ffmpeg и mpv, это один раз...
  ".venv\Scripts\python.exe" setup_deps.py || goto :fail
)

rem ---------- 4. Запуск ----------
start "" ".venv\Scripts\pythonw.exe" main.py %*
exit /b 0

:nopython
echo Python не найден.
echo Установите Python 3.11 или новее с сайта python.org
echo ВАЖНО: при установке поставьте галочку "Add python.exe to PATH".
echo Потом запустите run.bat ещё раз.
start "" https://www.python.org/downloads/windows/
pause
exit /b 1

:fail
echo.
echo Что-то пошло не так. Скопируйте текст выше и пришлите его.
pause
exit /b 1
