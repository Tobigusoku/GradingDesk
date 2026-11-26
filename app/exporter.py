"""CSV (UTF-8 BOM) and XLSX export with formula-injection protection."""

from __future__ import annotations

import csv
from datetime import datetime
import io
from pathlib import Path
import re
import unicodedata

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from .config import GRADE_MARK_LABELS, STATUS_LABELS
from .db import (
    db_session,
    fetch_answers,
    get_project_stats,
    natural_sort_key,
    project_dir_for,
    validate_safe_id,
)
from .images import atomic_write_bytes
from .roster import load_subject_roster
from .scores import format_score_x100, score_x100_to_number

EXPORT_COLUMNS = [
    "project_id",
    "project_name",
    "student_id",
    "student_label",
    "student_number",
    "question_id",
    "question_name",
    "grade_mark",
    "score",
    "max_score",
    "status",
    "comment",
    "hold_reason",
    "source_files",
    "updated_at",
]

_FORMULA_START_CHARS = ("=", "+", "-", "@")
_CONTROL_START_CHARS = ("\t", "\r", "\n")


def needs_formula_escape(text: str) -> bool:
    """Return True if a spreadsheet application could interpret `text` as a formula."""
    if not text:
        return False
    if text[0] in _FORMULA_START_CHARS or text[0] in _CONTROL_START_CHARS:
        return True
    stripped = text.lstrip(" \t\r\n")
    if stripped and stripped[0] in _FORMULA_START_CHARS:
        return True
    return False


def sanitize_csv_string(value: str) -> str:
    """Prevent CSV formula injection on user-derived string fields."""
    if not isinstance(value, str):
        return ""
    if needs_formula_escape(value):
        return "'" + value
    return value


def _unique_export_path(exports_dir: Path, project_id: str, ext: str) -> Path:
    exports_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = f"grades_{project_id}_{stamp}"
    candidate = exports_dir / f"{base}.{ext}"
    counter = 1
    while candidate.exists():
        candidate = exports_dir / f"{base}_{counter}.{ext}"
        counter += 1
    return candidate


def _format_source_files(images: list[dict]) -> str:
    parts: list[str] = []
    for img in images:
        if img["original_zip"]:
            parts.append(f"{img['original_zip']}/{img['original_relpath']}")
        else:
            parts.append(img["original_filename"])
    return "; ".join(parts)


def get_export_summary(projects_dir: Path, project_id: str) -> dict:
    with db_session(projects_dir, project_id) as conn:
        meta = conn.execute("SELECT id, name FROM project_meta LIMIT 1").fetchone()
        stats = get_project_stats(conn)
        return {
            "project_id": meta["id"],
            "project_name": meta["name"],
            "total_answers": stats["total_answers"],
            "graded": stats["graded"],
            "ungraded": stats["ungraded"],
            "hold": stats["hold"],
            "unassigned_images": stats["unassigned_images"],
        }


def _collect_export_rows(projects_dir: Path, project_id: str) -> tuple[dict, list[dict]]:
    with db_session(projects_dir, project_id) as conn:
        meta = conn.execute("SELECT id, name FROM project_meta LIMIT 1").fetchone()
        q_order = {
            r["id"]: idx
            for idx, r in enumerate(
                conn.execute(
                    "SELECT id FROM questions ORDER BY sort_order ASC, created_at ASC, id ASC"
                ).fetchall()
            )
        }
        answers = fetch_answers(conn, sort_mode="by_question")
        # Always export rows strictly sorted by question order, then student_number natural ascending order
        answers.sort(
            key=lambda a: (
                q_order.get(a["question_id"], 10**9),
                natural_sort_key(
                    _normalize_student_number(a.get("student_number") or "")
                    or _normalize_student_number(a.get("student_label") or "")
                ),
                natural_sort_key(a.get("student_label") or ""),
                a["id"],
            )
        )
        return {"id": meta["id"], "name": meta["name"]}, answers


def export_project(projects_dir: Path, project_id: str, fmt: str) -> dict:
    """Export all project answers to CSV or XLSX without overwriting existing files."""
    fmt_lower = (fmt or "").lower()
    if fmt_lower not in ("csv", "xlsx"):
        raise ValueError("出力形式は csv または xlsx を指定してください。")

    meta, answers = _collect_export_rows(projects_dir, project_id)
    pdir = project_dir_for(projects_dir, project_id)
    exports_dir = pdir / "exports"
    dest = _unique_export_path(exports_dir, project_id, fmt_lower)

    if fmt_lower == "csv":
        text_buf = io.StringIO(newline="")
        writer = csv.writer(text_buf, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
        writer.writerow(EXPORT_COLUMNS)
        for ans in answers:
            source_files = _format_source_files(ans["images"])
            score_str = format_score_x100(ans["score_x100"])
            max_score_str = format_score_x100(ans["max_score_x100"])
            writer.writerow(
                [
                    meta["id"],
                    sanitize_csv_string(meta["name"]),
                    ans["student_id"],
                    sanitize_csv_string(ans["student_label"]),
                    sanitize_csv_string(ans["student_number"]),
                    ans["question_id"],
                    sanitize_csv_string(ans["question_name"]),
                    GRADE_MARK_LABELS.get(ans.get("grade_mark", ""), ""),
                    score_str,  # Never string-escaped; blank if unentered, '0' if 0
                    max_score_str,
                    STATUS_LABELS.get(ans["status"], ans["status"]),
                    sanitize_csv_string(ans["comment"]),
                    sanitize_csv_string(ans["hold_reason"]),
                    sanitize_csv_string(source_files),
                    ans["updated_at"],
                ]
            )
        raw_bytes = text_buf.getvalue().encode("utf-8-sig")
        atomic_write_bytes(dest, raw_bytes)
    else:
        wb = Workbook()
        ws = wb.active
        ws.title = "採点結果"

        # Header row
        for col_idx, col_name in enumerate(EXPORT_COLUMNS, start=1):
            cell = ws.cell(row=1, column=col_idx)
            cell.value = col_name
            cell.data_type = "s"

        # Data rows
        for row_idx, ans in enumerate(answers, start=2):
            source_files = _format_source_files(ans["images"])
            row_values: list[tuple[object, bool]] = [
                # (value, is_numeric)
                (meta["id"], False),
                (meta["name"], False),
                (ans["student_id"], False),
                (ans["student_label"], False),
                (ans["student_number"], False),
                (ans["question_id"], False),
                (ans["question_name"], False),
                (GRADE_MARK_LABELS.get(ans.get("grade_mark", ""), ""), False),
                (score_x100_to_number(ans["score_x100"]), True),
                (score_x100_to_number(ans["max_score_x100"]), True),
                (STATUS_LABELS.get(ans["status"], ans["status"]), False),
                (ans["comment"], False),
                (ans["hold_reason"], False),
                (source_files, False),
                (ans["updated_at"], False),
            ]
            for col_idx, (val, is_numeric) in enumerate(row_values, start=1):
                cell = ws.cell(row=row_idx, column=col_idx)
                if is_numeric:
                    cell.value = val  # None produces a blank cell; 0 produces numeric 0
                else:
                    text = "" if val is None else str(val)
                    cell.value = text
                    # Force string type AFTER assignment so '=...' is never stored as formula ('f')
                    cell.data_type = "s"
                    cell.number_format = "@"
                    if needs_formula_escape(text):
                        cell.quotePrefix = True

        buf = io.BytesIO()
        wb.save(buf)
        atomic_write_bytes(dest, buf.getvalue())

    return {
        "filename": dest.name,
        "format": fmt_lower,
        "row_count": len(answers),
        "size_bytes": dest.stat().st_size,
        "path": str(dest),
    }


def _unique_combined_export_path(combined_dir: Path, ext: str, suffix: str = "") -> Path:
    combined_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    tag = f"_{suffix}" if suffix else ""
    base = f"combined_grades{tag}_{stamp}"
    candidate = combined_dir / f"{base}.{ext}"
    counter = 1
    while candidate.exists():
        candidate = combined_dir / f"{base}_{counter}.{ext}"
        counter += 1
    return candidate


def _write_xlsx_text_cell(ws, row: int, col: int, value: str) -> object:
    text = "" if value is None else str(value)
    cell = ws.cell(row=row, column=col)
    cell.value = text
    cell.data_type = "s"
    cell.number_format = "@"
    if needs_formula_escape(text):
        cell.quotePrefix = True
    return cell


_FW_ALNUM_TRANS = str.maketrans(
    "０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ",
    "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
)
_PURE_ID_RE = re.compile(r"^[A-Za-z0-9]{4,20}$")


def _normalize_student_number(raw: str) -> str:
    return unicodedata.normalize("NFC", raw or "").translate(_FW_ALNUM_TRANS).strip()


def _collect_combined_dataset(data_dir: Path, project_ids: list[str]) -> dict:
    """Load and merge multiple projects by student_number (fallback: student_label).

    If all selected projects share a subject that has a registered roster, students are seeded
    and ordered by that roster (including 0-submission students). Unsubmitted sessions are filled
    with numeric 0 while incomplete (ungraded/hold) sessions stay blank with a note in 未確定メモ.
    """
    if not project_ids:
        raise ValueError("まとめて出力する課題を1件以上選択してください。")

    projects_dir = data_dir / "projects"
    rosters_dir = data_dir / "rosters"

    # Deduplicate preserving order
    unique_pids: list[str] = []
    seen: set[str] = set()
    for pid in project_ids:
        validate_safe_id(pid, "課題ID")
        if pid not in seen:
            seen.add(pid)
            unique_pids.append(pid)

    project_blocks: list[dict] = []
    students_merged: dict[str, dict] = {}
    subject_names_seen: set[str] = set()
    warnings_summary = {
        "total_ungraded": 0,
        "total_hold": 0,
        "total_unassigned_images": 0,
    }

    # First peek subject_names so we can seed roster students in exact roster order
    raw_loaded: list[tuple[sqlite3.Row, list, list, list]] = []
    for pid in unique_pids:
        with db_session(projects_dir, pid) as conn:
            meta = conn.execute(
                "SELECT id, subject_name, name, total_max_score_x100, auto_equal_points FROM project_meta LIMIT 1"
            ).fetchone()
            stats = get_project_stats(conn)
            warnings_summary["total_ungraded"] += stats["ungraded"]
            warnings_summary["total_hold"] += stats["hold"]
            warnings_summary["total_unassigned_images"] += stats["unassigned_images"]

            questions = conn.execute(
                "SELECT id, name, max_score_x100 FROM questions ORDER BY sort_order ASC, created_at ASC, id ASC"
            ).fetchall()
            students = conn.execute(
                "SELECT id, label, student_number, full_name FROM students ORDER BY sort_order ASC, created_at ASC, id ASC"
            ).fetchall()
            answers = fetch_answers(conn, sort_mode="by_question")
            subject_names_seen.add((meta["subject_name"] or "").strip())
            raw_loaded.append((meta, questions, students, answers))

    has_roster = False
    if len(subject_names_seen) == 1:
        common_subject = next(iter(subject_names_seen))
        roster_data = load_subject_roster(rosters_dir, common_subject)
        roster_list = roster_data.get("students") or []
        if roster_list:
            has_roster = True
            for r_idx, rs in enumerate(roster_list):
                s_num = _normalize_student_number(rs.get("student_number") or "")
                s_name = (rs.get("full_name") or "").strip()
                if not s_num:
                    continue
                key = f"num:{s_num.lower()}"
                students_merged[key] = {
                    "key": key,
                    "student_number": s_num,
                    "display_name": s_name or s_num,
                    "has_full_name": bool(s_name),
                    "label": f"{s_num}_{s_name}" if s_name else s_num,
                    "in_roster": True,
                    "roster_index": r_idx,
                }

    for meta, questions, students, answers in raw_loaded:
        stu_id_to_key: dict[str, str] = {}
        for s in students:
            s_num = _normalize_student_number(s["student_number"] or "")
            s_label = (s["label"] or "").strip()
            s_name = (s["full_name"] or "").strip()
            # If student_number is empty but label itself is a pure alphanumeric ID, treat it as the ID key
            if not s_num:
                norm_lbl = _normalize_student_number(s_label)
                if _PURE_ID_RE.match(norm_lbl):
                    s_num = norm_lbl
            key = f"num:{s_num.lower()}" if s_num else f"lbl:{s_label.lower()}"
            stu_id_to_key[s["id"]] = key
            if key not in students_merged:
                students_merged[key] = {
                    "key": key,
                    "student_number": s_num,
                    "display_name": s_name or s_label,
                    "has_full_name": bool(s_name),
                    "label": s_label,
                    "in_roster": False,
                    "roster_index": None,
                }
            else:
                if s_num and not students_merged[key]["student_number"]:
                    students_merged[key]["student_number"] = s_num
                if s_name and not students_merged[key]["has_full_name"]:
                    students_merged[key]["display_name"] = s_name
                    students_merged[key]["has_full_name"] = True

        # Map (student_key, question_id) -> answer
        ans_by_stu: dict[str, dict[str, dict]] = {}
        for ans in answers:
            key = stu_id_to_key.get(ans["student_id"])
            if not key:
                continue
            ans_by_stu.setdefault(key, {})[ans["question_id"]] = ans

        q_list = [
            {"id": q["id"], "name": q["name"], "max_score_x100": q["max_score_x100"]}
            for q in questions
        ]
        project_blocks.append(
            {
                "id": meta["id"],
                "name": meta["name"],
                "questions": q_list,
                "total_max_score_x100": meta["total_max_score_x100"],
                "auto_equal_points": bool(meta["auto_equal_points"]),
                "max_total_x100": sum(q["max_score_x100"] for q in q_list),
                "ans_by_stu": ans_by_stu,
            }
        )

    # Order projects naturally by name (e.g. 第1回, 第2回, ..., 第10回)
    project_blocks.sort(key=lambda p: (natural_sort_key(p["name"]), p["id"]))

    if has_roster:
        ordered_students = sorted(
            students_merged.values(),
            key=lambda s: (
                0 if s.get("in_roster") else 1,
                natural_sort_key(s["student_number"] or s["display_name"]),
                natural_sort_key(s["display_name"]),
            ),
        )
    else:
        ordered_students = sorted(
            students_merged.values(),
            key=lambda s: (
                natural_sort_key(s["student_number"] or s["display_name"]),
                natural_sort_key(s["display_name"]),
            ),
        )

    # Compute per-student, per-project exact integer totals & notes
    rows: list[dict] = []
    for stu in ordered_students:
        key = stu["key"]
        per_project: list[dict] = []
        notes: list[str] = []
        if has_roster and not stu.get("in_roster"):
            notes.append("名簿外")
        for pb in project_blocks:
            q_answers = pb["ans_by_stu"].get(key, {})
            if not q_answers:
                # Unsubmitted session -> fill total with numeric 0
                per_project.append(
                    {
                        "total_x100": 0,
                        "status_note": "",
                        "q_answers": {},
                        "combined_comment": "",
                    }
                )
                continue

            has_ungraded = False
            has_hold = False
            has_missing_score = False
            sum_x100 = 0
            comments: list[str] = []

            for q in pb["questions"]:
                ans = q_answers.get(q["id"])
                if not ans:
                    continue
                if ans["comment"]:
                    if len(pb["questions"]) > 1:
                        comments.append(f"[{q['name']}] {ans['comment']}")
                    else:
                        comments.append(ans["comment"])
                if ans["status"] == "ungraded":
                    has_ungraded = True
                elif ans["status"] == "hold":
                    has_hold = True
                elif ans["score_x100"] is None:
                    has_missing_score = True
                else:
                    sum_x100 += ans["score_x100"]

            status_parts = []
            if has_ungraded:
                status_parts.append("未採点あり")
            if has_hold:
                status_parts.append("保留あり")
            if has_missing_score:
                status_parts.append("得点未入力あり")

            if status_parts:
                # Never fabricate a confirmed total when any item in the session is unconfirmed
                note_txt = f"{pb['name']}:{'/'.join(status_parts)}"
                notes.append(note_txt)
                total_x100 = None
            else:
                # Avoid ±0.01 rounding drift when all N equal-weighted questions received full marks (e.g. 20/3 * 3)
                if (
                    pb["auto_equal_points"]
                    and len(pb["questions"]) > 0
                    and len(q_answers) == len(pb["questions"])
                    and all(
                        q_answers.get(q["id"]) is not None
                        and q_answers[q["id"]]["score_x100"] == q["max_score_x100"]
                        for q in pb["questions"]
                    )
                ):
                    total_x100 = pb["total_max_score_x100"]
                elif pb["auto_equal_points"] and sum_x100 > pb["total_max_score_x100"]:
                    total_x100 = pb["total_max_score_x100"]
                else:
                    total_x100 = sum_x100

            per_project.append(
                {
                    "total_x100": total_x100,
                    "status_note": "/".join(status_parts),
                    "q_answers": q_answers,
                    "combined_comment": "\n".join(comments),
                }
            )

        rows.append(
            {
                "student": stu,
                "per_project": per_project,
                "notes": "; ".join(notes),
            }
        )

    return {
        "projects": project_blocks,
        "rows": rows,
        "warnings": warnings_summary,
    }


def export_combined_projects(
    data_dir: Path,
    project_ids: list[str],
    fmt: str,
    *,
    mode: str = "summary",
) -> dict:
    """Export multiple projects into one combined XLSX (2 sheets: summary + question breakdown) or CSV."""
    fmt_lower = (fmt or "").lower()
    if fmt_lower not in ("xlsx", "csv"):
        raise ValueError("出力形式は xlsx または csv を指定してください。")
    if mode not in ("summary", "detail"):
        mode = "summary"

    dataset = _collect_combined_dataset(data_dir, project_ids)
    projects = dataset["projects"]
    rows = dataset["rows"]

    combined_dir = data_dir / "combined_exports"
    suffix = mode if fmt_lower == "csv" else ""
    dest = _unique_combined_export_path(combined_dir, fmt_lower, suffix=suffix)

    if fmt_lower == "csv":
        text_buf = io.StringIO(newline="")
        writer = csv.writer(text_buf, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")

        if mode == "summary":
            header = ["学籍番号", "氏名"] + [p["name"] for p in projects] + ["未確定メモ"]
            writer.writerow(header)
            for row in rows:
                stu = row["student"]
                csv_row = [
                    sanitize_csv_string(stu["student_number"]),
                    sanitize_csv_string(stu["display_name"]),
                ]
                for pp in row["per_project"]:
                    csv_row.append(format_score_x100(pp["total_x100"]))
                csv_row.append(sanitize_csv_string(row["notes"]))
                writer.writerow(csv_row)
        else:
            header = ["学籍番号", "氏名"]
            for p in projects:
                for q in p["questions"]:
                    header.append(f"{p['name']}_{q['name']}")
                header.append(f"{p['name']}_合計")
                header.append(f"{p['name']}_コメント")
            header.append("未確定メモ")
            writer.writerow(header)

            for row in rows:
                stu = row["student"]
                csv_row = [
                    sanitize_csv_string(stu["student_number"]),
                    sanitize_csv_string(stu["display_name"]),
                ]
                for p, pp in zip(projects, row["per_project"]):
                    for q in p["questions"]:
                        ans = pp["q_answers"].get(q["id"])
                        val = format_score_x100(ans["score_x100"]) if ans else ""
                        csv_row.append(val)
                    csv_row.append(format_score_x100(pp["total_x100"]))
                    csv_row.append(sanitize_csv_string(pp["combined_comment"]))
                csv_row.append(sanitize_csv_string(row["notes"]))
                writer.writerow(csv_row)

        atomic_write_bytes(dest, text_buf.getvalue().encode("utf-8-sig"))
    else:
        wb = Workbook()
        header_font = Font(bold=True)
        group_fill = PatternFill(start_color="E8F0FE", end_color="E8F0FE", fill_type="solid")
        sub_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
        center = Alignment(horizontal="center", vertical="center")

        # ------------------------------------------------------------------
        # Sheet 1: 各回合計 (Clean per-session score summary)
        # ------------------------------------------------------------------
        ws_sum = wb.active
        ws_sum.title = "各回合計"

        sum_headers = ["学籍番号", "氏名"] + [p["name"] for p in projects] + ["未確定メモ"]
        for c_idx, h in enumerate(sum_headers, start=1):
            cell = _write_xlsx_text_cell(ws_sum, 1, c_idx, h)
            cell.font = header_font
            cell.fill = group_fill

        for r_idx, row in enumerate(rows, start=2):
            stu = row["student"]
            _write_xlsx_text_cell(ws_sum, r_idx, 1, stu["student_number"])
            _write_xlsx_text_cell(ws_sum, r_idx, 2, stu["display_name"])
            for p_idx, pp in enumerate(row["per_project"]):
                ws_sum.cell(row=r_idx, column=3 + p_idx).value = score_x100_to_number(
                    pp["total_x100"]
                )
            _write_xlsx_text_cell(ws_sum, r_idx, 3 + len(projects), row["notes"])

        # ------------------------------------------------------------------
        # Sheet 2: 設問別内訳 (Grouped 2-row merged header per project)
        # ------------------------------------------------------------------
        ws_det = wb.create_sheet(title="設問別内訳")

        # Fixed columns A & B merged vertically across rows 1-2
        for c_idx, label in [(1, "学籍番号"), (2, "氏名")]:
            cell = _write_xlsx_text_cell(ws_det, 1, c_idx, label)
            cell.font = header_font
            cell.fill = group_fill
            cell.alignment = center
            ws_det.merge_cells(start_row=1, start_column=c_idx, end_row=2, end_column=c_idx)

        col_cursor = 3
        project_col_spans: list[tuple[int, int]] = []
        for p in projects:
            start_col = col_cursor
            q_count = len(p["questions"])
            span = q_count + 2  # each question + 合計 + コメント
            end_col = start_col + span - 1
            project_col_spans.append((start_col, end_col))

            grp_cell = _write_xlsx_text_cell(ws_det, 1, start_col, p["name"])
            grp_cell.font = header_font
            grp_cell.fill = group_fill
            grp_cell.alignment = center
            if end_col > start_col:
                ws_det.merge_cells(
                    start_row=1, start_column=start_col, end_row=1, end_column=end_col
                )

            for offset, q in enumerate(p["questions"]):
                sc = _write_xlsx_text_cell(ws_det, 2, start_col + offset, q["name"])
                sc.font = header_font
                sc.fill = sub_fill
                sc.alignment = center

            tot_h = _write_xlsx_text_cell(ws_det, 2, start_col + q_count, "合計")
            tot_h.font = header_font
            tot_h.fill = sub_fill
            tot_h.alignment = center

            cmt_h = _write_xlsx_text_cell(ws_det, 2, start_col + q_count + 1, "コメント")
            cmt_h.font = header_font
            cmt_h.fill = sub_fill
            cmt_h.alignment = center

            col_cursor = end_col + 1

        note_col = col_cursor
        note_h = _write_xlsx_text_cell(ws_det, 1, note_col, "未確定メモ")
        note_h.font = header_font
        note_h.fill = group_fill
        note_h.alignment = center
        ws_det.merge_cells(start_row=1, start_column=note_col, end_row=2, end_column=note_col)

        for r_idx, row in enumerate(rows, start=3):
            stu = row["student"]
            _write_xlsx_text_cell(ws_det, r_idx, 1, stu["student_number"])
            _write_xlsx_text_cell(ws_det, r_idx, 2, stu["display_name"])

            for p, pp, (start_col, _end_col) in zip(
                projects, row["per_project"], project_col_spans
            ):
                q_count = len(p["questions"])
                for offset, q in enumerate(p["questions"]):
                    ans = pp["q_answers"].get(q["id"])
                    val = score_x100_to_number(ans["score_x100"]) if ans else None
                    ws_det.cell(row=r_idx, column=start_col + offset).value = val

                ws_det.cell(row=r_idx, column=start_col + q_count).value = (
                    score_x100_to_number(pp["total_x100"])
                )
                _write_xlsx_text_cell(
                    ws_det, r_idx, start_col + q_count + 1, pp["combined_comment"]
                )

            _write_xlsx_text_cell(ws_det, r_idx, note_col, row["notes"])

        buf = io.BytesIO()
        wb.save(buf)
        atomic_write_bytes(dest, buf.getvalue())

    return {
        "filename": dest.name,
        "format": fmt_lower,
        "mode": mode,
        "project_count": len(projects),
        "project_names": [p["name"] for p in projects],
        "student_count": len(rows),
        "size_bytes": dest.stat().st_size,
        "path": str(dest),
        "warnings": dataset["warnings"],
    }
