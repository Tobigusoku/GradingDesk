@echo off
setlocal EnableExtensions

cd /d "%~dp0"

echo ============================================================
echo  ローカル採点補助アプリ 初回セットアップ
echo ============================================================
echo 作業フォルダ: %CD%
echo.

set "PY_EXE="
set "PY_ARG="

py -3.13 -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>&1
if not errorlevel 1 goto :USE_PY313

if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" goto :USE_LOCAL_PY313

py -3 -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>&1
if not errorlevel 1 goto :USE_PY3

echo [エラー] 利用可能な Python 3.13 または Python 3.10 以上が見つかりませんでした。
echo Windows の Python ランチャー py -3.13 が利用できるか確認してください。
echo.
pause
exit /b 1

:USE_PY313
set "PY_EXE=py"
set "PY_ARG=-3.13"
goto :FOUND_PYTHON

:USE_LOCAL_PY313
set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
set "PY_ARG="
goto :FOUND_PYTHON

:USE_PY3
set "PY_EXE=py"
set "PY_ARG=-3"
goto :FOUND_PYTHON

:FOUND_PYTHON
echo 使用する Python: "%PY_EXE%" %PY_ARG%
"%PY_EXE%" %PY_ARG% --version
echo.

if exist ".venv\Scripts\python.exe" goto :VENV_EXISTS

echo [1/3] 専用仮想環境 .venv を作成しています...
"%PY_EXE%" %PY_ARG% -m venv ".venv"
if errorlevel 1 goto :ERR_VENV
goto :CHECK_PIP

:VENV_EXISTS
echo [1/3] 既存の専用仮想環境 .venv を使用します。

:CHECK_PIP
echo [2/3] pip を確認しています...
".venv\Scripts\python.exe" -m pip --version
if errorlevel 1 goto :ERR_PIP

echo [3/3] 必要パッケージを専用仮想環境へ導入しています...
if /I "%~1"=="--dev" goto :INSTALL_DEV
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto :ERR_INSTALL
goto :SETUP_DONE

:INSTALL_DEV
".venv\Scripts\python.exe" -m pip install -r requirements-dev.txt
if errorlevel 1 goto :ERR_INSTALL

:SETUP_DONE
echo.
echo ============================================================
echo  セットアップが完了しました。
echo  通常起動は start.bat をダブルクリックしてください。
echo  ダミーデータ生成コマンド例:
echo    .venv\Scripts\python.exe scripts\generate_dummy_data.py --seed-project
echo ============================================================
echo.
if /I "%~1"=="--no-pause" exit /b 0
if /I "%~2"=="--no-pause" exit /b 0
pause
exit /b 0

:ERR_VENV
echo [エラー] 仮想環境 .venv の作成に失敗しました。
pause
exit /b 1

:ERR_PIP
echo [エラー] 仮想環境内の pip が利用できません。
pause
exit /b 1

:ERR_INSTALL
echo.
echo [エラー] パッケージの導入に失敗しました。インターネット接続等を確認してください。
pause
exit /b 1
