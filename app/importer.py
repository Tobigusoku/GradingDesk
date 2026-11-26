"""Safe multi-PNG and multi-ZIP import with strict path and size limits."""

from __future__ import annotations

import io
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
from typing import BinaryIO
import unicodedata
import zipfile

from .config import AppConfig
from .db import db_session, new_id, now_iso, project_dir_for, touch_project, transaction
from .images import (
    ImageValidationError,
    SUPPORTED_IMAGE_EXTS,
    atomic_write_bytes,
    ensure_display_image,
    ensure_thumbnail,
    render_pdf_pages_to_pngs,
    validate_image_bytes,
)

_DRIVE_RE = re.compile(r"^[a-zA-Z]:")
_READ_CHUNK_SIZE = 64 * 1024
_OS_METADATA_FILENAMES = {".ds_store", "thumbs.db", "desktop.ini"}


def _nfc(text: str) -> str:
    """Normalize macOS NFD Japanese filenames (dakuten/handakuten) to canonical NFC."""
    return unicodedata.normalize("NFC", text or "")


class UnsafeZipMemberError(ValueError):
    """Raised when a ZIP entry path or type violates safety rules."""


class LimitExceededError(ValueError):
    """Raised when file count, file size, or total extracted size exceeds limits."""


def _decode_zip_filename(info: zipfile.ZipInfo) -> str:
    """Decode non-UTF8 Windows CP932 ZIP member filenames cleanly when flag bit 0x800 is unset."""
    raw = info.filename
    if info.flag_bits & 0x800:
        return raw
    try:
        raw_bytes = raw.encode("cp437")
    except UnicodeEncodeError:
        return raw
    for enc in ("utf-8", "cp932"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw


def _validate_path_string(raw: str) -> str:
    if not raw or "\x00" in raw:
        raise UnsafeZipMemberError("不正なファイルパス（空またはNUL文字）です。")

    if raw.startswith(("/", "\\")) or raw.startswith("\\\\"):
        raise UnsafeZipMemberError("絶対パスまたはUNCパスを含むため拒否しました。")

    normalized = raw.replace("\\", "/")
    if _DRIVE_RE.match(normalized):
        raise UnsafeZipMemberError("ドライブ指定を含む絶対パスのため拒否しました。")

    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not parts:
        raise UnsafeZipMemberError("不正なパスです。")

    for part in parts:
        if part == "..":
            raise UnsafeZipMemberError("上位ディレクトリ参照（..）を含むため拒否しました。")
        if ":" in part:
            raise UnsafeZipMemberError("不正な文字（:）を含むパスのため拒否しました。")

    return str(PurePosixPath(*parts))


def validate_zip_member_path(info: zipfile.ZipInfo) -> str:
    """Validate a ZIP member path and return a normalized relative POSIX path."""
    # Check symlink flag in Unix external_attr
    unix_mode = (info.external_attr >> 16) & 0o170000
    if unix_mode == stat.S_IFLNK:
        raise UnsafeZipMemberError("シンボリックリンクは取り込めません。")

    # Validate both raw and decoded paths so encoding tricks cannot bypass traversal checks
    _validate_path_string(info.filename)
    decoded = _nfc(_decode_zip_filename(info))
    return _validate_path_string(decoded)


def read_stream_with_limit(stream: BinaryIO, max_bytes: int, remaining_total: int) -> bytes:
    """Read bytes incrementally, enforcing both per-file and total import byte limits."""
    buf = io.BytesIO()
    read_so_far = 0
    while True:
        chunk = stream.read(_READ_CHUNK_SIZE)
        if not chunk:
            break
        read_so_far += len(chunk)
        if read_so_far > max_bytes:
            raise LimitExceededError(
                f"個別ファイル容量の上限（{max_bytes // (1024 * 1024) or 1} MiB / {max_bytes} bytes）を超えました。"
            )
        if read_so_far > remaining_total:
            raise LimitExceededError("1回の取り込み合計容量の上限を超えました。")
        buf.write(chunk)
    return buf.getvalue()


def _load_existing_hashes(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    rows = conn.execute(
        "SELECT id, original_zip, original_relpath, original_filename, sha256 FROM images"
    ).fetchall()
    mapping: dict[str, list[dict]] = {}
    for r in rows:
        mapping.setdefault(r["sha256"], []).append(
            {
                "id": r["id"],
                "original_zip": r["original_zip"],
                "original_relpath": r["original_relpath"],
                "original_filename": r["original_filename"],
            }
        )
    return mapping


def _register_single_image(
    conn: sqlite3.Connection,
    assets_dir: Path,
    thumbs_dir: Path,
    display_dir: Path,
    *,
    data: bytes,
    original_zip: str,
    original_relpath: str,
    original_filename: str,
    thumb_max_size: int,
    existing_hashes: dict[str, list[dict]],
) -> tuple[dict, list[dict]]:
    width, height, sha256_hex, stored_ext = validate_image_bytes(data)

    asset_id = new_id("img")
    stored_filename = f"{asset_id}{stored_ext}"
    dest_path = assets_dir / stored_filename
    thumb_path = thumbs_dir / f"{asset_id}.png"
    display_cache_path = display_dir / f"{asset_id}.jpg"
    ts = now_iso()

    atomic_write_bytes(dest_path, data)
    try:
        ensure_thumbnail(dest_path, thumb_path, max_size=thumb_max_size)
        if stored_ext == ".heic":
            ensure_display_image(dest_path, display_dir)
        with transaction(conn):
            conn.execute(
                """
                INSERT INTO images (
                    id, stored_filename, original_zip, original_relpath,
                    original_filename, sha256, size_bytes, width, height, imported_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    asset_id,
                    stored_filename,
                    original_zip,
                    original_relpath,
                    original_filename,
                    sha256_hex,
                    len(data),
                    width,
                    height,
                    ts,
                ),
            )
            touch_project(conn, ts)
    except Exception:
        dest_path.unlink(missing_ok=True)
        thumb_path.unlink(missing_ok=True)
        display_cache_path.unlink(missing_ok=True)
        raise

    matched = list(existing_hashes.get(sha256_hex, []))
    record = {
        "id": asset_id,
        "original_zip": original_zip,
        "original_relpath": original_relpath,
        "original_filename": original_filename,
        "sha256": sha256_hex,
        "size_bytes": len(data),
        "width": width,
        "height": height,
        "imported_at": ts,
    }
    existing_hashes.setdefault(sha256_hex, []).append(
        {
            "id": asset_id,
            "original_zip": original_zip,
            "original_relpath": original_relpath,
            "original_filename": original_filename,
        }
    )
    return record, matched


def import_uploaded_files(
    cfg: AppConfig,
    project_id: str,
    uploads: list[tuple[str, BinaryIO]],
    *,
    max_pdf_pages: int | None = None,
) -> dict:
    """Import multiple image/PDF and/or ZIP streams into a project safely.

    Each item in `uploads` is `(filename, binary_stream)`.
    If `max_pdf_pages` is 0, allows up to 200 pages per PDF; if None, uses `cfg.max_pdf_pages`.
    """
    effective_max_pdf_pages = (
        200
        if max_pdf_pages == 0
        else (max_pdf_pages if max_pdf_pages is not None and max_pdf_pages > 0 else cfg.max_pdf_pages)
    )
    pdir = project_dir_for(cfg.projects_dir, project_id)
    assets_dir = pdir / "assets"
    thumbs_dir = pdir / "thumbs"
    display_dir = pdir / "display"
    assets_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    display_dir.mkdir(parents=True, exist_ok=True)

    imported: list[dict] = []
    duplicates: list[dict] = []
    errors: list[dict] = []
    skipped: list[dict] = []
    state_ctx = {
        "total_bytes_used": 0,
        "files_seen": 0,
        "limit_reached": False,
    }

    def register_pdf_bytes(
        conn: sqlite3.Connection,
        existing_hashes: dict[str, list[dict]],
        *,
        pdf_bytes: bytes,
        original_zip: str,
        original_relpath: str,
        original_filename: str,
        source_display: str,
    ) -> None:
        try:
            pages_png = render_pdf_pages_to_pngs(pdf_bytes, max_pages=effective_max_pdf_pages)
        except ImageValidationError as exc:
            errors.append({"source": source_display, "reason": str(exc)})
            return

        total_pages = len(pages_png)
        for page_idx, page_png in enumerate(pages_png, start=1):
            if state_ctx["files_seen"] >= cfg.max_import_files:
                state_ctx["limit_reached"] = True
                errors.append(
                    {
                        "source": source_display,
                        "reason": f"1回の取り込みファイル数上限（{cfg.max_import_files}件）に達しました。",
                    }
                )
                return
            if state_ctx["total_bytes_used"] + len(page_png) > cfg.max_import_total_bytes:
                state_ctx["limit_reached"] = True
                errors.append(
                    {
                        "source": source_display,
                        "reason": "1回の取り込み合計容量の上限を超えました。",
                    }
                )
                return

            state_ctx["files_seen"] += 1
            state_ctx["total_bytes_used"] += len(page_png)
            page_relpath = f"{original_relpath}#p{page_idx:02d}"
            page_name = f"{original_filename} [p{page_idx:02d}/{total_pages:02d}]"
            try:
                rec, matched = _register_single_image(
                    conn,
                    assets_dir,
                    thumbs_dir,
                    display_dir,
                    data=page_png,
                    original_zip=original_zip,
                    original_relpath=page_relpath,
                    original_filename=page_name,
                    thumb_max_size=cfg.thumb_max_size,
                    existing_hashes=existing_hashes,
                )
                imported.append(rec)
                if matched:
                    duplicates.append(
                        {
                            "imported_image": rec,
                            "existing_matches": matched,
                            "message": "同一内容（SHA-256一致）の画像が既に存在します。自動統合せず別画像として取り込みました。",
                        }
                    )
            except ImageValidationError as exc:
                errors.append({"source": f"{source_display} (p{page_idx})", "reason": str(exc)})

    def process_zip_bytes(
        conn: sqlite3.Connection,
        existing_hashes: dict[str, list[dict]],
        *,
        zip_bytes: bytes,
        outer_zip: str,
        rel_prefix: str,
        depth: int,
    ) -> None:
        source_label = f"{outer_zip} :: {rel_prefix}" if rel_prefix else outer_zip
        try:
            zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
        except zipfile.BadZipFile:
            errors.append(
                {
                    "source": source_label,
                    "reason": "ZIPファイルが破損しているか無効な形式です。"
                    if depth == 1
                    else "内部ZIPが破損しているか無効な形式です。",
                }
            )
            return

        with zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue

                # Validate path BEFORE touching content
                try:
                    relpath = validate_zip_member_path(info)
                except UnsafeZipMemberError as exc:
                    bad_path = f"{rel_prefix}/{info.filename}" if rel_prefix else info.filename
                    errors.append(
                        {
                            "source": f"{outer_zip} :: {bad_path}",
                            "reason": str(exc),
                        }
                    )
                    continue

                full_relpath = f"{rel_prefix}/{relpath}" if rel_prefix else relpath
                parts = relpath.split("/")
                member_name = parts[-1]

                # Skip macOS / Windows OS metadata files cleanly without noisy errors
                if (
                    "__MACOSX" in parts
                    or member_name.startswith("._")
                    or member_name.lower() in _OS_METADATA_FILENAMES
                ):
                    skipped.append(
                        {
                            "source": f"{outer_zip} :: {full_relpath}",
                            "reason": "OSメタデータファイルのためスキップしました。",
                        }
                    )
                    continue

                member_ext = Path(member_name).suffix.lower()
                if member_ext == ".zip":
                    if depth >= cfg.max_zip_depth:
                        skipped.append(
                            {
                                "source": f"{outer_zip} :: {full_relpath}",
                                "reason": f"ZIPの入れ子が上限（{cfg.max_zip_depth}階層）を超えるためスキップしました。",
                            }
                        )
                        continue

                    remaining = cfg.max_import_total_bytes - state_ctx["total_bytes_used"]
                    try:
                        with zf.open(info, "r") as inner_stream:
                            inner_zip_bytes = read_stream_with_limit(
                                inner_stream,
                                max(cfg.max_import_total_bytes, cfg.max_file_bytes),
                                remaining + 1024 * 1024,
                            )
                    except LimitExceededError as exc:
                        errors.append(
                            {
                                "source": f"{outer_zip} :: {full_relpath}",
                                "reason": f"内部ZIPサイズ超過: {exc}",
                            }
                        )
                        if "合計容量" in str(exc):
                            state_ctx["limit_reached"] = True
                            break
                        continue
                    except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
                        errors.append(
                            {
                                "source": f"{outer_zip} :: {full_relpath}",
                                "reason": f"内部ZIPの読み込みに失敗しました: {exc}",
                            }
                        )
                        continue

                    process_zip_bytes(
                        conn,
                        existing_hashes,
                        zip_bytes=inner_zip_bytes,
                        outer_zip=outer_zip,
                        rel_prefix=full_relpath,
                        depth=depth + 1,
                    )
                    if state_ctx["limit_reached"]:
                        break
                    continue

                if member_ext == ".pdf":
                    remaining = cfg.max_import_total_bytes - state_ctx["total_bytes_used"]
                    try:
                        with zf.open(info, "r") as member_stream:
                            pdf_bytes = read_stream_with_limit(
                                member_stream,
                                cfg.max_file_bytes,
                                remaining,
                            )
                    except LimitExceededError as exc:
                        errors.append(
                            {
                                "source": f"{outer_zip} :: {full_relpath}",
                                "reason": str(exc),
                            }
                        )
                        if "合計容量" in str(exc):
                            state_ctx["limit_reached"] = True
                            break
                        continue
                    except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
                        errors.append(
                            {
                                "source": f"{outer_zip} :: {full_relpath}",
                                "reason": f"ZIP内の展開に失敗しました: {exc}",
                            }
                        )
                        continue

                    register_pdf_bytes(
                        conn,
                        existing_hashes,
                        pdf_bytes=pdf_bytes,
                        original_zip=outer_zip,
                        original_relpath=full_relpath,
                        original_filename=member_name,
                        source_display=f"{outer_zip} :: {full_relpath}",
                    )
                    if state_ctx["limit_reached"]:
                        break
                    continue

                if member_ext not in SUPPORTED_IMAGE_EXTS:
                    skipped.append(
                        {
                            "source": f"{outer_zip} :: {full_relpath}",
                            "reason": "対応形式（PNG/JPG/JPEG/HEIC/WEBP/PDF）以外のファイルのためスキップしました。",
                        }
                    )
                    continue

                if state_ctx["files_seen"] >= cfg.max_import_files:
                    state_ctx["limit_reached"] = True
                    errors.append(
                        {
                            "source": f"{outer_zip} :: {full_relpath}",
                            "reason": f"1回の取り込みファイル数上限（{cfg.max_import_files}件）に達しました。",
                        }
                    )
                    break

                state_ctx["files_seen"] += 1
                remaining = cfg.max_import_total_bytes - state_ctx["total_bytes_used"]
                try:
                    with zf.open(info, "r") as member_stream:
                        data = read_stream_with_limit(
                            member_stream,
                            cfg.max_file_bytes,
                            remaining,
                        )
                except LimitExceededError as exc:
                    errors.append(
                        {
                            "source": f"{outer_zip} :: {full_relpath}",
                            "reason": str(exc),
                        }
                    )
                    if "合計容量" in str(exc):
                        state_ctx["limit_reached"] = True
                        break
                    continue
                except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
                    errors.append(
                        {
                            "source": f"{outer_zip} :: {full_relpath}",
                            "reason": f"ZIP内の展開に失敗しました: {exc}",
                        }
                    )
                    continue

                state_ctx["total_bytes_used"] += len(data)
                try:
                    rec, matched = _register_single_image(
                        conn,
                        assets_dir,
                        thumbs_dir,
                        display_dir,
                        data=data,
                        original_zip=outer_zip,
                        original_relpath=full_relpath,
                        original_filename=member_name,
                        thumb_max_size=cfg.thumb_max_size,
                        existing_hashes=existing_hashes,
                    )
                    imported.append(rec)
                    if matched:
                        duplicates.append(
                            {
                                "imported_image": rec,
                                "existing_matches": matched,
                                "message": "同一内容（SHA-256一致）の画像が既に存在します。自動統合せず別画像として取り込みました。",
                            }
                        )
                except ImageValidationError as exc:
                    errors.append(
                        {
                            "source": f"{outer_zip} :: {full_relpath}",
                            "reason": str(exc),
                        }
                    )

    with db_session(cfg.projects_dir, project_id) as conn:
        existing_hashes = _load_existing_hashes(conn)

        for raw_name, stream in uploads:
            filename = _nfc(Path(raw_name or "unnamed").name)
            if filename.startswith("._") or filename.lower() in _OS_METADATA_FILENAMES:
                skipped.append(
                    {
                        "source": filename,
                        "reason": "OSメタデータファイルのためスキップしました。",
                    }
                )
                continue
            ext = Path(filename).suffix.lower()

            if ext in SUPPORTED_IMAGE_EXTS:
                if state_ctx["files_seen"] >= cfg.max_import_files:
                    state_ctx["limit_reached"] = True
                    errors.append(
                        {
                            "source": filename,
                            "reason": f"1回の取り込みファイル数上限（{cfg.max_import_files}件）に達しました。",
                        }
                    )
                    break
                state_ctx["files_seen"] += 1
                remaining = cfg.max_import_total_bytes - state_ctx["total_bytes_used"]
                try:
                    data = read_stream_with_limit(stream, cfg.max_file_bytes, remaining)
                except LimitExceededError as exc:
                    if "合計容量" in str(exc):
                        state_ctx["limit_reached"] = True
                    errors.append({"source": filename, "reason": str(exc)})
                    if state_ctx["limit_reached"]:
                        break
                    continue

                state_ctx["total_bytes_used"] += len(data)
                try:
                    rec, matched = _register_single_image(
                        conn,
                        assets_dir,
                        thumbs_dir,
                        display_dir,
                        data=data,
                        original_zip="",
                        original_relpath=filename,
                        original_filename=filename,
                        thumb_max_size=cfg.thumb_max_size,
                        existing_hashes=existing_hashes,
                    )
                    imported.append(rec)
                    if matched:
                        duplicates.append(
                            {
                                "imported_image": rec,
                                "existing_matches": matched,
                                "message": "同一内容（SHA-256一致）の画像が既に存在します。自動統合せず別画像として取り込みました。",
                            }
                        )
                except ImageValidationError as exc:
                    errors.append({"source": filename, "reason": str(exc)})

            elif ext == ".pdf":
                remaining = cfg.max_import_total_bytes - state_ctx["total_bytes_used"]
                try:
                    pdf_bytes = read_stream_with_limit(stream, cfg.max_file_bytes, remaining)
                except LimitExceededError as exc:
                    if "合計容量" in str(exc):
                        state_ctx["limit_reached"] = True
                    errors.append({"source": filename, "reason": str(exc)})
                    if state_ctx["limit_reached"]:
                        break
                    continue

                register_pdf_bytes(
                    conn,
                    existing_hashes,
                    pdf_bytes=pdf_bytes,
                    original_zip="",
                    original_relpath=filename,
                    original_filename=filename,
                    source_display=filename,
                )
                if state_ctx["limit_reached"]:
                    break

            elif ext == ".zip":
                # Read ZIP container bounded by total remaining + safety headroom
                try:
                    stream.seek(0)
                except Exception:
                    pass
                try:
                    zip_bytes = read_stream_with_limit(
                        stream,
                        max(cfg.max_import_total_bytes, cfg.max_file_bytes),
                        cfg.max_import_total_bytes - state_ctx["total_bytes_used"] + 1024 * 1024,
                    )
                except LimitExceededError as exc:
                    errors.append({"source": filename, "reason": f"ZIPサイズ超過: {exc}"})
                    state_ctx["limit_reached"] = True
                    break

                process_zip_bytes(
                    conn,
                    existing_hashes,
                    zip_bytes=zip_bytes,
                    outer_zip=filename,
                    rel_prefix="",
                    depth=1,
                )
                if state_ctx["limit_reached"]:
                    break
            else:
                skipped.append(
                    {
                        "source": filename,
                        "reason": "対応していないファイル形式です（PNG / JPG / JPEG / HEIC / WEBP / PDF / ZIP のみ対応）。",
                    }
                )

    return {
        "imported_count": len(imported),
        "duplicate_count": len(duplicates),
        "error_count": len(errors),
        "skipped_count": len(skipped),
        "limit_reached": state_ctx["limit_reached"],
        "imported": imported,
        "duplicates": duplicates,
        "errors": errors,
        "skipped": skipped,
    }
