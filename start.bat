@echo off
setlocal EnableExtensions

cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" goto :NO_VENV

".venv\Scripts\python.exe" run.py %*
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" goto :LAUNCH_FAILED
exit /b 0

:NO_VENV
echo ============================================================
echo [エラー] 専用仮想環境 .venv が見つかりません。
echo 先に setup.bat をダブルクリックして初回セットアップを実行してください。
echo ============================================================
echo.
pause
exit /b 1

:LAUNCH_FAILED
echo.
echo アプリを起動できませんでした（終了コード: %EXIT_CODE%）。
echo 上のエラーメッセージを確認してください。
echo.
pause
exit /b %EXIT_CODE%
