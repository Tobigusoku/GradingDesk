"""Consistent SQLite backup API + asset ZIP creation and validated non-destructive restore."""

from __future__ import annotations

from datetime import datetime
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from typing import BinaryIO
import zipfile

from .config import AppConfig, BACKUP_FORMAT_VERSION, SCHEMA_VERSION
from .db import (
    db_session,
    get_project_summary,
    new_id,
    now_iso,
    open_connection,
    project_dir_for,
    transaction,
)
from .images import ImageValidationError, atomic_write_bytes, ensure_thumbnail, validate_image_bytes
from .importer import (
    LimitExceededError,
    UnsafeZipMemberError,
    read_stream_with_limit,
    validate_zip_member_path,
)

REQUIRED_TABLES = {
    "project_meta",
    "students",
    "questions",
    "question_ref_images",
    "images",
    "answers",
    "answer_images",
    "preset_comments",
}


class BackupValidationError(ValueError):
    """Raised when a backup archive is corrupted, incomplete, or unsupported."""


def _unique_backup_path(backups_dir: Path, project_id: str) -> Path:
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = f"backup_{project_id}_{stamp}"
    candidate = backups_dir / f"{base}.zip"
    counter = 1
    while candidate.exists():
        candidate = backups_dir / f"{base}_{counter}.zip"
        counter += 1
    return candidate


def create_project_backup(projects_dir: Path, project_id: str) -> dict:
    """Create a consistent backup ZIP using SQLite's online backup API.

    Includes manifest.json, project.sqlite snapshot, assets/*, and ref_assets/*.
    Never includes backups/ or exports/ inside the new backup.
    """
    pdir = project_dir_for(projects_dir, project_id)
    assets_dir = pdir / "assets"
    ref_assets_dir = pdir / "ref_assets"
    backups_dir = pdir / "backups"
    dest_zip = _unique_backup_path(backups_dir, project_id)

    with tempfile.TemporaryDirectory(prefix="lg_backup_") as tmp:
        tmp_dir = Path(tmp)
        snapshot_db = tmp_dir / "project.sqlite"

        with db_session(projects_dir, project_id) as src_conn:
            dst_conn = sqlite3.connect(str(snapshot_db))
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()

            meta = src_conn.execute("SELECT * FROM project_meta LIMIT 1").fetchone()
            asset_rows = src_conn.execute("SELECT stored_filename FROM images").fetchall()
            ref_rows = src_conn.execute(
                "SELECT stored_filename FROM question_ref_images"
            ).fetchall()

        asset_files = sorted({r["stored_filename"] for r in asset_rows})
        ref_asset_files = sorted({r["stored_filename"] for r in ref_rows})

        # Verify all referenced files exist before packing
        for fname in asset_files:
            if not (assets_dir / fname).is_file():
                raise BackupValidationError(f"参照画像が見つかりません: assets/{fname}")
        for fname in ref_asset_files:
            if not (ref_assets_dir / fname).is_file():
                raise BackupValidationError(f"参考画像が見つかりません: ref_assets/{fname}")

        manifest = {
            "backup_format_version": BACKUP_FORMAT_VERSION,
            "schema_version": meta["schema_version"],
            "project_id": meta["id"],
            "subject_name": meta["subject_name"] if "subject_name" in meta.keys() else "",
            "project_name": meta["name"],
            "is_demo": bool(meta["is_demo"]),
            "created_at": now_iso(),
            "asset_files": asset_files,
            "ref_asset_files": ref_asset_files,
        }

        tmp_zip = tmp_dir / "archive.zip"
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "manifest.json",
                json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
            )
            zf.write(snapshot_db, arcname="project.sqlite")
            for fname in asset_files:
                zf.write(assets_dir / fname, arcname=f"assets/{fname}")
            for fname in ref_asset_files:
                zf.write(ref_assets_dir / fname, arcname=f"ref_assets/{fname}")

        atomic_write_bytes(dest_zip, tmp_zip.read_bytes())

    return {
        "filename": dest_zip.name,
        "size_bytes": dest_zip.stat().st_size,
        "created_at": manifest["created_at"],
        "asset_count": len(asset_files),
        "ref_asset_count": len(ref_asset_files),
        "path": str(dest_zip),
    }


def list_project_backups(projects_dir: Path, project_id: str) -> list[dict]:
    pdir = project_dir_for(projects_dir, project_id)
    backups_dir = pdir / "backups"
    if not backups_dir.is_dir():
        return []
    items: list[dict] = []
    for path in sorted(backups_dir.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True):
        stat_res = path.stat()
        items.append(
            {
                "filename": path.name,
                "size_bytes": stat_res.st_size,
                "modified_at": datetime.fromtimestamp(stat_res.st_mtime).astimezone().isoformat(
                    timespec="seconds"
                ),
            }
        )
    return items


def restore_project_backup(
    cfg: AppConfig,
    stream: BinaryIO,
    *,
    new_name_override: str | None = None,
) -> dict:
    """Validate a backup ZIP and restore it into a brand-new project directory.

    Never overwrites existing projects. Cleans up completely on any validation failure.
    """
    try:
        stream.seek(0)
    except Exception:
        pass

    try:
        zip_bytes = read_stream_with_limit(
            stream,
            max(cfg.max_import_total_bytes, cfg.max_file_bytes),
            cfg.max_import_total_bytes + 64 * 1024 * 1024,
        )
    except LimitExceededError as exc:
        raise BackupValidationError(f"バックアップファイルの容量が上限を超えています: {exc}") from exc

    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise BackupValidationError("バックアップZIPが破損しているか無効な形式です。") from exc

    cfg.projects_dir.mkdir(parents=True, exist_ok=True)
    new_pid = new_id("prj")
    final_dir = project_dir_for(cfg.projects_dir, new_pid)

    # Stage inside projects_dir parent (same filesystem for atomic move)
    staging_parent = cfg.projects_dir
    staging_dir = Path(tempfile.mkdtemp(prefix=".restore_staging_", dir=str(staging_parent)))
    try:
        (staging_dir / "assets").mkdir(exist_ok=True)
        (staging_dir / "thumbs").mkdir(exist_ok=True)
        (staging_dir / "display").mkdir(exist_ok=True)
        (staging_dir / "ref_assets").mkdir(exist_ok=True)
        (staging_dir / "backups").mkdir(exist_ok=True)
        (staging_dir / "exports").mkdir(exist_ok=True)

        total_extracted = 0
        extracted_files: dict[str, Path] = {}

        with zf:
            infos = zf.infolist()
            if len(infos) > cfg.max_import_files + 10:
                raise BackupValidationError("バックアップ内のファイル数が上限を超えています。")

            for info in infos:
                if info.is_dir():
                    continue
                try:
                    relpath = validate_zip_member_path(info)
                except UnsafeZipMemberError as exc:
                    raise BackupValidationError(f"不正なパスが含まれています: {exc}") from exc

                rel_parts = relpath.split("/")
                if (
                    "__MACOSX" in rel_parts
                    or rel_parts[-1].startswith("._")
                    or rel_parts[-1].lower() in (".ds_store", "thumbs.db", "desktop.ini")
                ):
                    continue

                # Allow only expected top-level files and asset directories
                if relpath not in ("manifest.json", "project.sqlite") and not (
                    relpath.startswith("assets/") or relpath.startswith("ref_assets/")
                ):
                    raise BackupValidationError(
                        f"バックアップに予期しないファイルが含まれています: {relpath}"
                    )

                # Disallow nested subdirectories inside assets/ or ref_assets/
                if "/" in relpath and len(relpath.split("/")) != 2:
                    raise BackupValidationError(f"不正なディレクトリ構造です: {relpath}")

                remaining = cfg.max_import_total_bytes - total_extracted
                try:
                    with zf.open(info, "r") as member_stream:
                        data = read_stream_with_limit(
                            member_stream,
                            max(cfg.max_file_bytes, 256 * 1024 * 1024)
                            if relpath == "project.sqlite"
                            else cfg.max_file_bytes,
                            remaining,
                        )
                except (LimitExceededError, zipfile.BadZipFile, RuntimeError, OSError) as exc:
                    raise BackupValidationError(
                        f"バックアップ内ファイル（{relpath}）の展開に失敗しました: {exc}"
                    ) from exc

                total_extracted += len(data)
                dest = (staging_dir / relpath).resolve()
                if not dest.is_relative_to(staging_dir.resolve()):
                    raise BackupValidationError("展開先パスが不正です。")
                atomic_write_bytes(dest, data)
                extracted_files[relpath] = dest

        if "manifest.json" not in extracted_files or "project.sqlite" not in extracted_files:
            raise BackupValidationError(
                "必須ファイル（manifest.json または project.sqlite）が不足しています。"
            )

        try:
            manifest = json.loads(extracted_files["manifest.json"].read_text(encoding="utf-8"))
        except Exception as exc:
            raise BackupValidationError("manifest.json の解析に失敗しました。") from exc

        if not isinstance(manifest, dict):
            raise BackupValidationError("manifest.json の形式が不正です。")

        fmt_ver = manifest.get("backup_format_version")
        if fmt_ver != BACKUP_FORMAT_VERSION:
            raise BackupValidationError(
                f"未対応のバックアップ形式バージョンです（version={fmt_ver}）。"
            )

        # Validate SQLite DB integrity and schema
        db_path = extracted_files["project.sqlite"]
        try:
            conn = open_connection(db_path)
        except sqlite3.DatabaseError as exc:
            raise BackupValidationError("バックアップ内のSQLiteデータベースを開けません。") from exc

        try:
            integrity = conn.execute("PRAGMA integrity_check;").fetchone()[0]
            if integrity != "ok":
                raise BackupValidationError("データベースの整合性チェックに失敗しました。")

            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            missing_tables = REQUIRED_TABLES - tables
            if missing_tables:
                raise BackupValidationError(
                    f"データベースに必要なテーブルが不足しています: {', '.join(sorted(missing_tables))}"
                )

            meta = conn.execute("SELECT * FROM project_meta LIMIT 1").fetchone()
            if meta is None:
                raise BackupValidationError("プロジェクトメタデータが空です。")

            if meta["schema_version"] > SCHEMA_VERSION:
                raise BackupValidationError(
                    f"未対応のデータベーススキーマバージョンです（version={meta['schema_version']}）。"
                )

            # Verify every referenced image exists in archive and is a valid supported image
            img_rows = conn.execute("SELECT stored_filename FROM images").fetchall()
            for row in img_rows:
                rel = f"assets/{row['stored_filename']}"
                if rel not in extracted_files:
                    raise BackupValidationError(f"答案画像が不足しています: {rel}")
                try:
                    validate_image_bytes(extracted_files[rel].read_bytes())
                except ImageValidationError as exc:
                    raise BackupValidationError(f"答案画像が破損しています（{rel}）: {exc}") from exc
                ensure_thumbnail(
                    extracted_files[rel],
                    staging_dir / "thumbs" / f"{Path(row['stored_filename']).stem}.png",
                    max_size=cfg.thumb_max_size,
                )

            ref_rows = conn.execute("SELECT stored_filename FROM question_ref_images").fetchall()
            for row in ref_rows:
                rel = f"ref_assets/{row['stored_filename']}"
                if rel not in extracted_files:
                    raise BackupValidationError(f"設問の参考画像が不足しています: {rel}")
                try:
                    validate_image_bytes(extracted_files[rel].read_bytes())
                except ImageValidationError as exc:
                    raise BackupValidationError(f"参考画像が破損しています（{rel}）: {exc}") from exc

            # Assign fresh project_id so existing projects are never overwritten
            orig_pid = meta["id"]
            orig_name = meta["name"]
            restored_name = (
                new_name_override.strip()
                if new_name_override and new_name_override.strip()
                else f"{orig_name}（復元）"
            )
            ts = now_iso()
            with transaction(conn):
                conn.execute(
                    """
                    UPDATE project_meta
                    SET id = ?, name = ?, restored_from_project_id = ?, updated_at = ?
                    """,
                    (new_pid, restored_name, orig_pid, ts),
                )
        finally:
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                conn.execute("PRAGMA journal_mode = DELETE;")
            except sqlite3.Error:
                pass
            conn.close()

        # Commit atomically into projects_dir
        staging_dir.rename(final_dir)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    return get_project_summary(cfg.projects_dir, new_pid)
