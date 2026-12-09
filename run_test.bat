@echo off
chcp 65001 >nul
echo === TEST EXE WITH MENU INPUT ===
(
echo 2
echo 16
echo 3
) | dist\video_downloader.exe
echo.
echo === EXIT CODE: %ERRORLEVEL% ===