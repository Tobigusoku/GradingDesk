"""Image verification (PNG/JPEG/MPO/HEIC/WEBP) & local PDF-to-PNG rendering."""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path
import tempfile

from PIL import Image, ImageFile, ImageOps, UnidentifiedImageError

# Allow slightly truncated smartphone/scanner JPEGs to decode cleanly without crashing
ImageFile.LOAD_TRUNCATED_IMAGES = True

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_SUPPORTED = True
except ImportError:
    HEIF_SUPPORTED = False

try:
    import pypdfium2 as pdfium

    PDF_SUPPORTED = True
except ImportError:
    pdfium = None  # type: ignore[assignment]
    PDF_SUPPORTED = False

SUPPORTED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".jfif", ".heic", ".heif", ".webp"}
DEFAULT_MAX_PDF_PAGES = 14

_FORMAT_TO_EXT = {
    "PNG": ".png",
    "JPEG": ".jpg",
    "MPO": ".jpg",  # Multi-Picture Object (common in iPhone/camera .JPG/.JPEG photos)
    "HEIF": ".heic",
    "HEIC": ".heic",
    "WEBP": ".webp",
}

_EXT_TO_MIMETYPE = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".jfif": "image/jpeg",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
}


class ImageValidationError(ValueError):
    """Raised when uploaded/extracted bytes are not a valid safe image or PDF."""


def validate_image_bytes(data: bytes) -> tuple[int, int, str, str]:
    """Decode and verify PNG/JPEG/MPO/HEIC/WEBP bytes without disabling DecompressionBomb limit.

    Returns (display_width, display_height, sha256_hex, normalized_ext).
    """
    if not data:
        raise ImageValidationError("ファイルが空です。")

    try:
        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "").upper()
            if fmt not in _FORMAT_TO_EXT:
                raise ImageValidationError(
                    "対応していない画像形式です（PNG / JPG / JPEG / HEIC / WEBP のみ対応）。"
                )
            if fmt == "PNG":
                img.verify()
        with Image.open(io.BytesIO(data)) as img2:
            img2.load()
            fmt2 = (img2.format or "").upper()
            if fmt2 not in _FORMAT_TO_EXT:
                raise ImageValidationError("対応していない画像形式です。")
            oriented = ImageOps.exif_transpose(img2)
            width, height = oriented.size
            stored_ext = _FORMAT_TO_EXT[fmt2]
    except Image.DecompressionBombError as exc:
        raise ImageValidationError("画像の解像度が上限を超えています。") from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        if isinstance(exc, ImageValidationError):
            raise
        raise ImageValidationError("画像が破損しているか読み込めません。") from exc

    if width <= 0 or height <= 0:
        raise ImageValidationError("画像サイズが不正です。")

    sha256_hex = hashlib.sha256(data).hexdigest()
    return width, height, sha256_hex, stored_ext


def render_pdf_pages_to_pngs(
    data: bytes,
    *,
    max_pages: int = DEFAULT_MAX_PDF_PAGES,
    scale: float = 2.0,
) -> list[bytes]:
    """Render each page of a PDF locally to PNG bytes using pypdfium2."""
    if not PDF_SUPPORTED or pdfium is None:
        raise ImageValidationError(
            "PDF読み込みモジュール（pypdfium2）が導入されていません。setup.bat（Macは setup.command）を再実行してください。"
        )
    if not data or b"%PDF-" not in data[:1024]:
        raise ImageValidationError("PDF形式のファイルではありません。")

    try:
        pdf = pdfium.PdfDocument(data)
    except Exception as exc:
        raise ImageValidationError("PDFが破損しているかパスワード保護されているため読み込めません。") from exc

    pages_png: list[bytes] = []
    try:
        page_count = len(pdf)
        if page_count <= 0:
            raise ImageValidationError("PDFにページが含まれていません。")
        if page_count > max_pages:
            raise ImageValidationError(
                f"PDFのページ数（{page_count}ページ）が上限（{max_pages}ページまで・{max_pages + 1}ページ以上は除外）を超えているため取り込みませんでした（授業資料の誤提出等を確認してください）。"
            )

        for idx in range(page_count):
            page = pdf[idx]
            try:
                bitmap = page.render(scale=scale)
                pil_img = bitmap.to_pil()
                if pil_img.mode not in ("RGB", "RGBA", "L"):
                    pil_img = pil_img.convert("RGB")
                buf = io.BytesIO()
                pil_img.save(buf, format="PNG", optimize=True)
                pages_png.append(buf.getvalue())
            finally:
                page.close()
    except ImageValidationError:
        raise
    except Exception as exc:
        raise ImageValidationError(f"PDFページの画像変換に失敗しました: {exc}") from exc
    finally:
        pdf.close()

    return pages_png


def validate_png_bytes(data: bytes) -> tuple[int, int, str]:
    """Backward-compatible PNG-only validator returning (width, height, sha256_hex)."""
    if not data or len(data) < 8 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ImageValidationError("PNG形式のファイルではありません（ヘッダー不一致）。")
    w, h, sha, ext = validate_image_bytes(data)
    if ext != ".png":
        raise ImageValidationError("PNG形式のファイルではありません。")
    return w, h, sha


def atomic_write_bytes(dest: Path, data: bytes) -> None:
    """Write bytes atomically using a temporary file in the destination directory."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def ensure_display_image(orig_path: Path, display_dir: Path) -> tuple[Path, str]:
    """Return a browser-renderable (path, mimetype) without ever modifying the original file.

    PNG/JPEG/WEBP are served directly; HEIC/HEIF are converted once to a cached JPEG with EXIF rotation applied.
    """
    ext = orig_path.suffix.lower()
    if ext in (".png", ".jpg", ".jpeg", ".jfif", ".webp"):
        return orig_path, _EXT_TO_MIMETYPE[ext]

    if ext in (".heic", ".heif"):
        cached = display_dir / f"{orig_path.stem}.jpg"
        if cached.is_file():
            return cached, "image/jpeg"
        with Image.open(orig_path) as img:
            img.load()
            oriented = ImageOps.exif_transpose(img)
            if oriented.mode not in ("RGB", "L"):
                oriented = oriented.convert("RGB")
            buf = io.BytesIO()
            oriented.save(buf, format="JPEG", quality=92, optimize=True)
            atomic_write_bytes(cached, buf.getvalue())
        return cached, "image/jpeg"

    raise ImageValidationError(f"表示未対応の拡張子です: {ext}")


def ensure_thumbnail(orig_path: Path, thumb_path: Path, max_size: int = 360) -> Path:
    """Generate a cached upright PNG thumbnail if missing, without altering the original."""
    if thumb_path.is_file():
        return thumb_path

    with Image.open(orig_path) as img:
        img.load()
        oriented = ImageOps.exif_transpose(img)
        thumb = oriented.copy()
        if thumb.mode not in ("RGB", "RGBA", "L"):
            thumb = thumb.convert("RGB")
        thumb.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        thumb.save(buf, format="PNG", optimize=True)
        atomic_write_bytes(thumb_path, buf.getvalue())
    return thumb_path
