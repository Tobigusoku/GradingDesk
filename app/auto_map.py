"""Folder-path parser for semi-automatic student creation & batch image assignment.

Designed for Box-style hierarchies such as:
    01/24FI070_山田太郎/提出.zip/IMG_001.HEIC
    01/24FI070_山田太郎/report.pdf#p01
    24FI070_山田太郎/page1.png
Always returns a reviewable preview before applying any DB mutations.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata

from .db import (
    has_any_graded_answers,
    natural_sort_key,
    new_id,
    now_iso,
    resort_students_naturally,
    touch_project,
    transaction,
)

# e.g. "24FI070_山田太郎", "24FI070 山田 太郎", "000101-架空太郎"
_ID_NAME_RE = re.compile(r"^([A-Za-z0-9]{4,20})[_\-\s　]+(.+)$")
# e.g. "24FI070山田太郎" (alphanumeric ID directly followed by Japanese/non-ASCII name)
_ID_DIRECT_JP_RE = re.compile(r"^([A-Za-z0-9]{4,20})([^\x00-\x7F].*)$")
_PURE_ID_RE = re.compile(r"^[A-Za-z0-9]{4,20}$")
# Strong student ID folder heuristic: e.g. "24FI070", "B2401", "000101" (avoids matching "01", "2026", "回答")
_STRONG_STUDENT_ID_RE = re.compile(r"^(?=.*\d)(?:(?=.*[A-Za-z])[A-Za-z0-9]{4,20}|\d{5,20})$")
# Camera / scanner / OS auto-generated ID-like prefixes (never treated as student IDs unless in roster)
_NON_STUDENT_ID_PREFIX_RE = re.compile(
    r"^(?:IMG|DSC[NF]?|PXL|MVIMG|VID|MOV|SCAN|PHOTO|IMAGE|PIC|PAGE|DOC|FILE|SCREENSHOT|CAMSCANNER|ADOBESCAN)\d+$",
    re.IGNORECASE,
)
# Pure timestamp / camera / date-time filename or folder patterns (e.g. "20261004_224059", "2026-10-04_22-40-59")
_TIMESTAMP_LIKE_SEG_RE = re.compile(
    r"^(?:"
    r"(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])[_\-\sT\.]+[\d_\-\.]+(?:[_\-\s]+(?:hdr|pro|raw|mp|cover|orig(?:inal)?|edited|copy|burst\d*|\(\d+\)))*"
    r"|(?:19|20)\d{2}[_\-\.](?:0[1-9]|1[0-2])[_\-\.](?:0[1-9]|[12]\d|3[01])(?:[_\-\sT\.]+[\d_\-\.]+(?:[_\-\s]+(?:hdr|pro|raw|mp|cover|orig(?:inal)?|edited|copy|burst\d*|\(\d+\)))*)?"
    r"|(?:IMG|DSC[NF]?|PXL|MVIMG|VID|MOV|SCAN|PHOTO|IMAGE|PIC|S_|LINE_ALBUM|Screenshot|CamScanner|AdobeScan|WIN)[_\-\s]+\d[\d_\-\s\.A-Za-z\(\)]*"
    r"|\d{4,}[_\-\s]+\d[\d_\-\s\.]*(?:\s*\(\d+\))?"
    r")$",
    re.IGNORECASE,
)
# Non-name technical / page / camera suffixes (when ASCII-only)
_NON_NAME_SUFFIX_RE = re.compile(
    r"^(?:p\d+|page[_\-\s]?\d+|v\d+|ver\d+|hdr|pro|raw|mp|cover|orig(?:inal)?|edited|copy|burst\d*|img\d*|dsc[nf]?\d*|pxl\d*)$",
    re.IGNORECASE,
)
_FW_ALNUM_TRANS = str.maketrans(
    "０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ",
    "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
)


def _normalize_id_token(text: str) -> str:
    return unicodedata.normalize("NFC", text or "").translate(_FW_ALNUM_TRANS).strip()


def _is_valid_yyyymmdd(token: str) -> bool:
    if len(token) != 8 or not token.isdigit():
        return False
    year = int(token[:4])
    month = int(token[4:6])
    day = int(token[6:8])
    return 1990 <= year <= 2099 and 1 <= month <= 12 and 1 <= day <= 31


def _is_timestamp_or_camera_seg(seg: str) -> bool:
    norm = _normalize_id_token(seg)
    if not norm:
        return False
    if len(norm) >= 12 and norm.isdigit() and _is_valid_yyyymmdd(norm[:8]):
        return True
    return bool(_TIMESTAMP_LIKE_SEG_RE.match(norm))


def _is_strong_student_id(
    seg: str, roster_by_num: dict[str, dict] | None = None
) -> bool:
    norm = _normalize_id_token(seg)
    if not norm:
        return False
    if roster_by_num and norm.lower() in roster_by_num:
        return True
    if not _STRONG_STUDENT_ID_RE.match(norm):
        return False
    if _NON_STUDENT_ID_PREFIX_RE.match(norm):
        return False
    if len(norm) >= 12 and norm.isdigit() and _is_valid_yyyymmdd(norm[:8]):
        return False
    return True


def _is_plausible_student_name(raw_name: str) -> bool:
    """Return True if raw_name looks like a real student name rather than a timestamp/number/camera tag."""
    norm = _normalize_id_token(raw_name)
    core = _TRAILING_PAGE_RE.sub("", norm).strip()
    if not core:
        return False
    # Reject numeric / timestamp-like tails (e.g. "224059", "224059_HDR", "10-04_22-40-59", "1")
    if core[0].isdigit():
        return False
    # Must contain at least one Unicode letter (Kanji, Kana, Latin, etc.)
    if not any(unicodedata.category(ch).startswith("L") for ch in core):
        return False
    # Reject pure camera / page / technical ASCII tags
    if _NON_NAME_SUFFIX_RE.match(core):
        return False
    return True


def _match_id_and_name(
    seg: str, roster_by_num: dict[str, dict] | None = None
) -> tuple[str, str] | None:
    norm = _normalize_id_token(seg)
    if _is_timestamp_or_camera_seg(norm):
        return None
    for pattern in (_ID_NAME_RE, _ID_DIRECT_JP_RE):
        m = pattern.match(norm)
        if m:
            s_num = m.group(1).strip()
            s_name = m.group(2).strip()
            if (
                s_name
                and _is_strong_student_id(s_num, roster_by_num)
                and _is_plausible_student_name(s_name)
            ):
                return s_num, s_name
    return None


# Trailing page suffix on filename-based student names (e.g. "24FI070_山田太郎_1" or "24FI070_山田太郎 (2)")
_TRAILING_PAGE_RE = re.compile(r"(?:[_\-\s　]+(?:p|page)?\d+|\s*\(\d+\))$", re.IGNORECASE)


def _parse_student_from_filename(
    filename: str, roster_by_num: dict[str, dict] | None = None
) -> tuple[str, str, str] | None:
    """Fallback parser for Moodle/Classroom flat filenames like '24FI070_山田太郎.pdf' or '24FI070.pdf' (with roster)."""
    if not filename:
        return None
    stem = filename.rsplit(".", 1)[0].strip() if "." in filename else filename.strip()
    if not stem:
        return None
    matched = _match_id_and_name(stem, roster_by_num=roster_by_num)
    if matched:
        s_num, raw_name = matched
        clean_name = _TRAILING_PAGE_RE.sub("", raw_name).strip() or raw_name
        label = f"{s_num}_{clean_name}"
        return label, s_num, clean_name

    # If a subject roster is registered, also match ID-only filenames like "24FI070.pdf" or "24FI070_1.jpg"
    if roster_by_num:
        cand = _normalize_id_token(_TRAILING_PAGE_RE.sub("", stem).strip() or stem)
        r_entry = roster_by_num.get(cand.lower())
        if r_entry:
            s_num = r_entry["student_number"]
            s_name = r_entry.get("full_name", "")
            label = f"{s_num}_{s_name}" if s_name else s_num
            return label, s_num, s_name
    return None


def parse_student_from_relpath(
    relpath: str, roster_by_num: dict[str, dict] | None = None
) -> tuple[str, str, str] | None:
    """Extract (label, student_number, full_name) from an image's original_relpath or filename.

    Supports both Box-style folders (01/24FI070_山田太郎/...) and flat Moodle/Classroom filenames
    (24FI070_山田太郎.pdf or roster-matched 24FI070.pdf). Returns None when no reliable student can be inferred.
    """
    if not relpath:
        return None

    # Strip PDF page suffix (#p01) and normalize macOS NFD Japanese characters to NFC
    base_rel = unicodedata.normalize("NFC", relpath).split("#", 1)[0].replace("\\", "/")
    parts = [p.strip() for p in base_rel.split("/") if p.strip()]
    if not parts:
        return None

    final_filename = parts[-1]
    if len(parts) < 2:
        # Flat standalone file: try extracting "<student_number>_<name>" or roster ID from filename stem
        return _parse_student_from_filename(final_filename, roster_by_num=roster_by_num)

    dir_parts = parts[:-1]  # Exclude final filename

    # Separate folders before the first inner .zip vs the inner .zip itself
    pre_zip_dirs: list[str] = []
    first_zip_stem: str | None = None
    for seg in dir_parts:
        if seg.lower().endswith(".zip"):
            first_zip_stem = seg[:-4].strip()
            break
        pre_zip_dirs.append(seg)

    # 1. Highest priority: folder matching "<student_number>_<name>" or "<student_number><JapaneseName>"
    for seg in reversed(pre_zip_dirs):
        matched = _match_id_and_name(seg, roster_by_num=roster_by_num)
        if matched:
            s_num, s_name = matched
            return seg, s_num, s_name

    # 2. Folder matching an exact student_number in the registered subject roster (e.g. "24FI070/回答.zip/img.jpg")
    if roster_by_num:
        for seg in reversed(pre_zip_dirs):
            norm_seg = _normalize_id_token(seg)
            if norm_seg.lower() in roster_by_num:
                r_entry = roster_by_num[norm_seg.lower()]
                s_num = r_entry["student_number"]
                s_name = r_entry.get("full_name", "")
                label = f"{s_num}_{s_name}" if s_name else s_num
                return label, s_num, s_name

    # 3. Inner ZIP filename itself matching "<student_number>_<name>.zip" or exact roster ID
    if first_zip_stem:
        matched = _match_id_and_name(first_zip_stem, roster_by_num=roster_by_num)
        if matched:
            s_num, s_name = matched
            return first_zip_stem, s_num, s_name
        if roster_by_num:
            norm_stem = _normalize_id_token(first_zip_stem)
            if norm_stem.lower() in roster_by_num:
                r_entry = roster_by_num[norm_stem.lower()]
                s_num = r_entry["student_number"]
                s_name = r_entry.get("full_name", "")
                label = f"{s_num}_{s_name}" if s_name else s_num
                return label, s_num, s_name

    # 4. Pure student-ID folder above an inner ZIP or image (e.g. "24FI070/回答.zip/photo.jpg" -> "24FI070" beats "回答.zip"!)
    for seg in reversed(pre_zip_dirs):
        norm_seg = _normalize_id_token(seg)
        if _is_strong_student_id(norm_seg, roster_by_num):
            return norm_seg, norm_seg, ""

    # 5. Filename itself matching "<student_number>_<name>.ext" or exact roster ID (e.g. "01/24FI070.pdf")
    from_file = _parse_student_from_filename(final_filename, roster_by_num=roster_by_num)
    if from_file:
        return from_file

    # 6. Box-style "01/<student_folder>/..." (>= 2 folder levels before zip/image)
    if len(pre_zip_dirs) >= 2:
        seg = pre_zip_dirs[-1]
        if _is_timestamp_or_camera_seg(seg):
            return None
        norm_seg = _normalize_id_token(seg)
        s_num = norm_seg if _PURE_ID_RE.match(norm_seg) and _is_strong_student_id(norm_seg, roster_by_num) else ""
        return seg, s_num, ""

    # 7. Inner ZIP inside a single non-ID root folder (e.g. "01/山田太郎.zip/img.png")
    if first_zip_stem:
        if _is_timestamp_or_camera_seg(first_zip_stem):
            return None
        norm_stem = _normalize_id_token(first_zip_stem)
        s_num = norm_stem if _PURE_ID_RE.match(norm_stem) and _is_strong_student_id(norm_stem, roster_by_num) else ""
        return first_zip_stem, s_num, ""

    # 8. Single folder above file (e.g. "山田太郎/img.png"): defer common-root check to batch level
    if len(pre_zip_dirs) == 1:
        seg = pre_zip_dirs[0]
        if _is_timestamp_or_camera_seg(seg):
            return None
        norm_seg = _normalize_id_token(seg)
        s_num = norm_seg if _PURE_ID_RE.match(norm_seg) and _is_strong_student_id(norm_seg, roster_by_num) else ""
        return seg, s_num, ""

    return None


def build_auto_assignment_preview(
    conn: sqlite3.Connection, roster_students: list[dict] | None = None
) -> dict:
    """Group all unassigned images by inferred student folder/filename for user review."""
    roster_by_num: dict[str, dict] = {}
    if roster_students:
        for r in roster_students:
            s_num = _normalize_id_token(r.get("student_number") or "")
            if s_num:
                roster_by_num[s_num.lower()] = {
                    "student_number": s_num,
                    "full_name": (r.get("full_name") or "").strip(),
                }

    unassigned_rows = conn.execute(
        """
        SELECT i.id, i.original_zip, i.original_relpath, i.original_filename, i.sha256
        FROM images i
        LEFT JOIN answer_images ai ON ai.image_id = i.id
        WHERE ai.image_id IS NULL
        """
    ).fetchall()

    existing_students = conn.execute(
        "SELECT id, label, student_number, full_name FROM students"
    ).fetchall()
    by_number = {
        _normalize_id_token(s["student_number"]).lower(): s
        for s in existing_students
        if s["student_number"]
    }
    by_label = {s["label"].lower(): s for s in existing_students}

    # Detect if every single-folder item shares one common root folder (like "01/loose.png")
    parsed_entries: list[tuple[sqlite3.Row, tuple[str, str, str] | None]] = []
    single_folder_labels: set[str] = set()
    multi_folder_seen = False

    for r in unassigned_rows:
        parsed = parse_student_from_relpath(r["original_relpath"], roster_by_num=roster_by_num or None)
        parsed_entries.append((r, parsed))
        base_rel = (r["original_relpath"] or "").split("#", 1)[0].replace("\\", "/")
        seg_count = len([p for p in base_rel.split("/") if p.strip()])
        if seg_count >= 3:
            multi_folder_seen = True
        elif seg_count == 2 and parsed is not None:
            single_folder_labels.add(parsed[0])

    # Avoid misclassifying loose files inside a container root folder (like "01/foo.png" or "submissions/20261004_224059.jpg")
    # as a student named "01" or "submissions"
    root_folders_to_skip: set[str] = set()
    for r, parsed in parsed_entries:
        base_rel = (r["original_relpath"] or "").split("#", 1)[0].replace("\\", "/")
        parts = [p.strip() for p in base_rel.split("/") if p.strip()]
        if len(parts) >= 3:
            if not _match_id_and_name(parts[0], roster_by_num) and not _is_strong_student_id(parts[0], roster_by_num):
                root_folders_to_skip.add(parts[0])
        elif len(parts) == 2 and parsed is not None and parsed[0] != parts[0]:
            # Another file under parts[0] matched via its filename -> parts[0] is a container folder, not a student
            if not _match_id_and_name(parts[0], roster_by_num) and not _is_strong_student_id(parts[0], roster_by_num):
                root_folders_to_skip.add(parts[0])
    if not multi_folder_seen and len(single_folder_labels) == 1 and len(unassigned_rows) > 1:
        # All images sit directly in one single folder with no student subfolders (unless ID+Name or strong ID)
        sole = next(iter(single_folder_labels))
        if not _match_id_and_name(sole, roster_by_num) and not _is_strong_student_id(sole, roster_by_num):
            root_folders_to_skip.add(sole)

    grouped: dict[str, dict] = {}
    unmatched: list[dict] = []

    for r, parsed in parsed_entries:
        if parsed is None or (
            parsed[0] in root_folders_to_skip
            and not _match_id_and_name(parsed[0], roster_by_num)
            and not _is_strong_student_id(parsed[1], roster_by_num)
        ):
            unmatched.append(
                {
                    "id": r["id"],
                    "original_zip": r["original_zip"],
                    "original_relpath": r["original_relpath"],
                    "original_filename": r["original_filename"],
                }
            )
            continue

        label, s_num, s_name = parsed
        # Enrich missing full_name from the subject roster when student_number matches
        if s_num and s_num.lower() in roster_by_num:
            r_entry = roster_by_num[s_num.lower()]
            if not s_name and r_entry["full_name"]:
                s_name = r_entry["full_name"]
                if _normalize_id_token(label).lower() == s_num.lower():
                    label = f"{r_entry['student_number']}_{s_name}"
        key = s_num.lower() if s_num else label.lower()
        if key not in grouped:
            matched_stu = (
                by_number.get(s_num.lower()) if s_num else None
            ) or by_label.get(label.lower())
            grouped[key] = {
                "key": key,
                "label": matched_stu["label"] if matched_stu else label,
                "student_number": matched_stu["student_number"] if matched_stu else s_num,
                "full_name": (matched_stu["full_name"] or s_name) if matched_stu else s_name,
                "existing_student_id": matched_stu["id"] if matched_stu else None,
                "items": [],
            }
        grouped[key]["items"].append(r)

    groups: list[dict] = []
    skipped_zip_duplicates = 0
    for g in grouped.values():
        # If a student uploaded BOTH loose images AND a ZIP containing the exact same images,
        # skip the redundant inner-ZIP duplicate copies automatically while keeping the loose images.
        loose_hashes = {
            x["sha256"]
            for x in g["items"]
            if ".zip/" not in (x["original_relpath"] or "").replace("\\", "/").lower()
        }
        filtered_items = []
        for x in g["items"]:
            rel_norm = (x["original_relpath"] or "").replace("\\", "/").lower()
            if ".zip/" in rel_norm and x["sha256"] in loose_hashes:
                skipped_zip_duplicates += 1
                continue
            filtered_items.append(x)

        sorted_items = sorted(
            filtered_items,
            key=lambda x: (
                natural_sort_key(x["original_relpath"]),
                natural_sort_key(x["original_filename"]),
                x["id"],
            ),
        )
        groups.append(
            {
                "key": g["key"],
                "label": g["label"],
                "student_number": g["student_number"],
                "full_name": g["full_name"],
                "existing_student_id": g["existing_student_id"],
                "image_count": len(sorted_items),
                "image_ids": [x["id"] for x in sorted_items],
                "sample_files": [x["original_filename"] for x in sorted_items[:3]],
            }
        )

    groups.sort(
        key=lambda x: (
            natural_sort_key(x["student_number"] or x["label"]),
            natural_sort_key(x["label"]),
        )
    )

    return {
        "total_unassigned": len(unassigned_rows),
        "matched_images": sum(g["image_count"] for g in groups),
        "group_count": len(groups),
        "groups": groups,
        "skipped_zip_duplicates": skipped_zip_duplicates,
        "unmatched_count": len(unmatched),
        "unmatched": unmatched,
    }


def apply_auto_assignment(
    conn: sqlite3.Connection,
    *,
    question_id: str | None = None,
    all_questions: bool = False,
    create_default_question: bool = False,
    roster_students: list[dict] | None = None,
) -> dict:
    """Create missing students and batch-assign detected unassigned images in natural order.

    When `all_questions=True` (or `question_id == "__ALL__"`), each student's images are shared
    across ALL questions in the project so multi-question handwritten sheets can be graded smoothly.
    """
    preview = build_auto_assignment_preview(conn, roster_students=roster_students)
    if not preview["groups"]:
        return {
            "created_students": 0,
            "assigned_images": 0,
            "updated_answers": 0,
            "unmatched_count": preview["unmatched_count"],
            "question_ids": [],
        }

    use_all = all_questions or question_id == "__ALL__"
    ts = now_iso()
    target_qids: list[str] = []
    created_question = False

    with transaction(conn):
        if use_all:
            q_rows = conn.execute(
                "SELECT id FROM questions ORDER BY sort_order ASC, created_at ASC, id ASC"
            ).fetchall()
            target_qids = [r["id"] for r in q_rows]
            if not target_qids:
                if create_default_question:
                    qid = new_id("qst")
                    conn.execute(
                        """
                        INSERT INTO questions (
                            id, name, prompt, max_score_x100, model_answer, rubric,
                            reference_info, sort_order, created_at, updated_at
                        ) VALUES (?, '問1', '', 2000, '', '', '', 0, ?, ?)
                        """,
                        (qid, ts, ts),
                    )
                    target_qids = [qid]
                    created_question = True
                else:
                    raise ValueError("設問がまだありません。先に設問を作成してください。")
        elif question_id:
            if not conn.execute("SELECT 1 FROM questions WHERE id = ?", (question_id,)).fetchone():
                raise ValueError("指定された設問が見つかりません。")
            target_qids = [question_id]
        elif create_default_question:
            q_rows = conn.execute(
                "SELECT id FROM questions ORDER BY sort_order ASC, created_at ASC, id ASC"
            ).fetchall()
            if q_rows:
                target_qids = [r["id"] for r in q_rows]
            else:
                qid = new_id("qst")
                conn.execute(
                    """
                    INSERT INTO questions (
                        id, name, prompt, max_score_x100, model_answer, rubric,
                        reference_info, sort_order, created_at, updated_at
                    ) VALUES (?, '問1', '', 2000, '', '', '', 0, ?, ?)
                    """,
                    (qid, ts, ts),
                )
                target_qids = [qid]
                created_question = True
        else:
            raise ValueError("割り当て先の設問を選択してください。")

        max_stu_order = conn.execute(
            "SELECT COALESCE(MAX(sort_order), -1) FROM students"
        ).fetchone()[0]
        already_graded = has_any_graded_answers(conn)

        created_students = 0
        assigned_image_ids: set[str] = set()
        updated_answers = 0

        for g in preview["groups"]:
            sid = g["existing_student_id"]
            if not sid:
                max_stu_order += 1
                sid = new_id("stu")
                conn.execute(
                    """
                    INSERT INTO students (id, label, student_number, full_name, sort_order, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sid, g["label"], g["student_number"], g["full_name"], max_stu_order, ts, ts),
                )
                created_students += 1
            elif g["full_name"]:
                # Enrich existing ID-only student record if roster/folder now provides full_name
                cur_stu = conn.execute(
                    "SELECT label, student_number, full_name FROM students WHERE id = ?",
                    (sid,),
                ).fetchone()
                if cur_stu and not (cur_stu["full_name"] or "").strip():
                    new_lbl = cur_stu["label"]
                    if g["student_number"] and _normalize_id_token(new_lbl).lower() == _normalize_id_token(g["student_number"]).lower():
                        new_lbl = f"{g['student_number']}_{g['full_name']}"
                    conn.execute(
                        "UPDATE students SET label = ?, full_name = ?, updated_at = ? WHERE id = ?",
                        (new_lbl, g["full_name"], ts, sid),
                    )

            # Filter to images that are still unassigned to any student
            unassigned_ids = [
                iid
                for iid in g["image_ids"]
                if not conn.execute("SELECT 1 FROM answer_images WHERE image_id = ?", (iid,)).fetchone()
            ]
            if not unassigned_ids:
                continue

            for qid in target_qids:
                ans_row = conn.execute(
                    "SELECT id FROM answers WHERE student_id = ? AND question_id = ?",
                    (sid, qid),
                ).fetchone()
                if ans_row:
                    aid = ans_row["id"]
                else:
                    aid = new_id("ans")
                    conn.execute(
                        """
                        INSERT INTO answers (id, student_id, question_id, grade_mark, score_x100, status, comment, hold_reason, updated_at)
                        VALUES (?, ?, ?, '', NULL, 'ungraded', '', '', ?)
                        """,
                        (aid, sid, qid, ts),
                    )

                max_page = conn.execute(
                    "SELECT COALESCE(MAX(page_order), -1) FROM answer_images WHERE answer_id = ?",
                    (aid,),
                ).fetchone()[0]

                added_here = 0
                for iid in unassigned_ids:
                    already = conn.execute(
                        "SELECT 1 FROM answer_images WHERE answer_id = ? AND image_id = ?",
                        (aid, iid),
                    ).fetchone()
                    if already:
                        continue
                    max_page += 1
                    conn.execute(
                        "INSERT INTO answer_images (answer_id, image_id, page_order) VALUES (?, ?, ?)",
                        (aid, iid, max_page),
                    )
                    assigned_image_ids.add(iid)
                    added_here += 1

                if added_here > 0:
                    updated_answers += 1

        if created_students > 0 and not already_graded:
            resort_students_naturally(conn)
        touch_project(conn, ts)

    return {
        "created_students": created_students,
        "assigned_images": len(assigned_image_ids),
        "updated_answers": updated_answers,
        "unmatched_count": preview["unmatched_count"],
        "question_ids": target_qids,
        "created_question": created_question,
    }
