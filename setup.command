#!/usr/bin/env bash
set -u

cd "$(dirname "$0")" || exit 1

# Include Homebrew & Python.org standard paths on Apple Silicon / Intel Macs
export PATH="/opt/homebrew/bin:/usr/local/bin:/Library/Frameworks/Python.framework/Versions/Current/bin:$PATH"

echo "============================================================"
echo " GradingDesk 初回セットアップ (macOS / Linux)"
echo "============================================================"
echo "作業フォルダ: $(pwd)"
echo ""

PY_BIN=""
for cand in python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c "import sys; assert sys.version_info >= (3, 10)" >/dev/null 2>&1; then
      PY_BIN="$(command -v "$cand")"
      break
    fi
  fi
done

if [ -z "$PY_BIN" ]; then
  echo "[エラー] Python 3.10 以上（推奨: Python 3.13）が見つかりませんでした。"
  echo "python.org または Homebrew (brew install python@3.13) から導入してください。"
  echo ""
  read -r -p "Enterキーで閉じます..." _
  exit 1
fi

echo "使用する Python: $PY_BIN ($("$PY_BIN" --version 2>&1))"
echo ""

if [ ! -x ".venv/bin/python" ]; then
  echo "[1/3] 専用仮想環境 .venv を作成しています..."
  "$PY_BIN" -m venv .venv || {
    echo "[エラー] 仮想環境 .venv の作成に失敗しました。"
    read -r -p "Enterキーで閉じます..." _
    exit 1
  }
else
  echo "[1/3] 既存の専用仮想環境 .venv を使用します。"
fi

echo "[2/3] pip を確認しています..."
.venv/bin/python -m pip --version || {
  echo "[エラー] 仮想環境内の pip が利用できません。"
  read -r -p "Enterキーで閉じます..." _
  exit 1
}

echo "[3/3] 必要パッケージを専用仮想環境へ導入しています..."
REQ_FILE="requirements.txt"
if [ "${1:-}" = "--dev" ]; then
  REQ_FILE="requirements-dev.txt"
fi

.venv/bin/python -m pip install -r "$REQ_FILE" || {
  echo ""
  echo "[エラー] パッケージの導入に失敗しました。インターネット接続を確認してください。"
  read -r -p "Enterキーで閉じます..." _
  exit 1
}

chmod +x setup.command start.command 2>/dev/null || true

echo ""
echo "============================================================"
echo " セットアップが完了しました！"
echo " 通常起動は start.command をダブルクリックしてください。"
echo "============================================================"
echo ""

if [ "${1:-}" != "--no-pause" ] && [ "${2:-}" != "--no-pause" ]; then
  read -r -p "Enterキーで閉じます..." _
fi
exit 0
