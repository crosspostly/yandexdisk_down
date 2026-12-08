@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion

echo ========================================
echo   СКАЧИВАНИЕ ВИДЕО С ЯНДЕКС.ДИСКА
echo   (по одному, для Windows)
echo ========================================
echo.

:: Проверка Python
where python >nul 2>&1
if errorlevel 1 (
    echo ОШИБКА: Python не найден в PATH!
    echo Установите Python с https://www.python.org/downloads/
    echo.
    pause
    exit /b 1
)

:: Проверка наличия скрипта
if not exist "download_yandex_hls.py" (
    echo ОШИБКА: Файл download_yandex_hls.py не найден рядом!
    echo Положите этот батник в папку со скачиванием.
    echo.
    pause
    exit /b 1
)

:menu
echo.
echo 1. Скачать все видео по очереди (по 3 одновременно)
echo 2. Скачать одно видео по номеру
echo 3. Выход
echo.
set /p choice="Выберите действие (1-3): "

if "%choice%"=="1" goto all
if "%choice%"=="2" goto one
if "%choice%"=="3" goto end

echo Неверный выбор, попробуйте снова.
goto menu

:one
echo.
set /p num="Введите номер видео (1, 2, 3...): "
if "%num%"=="" set num=1
set /a idx=%num% - 1
echo.
echo >>> Качаю видео номер %num% (индекс %idx%) ...
python download_yandex_hls.py %idx% 1
if %errorlevel% neq 0 (
    echo >>> ОШИБКА при скачивании видео %num%!
) else (
    echo >>> Видео %num% готово!
)
goto menu

:all
echo.
set /p start="С какого номера начать (по умолчанию 1): "
if "%start%"=="" set start=1
set /a idx=%start% - 1
echo.
echo >>> Качаю видео с номера %start% ...
echo >>> (по 3 видео одновременно)
python download_yandex_hls.py %idx%
echo.
echo >>> Готово!
goto menu

:end
echo.
echo Работа завершена.
pause >nul
