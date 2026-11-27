@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
rem Собирает установщик Нарезчика: build\installer\Narezchik-Setup-<версия>.exe
rem Нужно: окружение .venv и папка bin (их делает run.bat) и Inno Setup 6.

if not exist ".venv\Scripts\python.exe" ( echo Сначала запустите run.bat & pause & exit /b 1 )
if not exist "bin\libmpv-2.dll" ( echo Сначала запустите run.bat - он скачает ffmpeg и mpv & pause & exit /b 1 )

set /p VER=<VERSION
echo Версия %VER%

".venv\Scripts\python.exe" -m pip install -q pyinstaller pillow --disable-pip-version-check || goto :fail
".venv\Scripts\python.exe" packaging\make_icon.py || goto :fail
".venv\Scripts\python.exe" -m PyInstaller packaging\narezchik.spec --noconfirm --distpath build\dist --workpath build\work || goto :fail

set "ISCC=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" set "ISCC=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
if not exist "%ISCC%" (
  echo Inno Setup 6 не найден. Установите: winget install JRSoftware.InnoSetup
  pause & exit /b 1
)
"%ISCC%" /Q /DAppVersion=%VER% packaging\installer.iss || goto :fail
echo.
echo Готово: build\installer\Narezchik-Setup-%VER%.exe
if not "%~1"=="quiet" explorer build\installer
exit /b 0

:fail
echo Ошибка сборки.
pause
exit /b 1
