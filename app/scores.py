"""Exact decimal score validation and formatting (up to 2 decimal places)."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re

SCORE_SCALE = 100
_VALID_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$")


class ScoreValidationError(ValueError):
    """Raised when a score or max_score value is invalid."""


def _parse_decimal(raw: object, field_name: str = "得点") -> Decimal:
    if isinstance(raw, bool):
        raise ScoreValidationError(f"{field_name}に真偽値は指定できません。")

    if isinstance(raw, (int, Decimal)):
        text = str(raw)
    elif isinstance(raw, float):
        # Reject NaN/Inf and convert cleanly
        text = repr(raw)
    elif isinstance(raw, str):
        text = raw.strip()
    else:
        raise ScoreValidationError(f"{field_name}は数値で入力してください。")

    if not text:
        raise ScoreValidationError(f"{field_name}が空です。")

    # Normalize full-width digits / dot / minus if accidentally typed
    text = text.translate(str.maketrans("０１２３４５６７８９．＋－", "0123456789.+-"))

    if not _VALID_NUM_RE.match(text):
        raise ScoreValidationError(f"{field_name}の形式が正しくありません。")

    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        raise ScoreValidationError(f"{field_name}の形式が正しくありません。") from exc

    if not dec.is_finite():
        raise ScoreValidationError(f"{field_name}に無効な数値は指定できません。")

    # Check decimal places (<= 2)
    exp = dec.as_tuple().exponent
    if isinstance(exp, int) and exp < -2:
        # Check if trailing digits beyond 2 places are non-zero
        scaled = dec * Decimal(SCORE_SCALE)
        if scaled != scaled.to_integral_value():
            raise ScoreValidationError(f"{field_name}は小数第2位までで入力してください。")

    return dec


def parse_max_score_x100(raw: object) -> int:
    """Parse max_score (> 0, <= 2 decimal places) into integer hundredths."""
    dec = _parse_decimal(raw, field_name="満点")
    if dec <= Decimal(0):
        raise ScoreValidationError("満点は0より大きい値を入力してください。")
    if dec > Decimal(1_000_000):
        raise ScoreValidationError("満点が大きすぎます（1,000,000以下にしてください）。")
    return int((dec * Decimal(SCORE_SCALE)).to_integral_exact())


def parse_score_x100(
    raw: object,
    max_score_x100: int,
    *,
    allow_empty: bool = True,
) -> int | None:
    """Parse optional/required score in [0, max_score] into integer hundredths."""
    if raw is None:
        if allow_empty:
            return None
        raise ScoreValidationError("得点を入力してください。")

    if isinstance(raw, str) and raw.strip() == "":
        if allow_empty:
            return None
        raise ScoreValidationError("得点を入力してください。")

    dec = _parse_decimal(raw, field_name="得点")
    if dec < Decimal(0):
        raise ScoreValidationError("得点は0以上で入力してください。")

    val_x100 = int((dec * Decimal(SCORE_SCALE)).to_integral_exact())
    if val_x100 > max_score_x100:
        raise ScoreValidationError(
            f"得点は満点（{format_score_x100(max_score_x100)}）以下で入力してください。"
        )
    return val_x100


def format_score_x100(val_x100: int | None) -> str:
    """Format integer hundredths into a clean human-readable string ('' if None)."""
    if val_x100 is None:
        return ""
    whole, frac = divmod(val_x100, SCORE_SCALE)
    if frac == 0:
        return str(whole)
    if frac % 10 == 0:
        return f"{whole}.{frac // 10}"
    return f"{whole}.{frac:02d}"


def score_x100_to_number(val_x100: int | None) -> int | float | None:
    """Convert integer hundredths to int (if whole) or exact float for XLSX cells."""
    if val_x100 is None:
        return None
    if val_x100 % SCORE_SCALE == 0:
        return val_x100 // SCORE_SCALE
    return float(Decimal(val_x100) / Decimal(SCORE_SCALE))
