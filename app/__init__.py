"""Flask application factory with strict loopback and CSRF security controls."""

from __future__ import annotations

import logging
import mimetypes
import secrets
from urllib.parse import urlparse

from flask import Flask, jsonify, request

from .config import AppConfig
from .routes import bp

# Windows registry can map .js to text/plain, which breaks strict nosniff execution.
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/png", ".png")

_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_ALLOWED_HOSTS = {"127.0.0.1", "localhost"}


def _extract_hostname(host_header: str) -> str:
    raw = (host_header or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):
        return raw
    return raw.split(":", 1)[0]


def create_app(config_overrides: dict | None = None) -> Flask:
    cfg = AppConfig.from_env(config_overrides)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.projects_dir.mkdir(parents=True, exist_ok=True)

    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
        static_url_path="/static",
    )
    app.config["APP_CONFIG"] = cfg
    app.config["TESTING"] = cfg.testing
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.config["CSRF_TOKEN"] = secrets.token_urlsafe(32)
    app.config["INSTANCE_ID"] = secrets.token_hex(12)
    # Limit single HTTP request body size cleanly (slightly above max_import_total_bytes)
    app.config["MAX_CONTENT_LENGTH"] = max(
        cfg.max_import_total_bytes + 32 * 1024 * 1024,
        128 * 1024 * 1024,
    )

    # Keep request logs free of sensitive payloads
    logging.getLogger("werkzeug").setLevel(logging.WARNING)

    @app.before_request
    def enforce_local_security():
        # 1. Host header validation (DNS rebinding & non-loopback protection)
        host_name = _extract_hostname(request.host)
        if host_name not in _ALLOWED_HOSTS:
            return jsonify({"error": "ローカルホスト以外からのアクセスは拒否されました。"}), 403

        # 2. Origin / Referer and CSRF token check on mutating requests
        if request.method in _MUTATING_METHODS:
            origin = request.headers.get("Origin")
            if origin:
                parsed = urlparse(origin)
                if parsed.scheme != "http" or (parsed.hostname or "").lower() not in _ALLOWED_HOSTS:
                    return jsonify({"error": "許可されていないOriginからの要求です。"}), 403

            referer = request.headers.get("Referer")
            if referer:
                parsed_ref = urlparse(referer)
                if parsed_ref.scheme != "http" or (parsed_ref.hostname or "").lower() not in _ALLOWED_HOSTS:
                    return jsonify({"error": "許可されていないRefererからの要求です。"}), 403

            token = request.headers.get("X-CSRF-Token", "")
            expected = app.config["CSRF_TOKEN"]
            if not token or not secrets.compare_digest(token, expected):
                return jsonify({"error": "CSRFトークンが一致しません。ページを再読み込みしてください。"}), 403

        return None

    @app.after_request
    def add_security_headers(response):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' blob: data:; "
            "connect-src 'self'; "
            "font-src 'self'; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "frame-ancestors 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        # Explicitly ensure no wildcard CORS is added
        response.headers.pop("Access-Control-Allow-Origin", None)
        return response

    @app.errorhandler(413)
    def handle_too_large(_err):
        return jsonify({"error": "アップロード容量がサーバーの上限を超えました。"}), 413

    app.register_blueprint(bp)
    return app
