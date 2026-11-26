#!/usr/bin/env bash
set -u

cd "$(dirname "$0")" || exit 1

if [ ! -x ".venv/bin/python" ]; then
  echo "============================================================"
  echo "[エラー] 専用仮想環境 .venv が見つかりません。"
  echo "先に setup.command をダブルクリック（または sh setup.command）して"
  echo "初回セットアップを実行してください。"
  echo "============================================================"
  echo ""
  read -r -p "Enterキーで閉じます..." _
  exit 1
fi

.venv/bin/python run.py "$@"
EXIT_CODE=$?

if [ "$EXIT_CODE" -ne 0 ]; then
  echo ""
  echo "アプリを起動できませんでした（終了コード: $EXIT_CODE）。"
  echo "上のエラーメッセージを確認してください。"
  echo ""
  read -r -p "Enterキーで閉じます..." _
  exit "$EXIT_CODE"
fi
exit 0
