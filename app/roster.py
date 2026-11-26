"""Subject-level student roster storage, parsing (paste / CSV / XLSX), and submission check."""

from __future__ import annotations

import csv
import hashlib
import io
import json
from pathlib import Path
import re
import sqlite3
import unicodedata

from openpyxl import load_workbook

from .db import db_session, now_iso, touch_project, transaction
from .images import atomic_write_bytes

_FW_ALNUM_TRANS = str.maketrans(
    "０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ",
    "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
)
_PURE_ID_RE = re.compile(r"^[A-Za-z0-9]{4,20}$")
# Student ID heuristic for headerless auto-detection: 4-20 ASCII alnum/hyphen chars containing at least 1 digit
_LIKELY_STUDENT_ID_RE = re.compile(r"^(?=.*\d)[A-Za-z0-9][A-Za-z0-9\-_]{3,19}$")

_ID_HEADER_KEYWORDS = (
    "学籍番号",
    "学生番号",
    "学籍",
    "student_number",
    "student_id",
    "studentnumber",
    "studentid",
    "user_id",
    "userid",
    "login_id",
    "loginid",
    "ログインid",
    "id",
)
_NAME_HEADER_KEYWORDS = (
    "氏名",
    "名前",
    "学生氏名",
    "フルネーム",
    "表示名",
    "full_name",
    "fullname",
    "username",
    "user_name",
    "name",
)
_ROLE_HEADER_KEYWORDS = (
    "course_perm",
    "perm",
    "role",
    "権限",
    "役割",
)
_NON_STUDENT_ROLE_WORDS = {
    "教員",
    "教師",
    "管理者",
    "担当教員",
    "副担当",
    "副手",
    "講師",
    "教授",
    "ta",
    "ティーチングアシスタント",
    "author",
    "subauthor",
    "teacher",
    "instructor",
    "admin",
    "administrator",
    "staff",
    "manager",
    "guest",
    "ゲスト",
}


def normalize_student_number(raw: str) -> str:
    return unicodedata.normalize("NFC", raw or "").translate(_FW_ALNUM_TRANS).strip()


def _roster_file_for(rosters_dir: Path, subject_name: str) -> Path:
    norm_subject = (subject_name or "").strip()
    digest = hashlib.sha256(norm_subject.encode("utf-8")).hexdigest()[:24]
    return rosters_dir / f"roster_{digest}.json"


def _cell_to_str(val: object) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return ""
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        if val.is_integer():
            return str(int(val))
        return str(val)
    return unicodedata.normalize("NFC", str(val)).strip()


def _is_non_student_role(val: str) -> bool:
    norm = (val or "").strip().lower().replace(" ", "").replace("　", "").replace("・", "")
    if not norm:
        return False
    if norm in _NON_STUDENT_ROLE_WORDS:
        return True
    return any(
        w in norm
        for w in (
            "教員",
            "教師",
            "管理者",
            "副手",
            "ティーチングアシスタント",
            "author",
            "teacher",
            "instructor",
            "assistant",
            "admin",
        )
    )


def _detect_header_columns(row: list[str]) -> tuple[int, int | None, int | None] | None:
    """Return (id_col_idx, name_col_idx, role_col_idx) if `row` looks like a roster header row."""
    norm_cells = [c.strip().lower().replace(" ", "").replace("　", "") for c in row]
    id_idx: int | None = None
    name_idx: int | None = None
    role_idx: int | None = None

    # Pass 1: exact matches first (prevents e.g. "user_id" vs "username" ambiguity)
    for idx, cell in enumerate(norm_cells):
        if not cell:
            continue
        if id_idx is None and cell in _ID_HEADER_KEYWORDS:
            id_idx = idx
        elif name_idx is None and cell in _NAME_HEADER_KEYWORDS:
            name_idx = idx
        elif role_idx is None and cell in _ROLE_HEADER_KEYWORDS:
            role_idx = idx

    # Pass 2: substring matches for columns not yet found
    for idx, cell in enumerate(norm_cells):
        if not cell or idx in (id_idx, name_idx, role_idx):
            continue
        if name_idx is None and any(k in cell for k in _NAME_HEADER_KEYWORDS):
            name_idx = idx
            continue
        if id_idx is None and any(k in cell for k in _ID_HEADER_KEYWORDS):
            id_idx = idx
            continue
        if role_idx is None and any(k in cell for k in _ROLE_HEADER_KEYWORDS):
            role_idx = idx

    if id_idx is not None:
        return id_idx, name_idx, role_idx

    # Fallback: "番号" + "氏名"/"名前"
    for idx, cell in enumerate(norm_cells):
        if cell in ("番号", "no", "no.") and name_idx is not None and idx != name_idx:
            return idx, name_idx, role_idx
    return None


def _is_likely_student_id(val: str) -> bool:
    norm = normalize_student_number(val)
    if not norm or "@" in norm:
        return False
    return bool(_LIKELY_STUDENT_ID_RE.match(norm))


def _is_likely_name(val: str) -> bool:
    s = (val or "").strip()
    if not s or "@" in s or _is_likely_student_id(s):
        return False
    if _is_non_student_role(s) or s in ("学生", "受講者", "履修者", "student", "user"):
        return False
    # Contains non-ASCII (e.g. Japanese name) or alphabetic characters (not pure digits)
    if re.search(r"[^\x00-\x7F]", s):
        return True
    return bool(re.search(r"[A-Za-z]", s)) and not s.isdigit()


def _infer_columns_from_data(rows: list[list[str]]) -> tuple[int, int | None, int | None]:
    """Infer (id_col, name_col, role_col) from data rows when no header row is present."""
    sample = rows[:30]
    max_cols = max((len(r) for r in sample), default=0)
    if max_cols <= 1:
        return 0, None, None

    id_scores: list[float] = []
    name_scores: list[float] = []
    role_scores: list[float] = []

    for c in range(max_cols):
        vals = [r[c].strip() for r in sample if c < len(r) and r[c].strip()]
        if not vals:
            id_scores.append(0.0)
            name_scores.append(0.0)
            role_scores.append(0.0)
            continue
        id_hits = sum(1 for v in vals if _is_likely_student_id(v))
        name_hits = sum(1 for v in vals if _is_likely_name(v))
        role_hits = sum(
            1
            for v in vals
            if _is_non_student_role(v)
            or v.strip().lower() in ("学生", "受講者", "履修者", "student", "user")
        )
        # Penalize pure short sequential numbers like 1, 2, 3 (row index column)
        id_scores.append(id_hits / len(vals))
        name_scores.append(name_hits / len(vals))
        role_scores.append(role_hits / len(vals))

    # Pick column with highest student-ID ratio (requiring >= 0.5)
    best_id_col = max(range(max_cols), key=lambda c: id_scores[c])
    if id_scores[best_id_col] >= 0.5:
        id_col = best_id_col
    else:
        id_col = 0

    # Pick role column if clearly present
    role_col: int | None = None
    for c in range(max_cols):
        if c != id_col and role_scores[c] >= 0.5:
            role_col = c
            break

    # Pick name column among remaining columns
    name_candidates = [c for c in range(max_cols) if c not in (id_col, role_col)]
    name_col: int | None = None
    if name_candidates:
        best_name_col = max(name_candidates, key=lambda c: name_scores[c])
        if name_scores[best_name_col] >= 0.3:
            name_col = best_name_col
        else:
            name_col = name_candidates[0]

    return id_col, name_col, role_col


def _finalize_roster_rows(raw_rows: list[list[str]]) -> list[dict]:
    """Convert raw 2D string rows into deduplicated [{student_number, full_name}] list.

    Auto-detects column order both from headers (e.g. WebClass 'username / user_id / course_perm'
    or '学籍番号 / 氏名') and from data values when pasted without headers (e.g. '山田太郎\t24FI070').
    """
    non_empty = [
        [c.strip() for c in r]
        for r in raw_rows
        if any(c.strip() for c in r)
    ]
    if not non_empty:
        return []

    id_col = 0
    name_col: int | None = 1
    role_col: int | None = None
    start_row = 0
    header_found = False

    # Check the first 5 rows for a recognizable header row
    for r_idx in range(min(5, len(non_empty))):
        detected = _detect_header_columns(non_empty[r_idx])
        if detected is not None:
            id_col, name_col, role_col = detected
            start_row = r_idx + 1
            header_found = True
            break

    data_rows = non_empty[start_row:]
    if not data_rows:
        return []

    if not header_found:
        id_col, name_col, role_col = _infer_columns_from_data(data_rows)

    students: list[dict] = []
    by_key: dict[str, dict] = {}

    for row in data_rows:
        if id_col >= len(row):
            continue
        if role_col is not None and role_col < len(row) and _is_non_student_role(row[role_col]):
            continue
        s_num = normalize_student_number(row[id_col])
        if not s_num:
            continue
        s_name = ""
        if name_col is not None and name_col < len(row):
            s_name = row[name_col].strip()

        key = s_num.lower()
        if key in by_key:
            if s_name and not by_key[key]["full_name"]:
                by_key[key]["full_name"] = s_name
            continue

        entry = {"student_number": s_num, "full_name": s_name}
        by_key[key] = entry
        students.append(entry)

    return students


def _split_pasted_line(line: str) -> list[str]:
    if "\t" in line:
        return [c.strip() for c in line.split("\t")]
    if "," in line:
        parsed = next(csv.reader([line]), [])
        return [c.strip() for c in parsed]
    # Whitespace-separated: handle both "24FI070 山田 太郎" and "山田 太郎 24FI070"
    tokens = [t for t in re.split(r"[\s　]+", line.strip()) if t]
    if len(tokens) <= 1:
        return tokens
    if len(tokens) == 2:
        return tokens
    # If the last token looks like a student ID (and first does not), keep name tokens joined
    if _is_likely_student_id(tokens[-1]) and not _is_likely_student_id(tokens[0]):
        return [" ".join(tokens[:-1]), tokens[-1]]
    if _is_likely_student_id(tokens[0]):
        return [tokens[0], " ".join(tokens[1:])]
    return tokens


def parse_roster_text(text: str) -> list[dict]:
    """Parse Excel copy-paste (TSV), CSV, or whitespace-separated roster text."""
    if not text or not text.strip():
        return []
    lines = unicodedata.normalize("NFC", text).splitlines()
    rows = [_split_pasted_line(ln) for ln in lines if ln.strip()]
    return _finalize_roster_rows(rows)


def parse_roster_file(filename: str, raw_bytes: bytes) -> list[dict]:
    """Parse a CSV, TSV, TXT, or XLSX roster file into [{student_number, full_name}]."""
    ext = Path(filename or "").suffix.lower()
    if ext == ".xlsx":
        try:
            wb = load_workbook(io.BytesIO(raw_bytes), read_only=True, data_only=True)
        except Exception as exc:
            raise ValueError(f"XLSXファイルを読み込めませんでした: {exc}") from exc
        try:
            ws = wb.active
            rows: list[list[str]] = []
            for r in ws.iter_rows(values_only=True):
                rows.append([_cell_to_str(v) for v in r])
        finally:
            wb.close()
        return _finalize_roster_rows(rows)

    if ext in (".csv", ".tsv", ".txt", ""):
        decoded: str | None = None
        for enc in ("utf-8-sig", "cp932", "utf-8"):
            try:
                decoded = raw_bytes.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if decoded is None:
            decoded = raw_bytes.decode("utf-8", errors="replace")

        if ext == ".tsv" or ("\t" in decoded and "," not in decoded.splitlines()[0]):
            return parse_roster_text(decoded)

        reader = csv.reader(io.StringIO(decoded))
        rows = [[c.strip() for c in r] for r in reader]
        if rows and all(len(r) == 1 for r in rows[:5] if r):
            # Single-column CSV might actually be space-separated text
            return parse_roster_text(decoded)
        return _finalize_roster_rows(rows)

    raise ValueError("名簿ファイルは CSV / TSV / TXT / XLSX 形式に対応しています。")


def load_subject_roster(rosters_dir: Path, subject_name: str) -> dict:
    norm_subject = (subject_name or "").strip()
    path = _roster_file_for(rosters_dir, norm_subject)
    if not path.is_file():
        return {
            "subject_name": norm_subject,
            "students": [],
            "count": 0,
            "updated_at": "",
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        students = data.get("students") or []
        return {
            "subject_name": data.get("subject_name", norm_subject),
            "students": students,
            "count": len(students),
            "updated_at": data.get("updated_at", ""),
        }
    except (OSError, ValueError):
        return {
            "subject_name": norm_subject,
            "students": [],
            "count": 0,
            "updated_at": "",
        }


def save_subject_roster(
    rosters_dir: Path, subject_name: str, students: list[dict]
) -> dict:
    norm_subject = (subject_name or "").strip()
    cleaned: list[dict] = []
    seen: set[str] = set()
    for item in students:
        s_num = normalize_student_number(str(item.get("student_number") or ""))
        if not s_num:
            continue
        key = s_num.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(
            {
                "student_number": s_num,
                "full_name": unicodedata.normalize("NFC", str(item.get("full_name") or "")).strip(),
            }
        )

    rosters_dir.mkdir(parents=True, exist_ok=True)
    ts = now_iso()
    payload = {
        "subject_name": norm_subject,
        "updated_at": ts,
        "students": cleaned,
    }
    path = _roster_file_for(rosters_dir, norm_subject)
    atomic_write_bytes(path, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
    return {
        "subject_name": norm_subject,
        "students": cleaned,
        "count": len(cleaned),
        "updated_at": ts,
    }


def delete_subject_roster(rosters_dir: Path, subject_name: str) -> bool:
    path = _roster_file_for(rosters_dir, (subject_name or "").strip())
    if path.is_file():
        path.unlink(missing_ok=True)
        return True
    return False


def list_subject_rosters(rosters_dir: Path) -> dict[str, int]:
    """Return mapping of subject_name -> roster student count."""
    result: dict[str, int] = {}
    if not rosters_dir.is_dir():
        return result
    for p in rosters_dir.glob("roster_*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            sname = str(data.get("subject_name") or "").strip()
            students = data.get("students") or []
            if students:
                result[sname] = len(students)
        except (OSError, ValueError):
            continue
    return result


def compute_project_submission_status(
    conn: sqlite3.Connection, roster_students: list[dict]
) -> dict:
    """Compare a project's submitted students (those with >=1 assigned image) against the subject roster."""
    submitted_rows = conn.execute(
        """
        SELECT DISTINCT s.id, s.label, s.student_number, s.full_name, s.sort_order
        FROM students s
        JOIN answers a ON a.student_id = s.id
        JOIN answer_images ai ON ai.answer_id = a.id
        ORDER BY s.sort_order ASC, s.created_at ASC, s.id ASC
        """
    ).fetchall()

    roster_by_num: dict[str, dict] = {
        normalize_student_number(r["student_number"]).lower(): r
        for r in roster_students
        if r.get("student_number")
    }
    roster_by_name: dict[str, list[dict]] = {}
    for r in roster_students:
        nm = (r.get("full_name") or "").strip()
        if nm:
            roster_by_name.setdefault(nm.replace(" ", "").replace("　", "").lower(), []).append(r)

    matched_roster_keys: set[str] = set()
    extra_submitted: list[dict] = []

    for s in submitted_rows:
        s_num = normalize_student_number(s["student_number"] or "")
        s_label = (s["label"] or "").strip()
        s_name = (s["full_name"] or "").strip()

        if not s_num:
            norm_lbl = normalize_student_number(s_label)
            if _PURE_ID_RE.match(norm_lbl):
                s_num = norm_lbl

        matched_key: str | None = None
        if s_num and s_num.lower() in roster_by_num:
            matched_key = s_num.lower()
        else:
            # Fallback: exact unique full-name match when student_number is missing
            cand_name = (s_name or s_label).replace(" ", "").replace("　", "").lower()
            cands = roster_by_name.get(cand_name, [])
            if len(cands) == 1:
                matched_key = normalize_student_number(cands[0]["student_number"]).lower()

        if matched_key:
            matched_roster_keys.add(matched_key)
        else:
            extra_submitted.append(
                {
                    "student_id": s["id"],
                    "label": s_label,
                    "student_number": s_num,
                    "full_name": s_name,
                }
            )

    missing: list[dict] = []
    for r in roster_students:
        key = normalize_student_number(r["student_number"]).lower()
        if key not in matched_roster_keys:
            missing.append(
                {
                    "student_number": r["student_number"],
                    "full_name": r.get("full_name", ""),
                }
            )

    return {
        "has_roster": len(roster_students) > 0,
        "roster_count": len(roster_students),
        "submitted_total": len(submitted_rows),
        "submitted_roster_count": len(matched_roster_keys),
        "missing_count": len(missing),
        "missing": missing,
        "extra_count": len(extra_submitted),
        "extra": extra_submitted,
    }


def enrich_project_students_from_roster(
    conn: sqlite3.Connection, roster_students: list[dict]
) -> int:
    """Fill missing student full_name (and upgrade pure-ID labels) using the subject roster.

    Never overwrites an existing non-empty full_name or custom non-ID label.
    Returns the number of student rows updated.
    """
    if not roster_students:
        return 0

    roster_by_num: dict[str, dict] = {}
    for r in roster_students:
        s_num = normalize_student_number(r.get("student_number") or "")
        s_name = (r.get("full_name") or "").strip()
        if s_num and s_name:
            roster_by_num[s_num.lower()] = {
                "student_number": s_num,
                "full_name": s_name,
            }
    if not roster_by_num:
        return 0

    rows = conn.execute("SELECT id, label, student_number, full_name FROM students").fetchall()
    updates: list[tuple[str, str, str, str]] = []
    for r in rows:
        cur_label = (r["label"] or "").strip()
        cur_num = normalize_student_number(r["student_number"] or "")
        cur_name = (r["full_name"] or "").strip()

        lookup_num = cur_num
        if not lookup_num:
            norm_lbl = normalize_student_number(cur_label)
            if norm_lbl.lower() in roster_by_num:
                lookup_num = norm_lbl

        if not lookup_num or lookup_num.lower() not in roster_by_num:
            continue

        entry = roster_by_num[lookup_num.lower()]
        new_num = cur_num or entry["student_number"]
        new_name = cur_name or entry["full_name"]
        new_label = cur_label
        if normalize_student_number(cur_label).lower() == entry["student_number"].lower():
            new_label = f"{entry['student_number']}_{new_name}"

        if (new_label, new_num, new_name) != (cur_label, r["student_number"] or "", cur_name):
            updates.append((new_label, new_num, new_name, r["id"]))

    if not updates:
        return 0

    ts = now_iso()
    with transaction(conn):
        for new_label, new_num, new_name, sid in updates:
            conn.execute(
                """
                UPDATE students
                SET label = ?, student_number = ?, full_name = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_label, new_num, new_name, ts, sid),
            )
        touch_project(conn, ts)
    return len(updates)


def sync_subject_projects_with_roster(
    projects_dir: Path, subject_name: str, roster_students: list[dict]
) -> int:
    """Enrich ID-only student records across all existing projects belonging to `subject_name`."""
    if not roster_students or not projects_dir.is_dir():
        return 0
    target_subject = (subject_name or "").strip()
    total_updated = 0
    for child in projects_dir.iterdir():
        if not child.is_dir() or not (child / "project.sqlite").is_file():
            continue
        try:
            with db_session(projects_dir, child.name) as conn:
                meta = conn.execute("SELECT subject_name FROM project_meta LIMIT 1").fetchone()
                if meta is None:
                    continue
                if (meta["subject_name"] or "").strip() != target_subject:
                    continue
                total_updated += enrich_project_students_from_roster(conn, roster_students)
        except (ValueError, FileNotFoundError, sqlite3.Error):
            continue
    return total_updated
