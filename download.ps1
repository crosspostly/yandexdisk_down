# СКАЧИВАНИЕ ВИДЕО С ЯНДЕКС.ДИСКА (PowerShell, для Windows)
# Запуск: правой кнопкой мыши -> "Выполнить с помощью PowerShell"
# Или: powershell -ExecutionPolicy Bypass -File download.ps1

$ErrorActionPreference = "Continue"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Definition
$scriptPath = Join-Path $scriptDir "download_yandex_hls.py"

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "  СКАЧИВАНИЕ ВИДЕО С ЯНДЕКС.ДИСКА" -ForegroundColor Cyan
Write-Host "  для Windows (PowerShell)" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan
Write-Host ""

# Проверка Python
try {
    $pythonPath = Get-Command python -ErrorAction Stop
} catch {
    Write-Host "ОШИБКА: Python не найден в PATH!" -ForegroundColor Red
    Write-Host "Установите Python с https://www.python.org/downloads/" -ForegroundColor Red
    Write-Host ""
    Read-Host "Нажмите Enter для выхода"
    exit 1
}

# Проверка скрипта
if (-not (Test-Path $scriptPath)) {
    Write-Host "ОШИБКА: Файл download_yandex_hls.py не найден рядом!" -ForegroundColor Red
    Write-Host "Положите этот скрипт в папку со скачиванием." -ForegroundColor Red
    Write-Host ""
    Read-Host "Нажмите Enter для выхода"
    exit 1
}

function Show-Menu {
    Write-Host ""
    Write-Host "1. Скачать все видео по очереди (по 3 одновременно)"
    Write-Host "2. Скачать одно видео по номеру"
    Write-Host "3. Выход"
    Write-Host ""
}

while ($true) {
    Show-Menu
    $choice = Read-Host "Выберите действие (1-3)"

    if ($choice -eq "1") {
        $start = Read-Host "С какого номера начать (по умолчанию 1): "
        if ([string]::IsNullOrWhiteSpace($start)) { $start = "1" }
        $idx = [int]$start - 1
        Write-Host ""
        Write-Host ">>> Качаю видео с номера $start ..." -ForegroundColor Green
        Write-Host ">>> (по 3 видео одновременно)" -ForegroundColor Green
        & python $scriptPath $idx
        if ($LASTEXITCODE -ne 0) {
            Write-Host ">>> ОШИБКА при скачивании!" -ForegroundColor Red
        } else {
            Write-Host ">>> Готово!" -ForegroundColor Green
        }
    }
    elseif ($choice -eq "2") {
        $num = Read-Host "Введите номер видео (1, 2, 3...): "
        if ([string]::IsNullOrWhiteSpace($num)) { $num = "1" }
        $idx = [int]$num - 1
        Write-Host ""
        Write-Host ">>> Качаю видео номер $num (индекс $idx) ..." -ForegroundColor Green
        & python $scriptPath $idx 1
        if ($LASTEXITCODE -ne 0) {
            Write-Host ">>> ОШИБКА при скачивании видео $num!" -ForegroundColor Red
        } else {
            Write-Host ">>> Видео $num готово!" -ForegroundColor Green
        }
    }
    elseif ($choice -eq "3") {
        break
    }
    else {
        Write-Host "Неверный выбор, попробуйте снова." -ForegroundColor Yellow
    }
}

Write-Host ""
Write-Host "Работа завершена." -ForegroundColor Cyan
Read-Host "Нажмите Enter для выхода"
