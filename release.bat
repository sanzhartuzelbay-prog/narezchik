@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
cd /d "%~dp0"
rem ВЫПУСК НОВОЙ ВЕРСИИ: собирает установщик и выкладывает его на GitHub.
rem Все установленные Нарезчики увидят обновление при следующем запуске.
rem Перед запуском поменяйте номер в файле VERSION (например 1.3.0 -> 1.4.0).

where gh >nul 2>&1 || ( echo Не найден GitHub CLI: winget install GitHub.cli & pause & exit /b 1 )
gh auth status >nul 2>&1 || ( echo Войдите в GitHub: gh auth login & pause & exit /b 1 )

set /p VER=<VERSION
gh release view v%VER% >nul 2>&1 && (
  echo Версия %VER% уже выпущена. Увеличьте номер в файле VERSION.
  pause & exit /b 1
)
echo Выпускаю версию %VER%
set "NOTES="
set /p NOTES=Что нового (одной строкой, можно пусто): 
if not defined NOTES set "NOTES=Исправления и улучшения."

call build.bat quiet < nul || goto :fail
if not exist "build\installer\Narezchik-Setup-%VER%.exe" goto :fail

git add -A || goto :fail
git commit -q -m "Версия %VER%" 2>nul
git push -q || goto :fail
gh release create v%VER% "build\installer\Narezchik-Setup-%VER%.exe" --title "Нарезчик %VER%" --notes "!NOTES!" || goto :fail
echo.
echo Готово: версия %VER% выпущена. Программы обновятся при следующем запуске.
pause
exit /b 0

:fail
echo Ошибка выпуска.
pause
exit /b 1
