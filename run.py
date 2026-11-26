"""Local loopback server launcher for GradingDesk."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser

from werkzeug.serving import make_server

from app import create_app
from app.config import DEFAULT_HOST, DEFAULT_PORT


def _wait_and_open_browser(url: str, expected_instance_id: str, timeout_sec: float = 10.0) -> None:
    health_url = f"{url}/api/health"
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            req = urllib.request.Request(health_url, method="GET")
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                if resp.status == 200:
                    payload = json.loads(resp.read().decode("utf-8"))
                    if payload.get("ok") and payload.get("instance_id") == expected_instance_id:
                        webbrowser.open(url)
                        return
        except (urllib.error.URLError, OSError, ValueError):
            time.sleep(0.15)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GradingDesk（ローカル採点アプリ）を起動します。")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("LOCAL_GRADER_PORT", str(DEFAULT_PORT))),
        help=f"待受ポート番号（既定: {DEFAULT_PORT}）",
    )
    parser.add_argument(
        "--data-dir",
        type=str,
        default=None,
        help="データ保存先フォルダ（既定: data）",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="起動時にブラウザを自動で開かない",
    )
    args = parser.parse_args(argv)

    if args.port < 1024 or args.port > 65535:
        print(f"[エラー] ポート番号は 1024-65535 の範囲で指定してください: {args.port}")
        return 1

    overrides: dict = {"port": args.port}
    if args.data_dir:
        overrides["data_dir"] = args.data_dir

    app = create_app(overrides)
    cfg = app.config["APP_CONFIG"]
    host = DEFAULT_HOST  # Always strictly 127.0.0.1 (never 0.0.0.0)

    try:
        server = make_server(host, args.port, app, threaded=True)
    except OSError as exc:
        print("============================================================")
        print(f"[エラー] ポート {args.port} はすでに使用されているか、待ち受けできません。")
        print(f"詳細: {exc}")
        print("")
        print("・すでにこのアプリが起動している場合は、既存のウィンドウを確認してください。")
        print("・他のアプリがポートを使用している場合、このツールは他プロセスを強制終了しません。")
        print("・別ポートで起動するには、起動引数に --port を指定してください:")
        print("    Windows : start.bat --port 8766")
        print("    macOS   : ./start.command --port 8766")
        print("============================================================")
        return 1

    url = f"http://{host}:{args.port}"
    print("============================================================")
    print(" GradingDesk を起動しました")
    print("============================================================")
    print(f" URL          : {url}")
    print(f" 待受アドレス : {host}:{args.port} (ローカルPC限定・LAN公開なし)")
    print(f" データ保存先 : {cfg.data_dir}")
    print("")
    print(" 終了方法: このウィンドウで Ctrl+C を押すか、ウィンドウを閉じてください。")
    print("           （終了前に画面右上の表示が「保存済み」であることを確認してください）")
    print("============================================================")

    if not args.no_browser:
        t = threading.Thread(
            target=_wait_and_open_browser,
            args=(url, app.config["INSTANCE_ID"]),
            daemon=True,
        )
        t.start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nサーバーを正常終了しています...")
    finally:
        server.shutdown()
        server.server_close()

    return 0


if __name__ == "__main__":
    sys.exit(main())
