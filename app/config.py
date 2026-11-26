"""Application configuration defaults for local_grader."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

APP_VERSION = "0.1.0"
SCHEMA_VERSION = 1
BACKUP_FORMAT_VERSION = 1

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765

# Initial safety limits (overridable via environment variables or app config)
DEFAULT_MAX_FILE_BYTES = 50 * 1024 * 1024  # 50 MiB
DEFAULT_MAX_IMPORT_FILES = 10_000
DEFAULT_MAX_IMPORT_TOTAL_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
DEFAULT_MAX_ZIP_DEPTH = 2  # Outer ZIP (e.g. Box folder) -> Inner student ZIP
DEFAULT_MAX_PDF_PAGES = 14  # Reject 15+ page PDFs (e.g. accidentally uploaded lecture slides)
DEFAULT_THUMB_MAX_SIZE = 360

VALID_STATUSES = ("ungraded", "graded", "hold")
STATUS_LABELS = {
    "ungraded": "未採点",
    "graded": "採点済み",
    "hold": "保留",
}

VALID_GRADE_MARKS = ("", "circle", "triangle", "cross")
GRADE_MARK_LABELS = {
    "": "",
    "circle": "◯",
    "triangle": "△",
    "cross": "×",
}

DEFAULT_PRESET_COMMENTS = [
    "途中式が不足しています",
    "計算途中に符号ミスがあります",
    "単位の記載が抜けています",
    "別解として正解とみなしました",
]

DEFAULT_DUMMY_PRESET_COMMENTS = [
    f"【ダミー例】{text}" for text in DEFAULT_PRESET_COMMENTS
]


def get_project_root() -> Path:
    """Return the local_grader directory relative to this module."""
    return Path(__file__).resolve().parent.parent


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val > 0 else default
    except ValueError:
        return default


@dataclass
class AppConfig:
    data_dir: Path
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_import_files: int = DEFAULT_MAX_IMPORT_FILES
    max_import_total_bytes: int = DEFAULT_MAX_IMPORT_TOTAL_BYTES
    max_zip_depth: int = DEFAULT_MAX_ZIP_DEPTH
    max_pdf_pages: int = DEFAULT_MAX_PDF_PAGES
    thumb_max_size: int = DEFAULT_THUMB_MAX_SIZE
    testing: bool = False

    @classmethod
    def from_env(cls, overrides: dict | None = None) -> "AppConfig":
        root = get_project_root()
        data_dir_env = os.environ.get("LOCAL_GRADER_DATA_DIR")
        data_dir = Path(data_dir_env).resolve() if data_dir_env else (root / "data").resolve()

        cfg = cls(
            data_dir=data_dir,
            host=DEFAULT_HOST,
            port=_env_int("LOCAL_GRADER_PORT", DEFAULT_PORT),
            max_file_bytes=_env_int("LOCAL_GRADER_MAX_FILE_BYTES", DEFAULT_MAX_FILE_BYTES),
            max_import_files=_env_int("LOCAL_GRADER_MAX_IMPORT_FILES", DEFAULT_MAX_IMPORT_FILES),
            max_import_total_bytes=_env_int(
                "LOCAL_GRADER_MAX_IMPORT_TOTAL_BYTES", DEFAULT_MAX_IMPORT_TOTAL_BYTES
            ),
            max_zip_depth=_env_int("LOCAL_GRADER_MAX_ZIP_DEPTH", DEFAULT_MAX_ZIP_DEPTH),
            max_pdf_pages=_env_int("LOCAL_GRADER_MAX_PDF_PAGES", DEFAULT_MAX_PDF_PAGES),
            thumb_max_size=_env_int("LOCAL_GRADER_THUMB_MAX_SIZE", DEFAULT_THUMB_MAX_SIZE),
        )
        if overrides:
            for key, value in overrides.items():
                if key == "data_dir" and value is not None:
                    setattr(cfg, key, Path(value).resolve())
                elif hasattr(cfg, key):
                    setattr(cfg, key, value)
        return cfg

    @property
    def projects_dir(self) -> Path:
        return self.data_dir / "projects"

    @property
    def rosters_dir(self) -> Path:
        return self.data_dir / "rosters"
