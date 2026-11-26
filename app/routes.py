"""REST API and UI routes for local_grader."""

from __future__ import annotations

from pathlib import Path
import re
import sqlite3

from flask import Blueprint, current_app, jsonify, render_template, request, send_file

from .auto_map import apply_auto_assignment, build_auto_assignment_preview
from .backup import (
    BackupValidationError,
    create_project_backup,
    list_project_backups,
    restore_project_backup,
)
from .config import APP_VERSION, AppConfig, VALID_GRADE_MARKS, VALID_STATUSES
from .db import (
    compute_equal_score_x100,
    create_project,
    db_session,
    delete_project,
    fetch_answers,
    find_equal_recalc_conflicts,
    get_project_stats,
    get_project_summary,
    has_any_graded_answers,
    list_projects,
    natural_sort_key,
    new_id,
    now_iso,
    project_dir_for,
    resort_students_naturally,
    touch_project,
    transaction,
    validate_safe_id,
)
from .exporter import export_combined_projects, export_project, get_export_summary
from .images import (
    ImageValidationError,
    atomic_write_bytes,
    ensure_display_image,
    ensure_thumbnail,
    validate_image_bytes,
)
from .importer import import_uploaded_files
from .roster import (
    compute_project_submission_status,
    delete_subject_roster,
    enrich_project_students_from_roster,
    list_subject_rosters,
    load_subject_roster,
    normalize_student_number,
    parse_roster_file,
    parse_roster_text,
    save_subject_roster,
    sync_subject_projects_with_roster,
)
from .scores import (
    ScoreValidationError,
    format_score_x100,
    parse_max_score_x100,
    parse_score_x100,
)

bp = Blueprint("main", __name__)

_SAFE_FILENAME_RE = re.compile(r"^[a-zA-Z0-9._-]{1,128}$")


def _cfg() -> AppConfig:
    return current_app.config["APP_CONFIG"]


def _json_error(message: str, status: int = 400, **extra):
    payload = {"error": message, **extra}
    return jsonify(payload), status


def _validate_download_filename(filename: str) -> str:
    if not filename or not _SAFE_FILENAME_RE.match(filename) or ".." in filename:
        raise ValueError("不正なファイル名です。")
    return filename


def _serialize_question(row: sqlite3.Row, ref_images: list[dict]) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "prompt": row["prompt"],
        "max_score": format_score_x100(row["max_score_x100"]),
        "max_score_x100": row["max_score_x100"],
        "model_answer": row["model_answer"],
        "rubric": row["rubric"],
        "reference_info": row["reference_info"],
        "sort_order": row["sort_order"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "ref_images": ref_images,
    }


def _fetch_questions(conn: sqlite3.Connection) -> list[dict]:
    q_rows = conn.execute(
        "SELECT * FROM questions ORDER BY sort_order ASC, created_at ASC, id ASC"
    ).fetchall()
    ref_rows = conn.execute(
        "SELECT * FROM question_ref_images ORDER BY sort_order ASC, created_at ASC, id ASC"
    ).fetchall()
    refs_by_q: dict[str, list[dict]] = {}
    for r in ref_rows:
        refs_by_q.setdefault(r["question_id"], []).append(
            {
                "id": r["id"],
                "question_id": r["question_id"],
                "original_filename": r["original_filename"],
                "sha256": r["sha256"],
                "size_bytes": r["size_bytes"],
                "width": r["width"],
                "height": r["height"],
                "sort_order": r["sort_order"],
                "created_at": r["created_at"],
            }
        )
    return [_serialize_question(q, refs_by_q.get(q["id"], [])) for q in q_rows]


def _fetch_students(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM students ORDER BY sort_order ASC, created_at ASC, id ASC"
    ).fetchall()
    return [
        {
            "id": r["id"],
            "label": r["label"],
            "student_number": r["student_number"],
            "full_name": r["full_name"],
            "sort_order": r["sort_order"],
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]


def _fetch_preset_comments(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM preset_comments ORDER BY sort_order ASC, created_at ASC, id ASC"
    ).fetchall()
    return [
        {
            "id": r["id"],
            "text": r["text"],
            "sort_order": r["sort_order"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Entrypoint & System Info
# ---------------------------------------------------------------------------


@bp.route("/")
def index():
    return render_template(
        "index.html",
        csrf_token=current_app.config["CSRF_TOKEN"],
        app_version=APP_VERSION,
        asset_version=current_app.config["INSTANCE_ID"],
    )


@bp.route("/api/health")
def health():
    return jsonify(
        {
            "ok": True,
            "version": APP_VERSION,
            "instance_id": current_app.config["INSTANCE_ID"],
        }
    )


@bp.route("/api/system/info")
def system_info():
    cfg = _cfg()
    return jsonify(
        {
            "version": APP_VERSION,
            "host": cfg.host,
            "port": cfg.port,
            "data_dir": str(cfg.data_dir),
            "projects_dir": str(cfg.projects_dir),
            "limits": {
                "max_file_bytes": cfg.max_file_bytes,
                "max_import_files": cfg.max_import_files,
                "max_import_total_bytes": cfg.max_import_total_bytes,
                "max_pdf_pages": cfg.max_pdf_pages,
            },
        }
    )


# ---------------------------------------------------------------------------
# Projects
# ---------------------------------------------------------------------------


@bp.route("/api/projects", methods=["GET"])
def api_list_projects():
    cfg = _cfg()
    return jsonify(
        {
            "projects": list_projects(cfg.projects_dir),
            "rosters": list_subject_rosters(cfg.rosters_dir),
        }
    )


# ---------------------------------------------------------------------------
# Subject Rosters & Submission Status
# ---------------------------------------------------------------------------


@bp.route("/api/rosters", methods=["GET"])
def api_get_roster():
    cfg = _cfg()
    subject_name = request.args.get("subject_name", "")
    roster = load_subject_roster(cfg.rosters_dir, subject_name)
    return jsonify({"roster": roster})


@bp.route("/api/rosters", methods=["PUT"])
def api_save_roster():
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    subject_name = str(body.get("subject_name") or "").strip()
    if "students" in body and isinstance(body["students"], list):
        students = body["students"]
    else:
        text = str(body.get("text") or "")
        students = parse_roster_text(text)

    if not students:
        return _json_error("有効な学籍番号が1件も見つかりませんでした。入力形式を確認してください。", 400)

    saved = save_subject_roster(cfg.rosters_dir, subject_name, students)
    sync_subject_projects_with_roster(cfg.projects_dir, subject_name, saved["students"])
    return jsonify({"roster": saved, "rosters": list_subject_rosters(cfg.rosters_dir)})


@bp.route("/api/rosters/upload", methods=["POST"])
def api_upload_roster():
    cfg = _cfg()
    file_obj = request.files.get("file")
    if file_obj is None:
        return _json_error("名簿ファイル（CSV / XLSX）を選択してください。", 400)
    subject_name = str(request.form.get("subject_name") or "").strip()
    raw_bytes = file_obj.read(cfg.max_file_bytes + 1)
    if len(raw_bytes) > cfg.max_file_bytes:
        return _json_error("ファイルサイズ上限を超えています。", 400)

    try:
        students = parse_roster_file(file_obj.filename or "roster.csv", raw_bytes)
    except ValueError as exc:
        return _json_error(str(exc), 400)

    if not students:
        return _json_error("ファイルから有効な学生名簿を読み取れませんでした。", 400)

    saved = save_subject_roster(cfg.rosters_dir, subject_name, students)
    sync_subject_projects_with_roster(cfg.projects_dir, subject_name, saved["students"])
    return jsonify({"roster": saved, "rosters": list_subject_rosters(cfg.rosters_dir)})


@bp.route("/api/rosters", methods=["DELETE"])
def api_delete_roster():
    cfg = _cfg()
    subject_name = request.args.get("subject_name", "")
    deleted = delete_subject_roster(cfg.rosters_dir, subject_name)
    return jsonify({"deleted": deleted, "rosters": list_subject_rosters(cfg.rosters_dir)})


@bp.route("/api/projects/<project_id>/submission-status", methods=["GET"])
def api_project_submission_status(project_id: str):
    cfg = _cfg()
    try:
        with db_session(cfg.projects_dir, project_id) as conn:
            meta = conn.execute("SELECT subject_name FROM project_meta LIMIT 1").fetchone()
            subject_name = (meta["subject_name"] or "").strip() if meta else ""
            roster = load_subject_roster(cfg.rosters_dir, subject_name)
            if roster["students"]:
                enrich_project_students_from_roster(conn, roster["students"])
            status = compute_project_submission_status(conn, roster["students"])
            status["subject_name"] = subject_name
            students = _fetch_students(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return jsonify({"submission_status": status, "students": students})


@bp.route("/api/projects", methods=["POST"])
def api_create_project():
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    subject_name = str(body.get("subject_name") or "").strip()
    is_demo = bool(body.get("is_demo", False))
    auto_equal_points = bool(body.get("auto_equal_points", True))
    total_raw = body.get("total_max_score", "20")
    try:
        total_max_score_x100 = parse_max_score_x100(total_raw)
        proj = create_project(
            cfg.projects_dir,
            name,
            subject_name=subject_name,
            is_demo=is_demo,
            total_max_score_x100=total_max_score_x100,
            auto_equal_points=auto_equal_points,
        )
    except (ValueError, ScoreValidationError) as exc:
        return _json_error(str(exc), 400)
    return jsonify({"project": proj}), 201


@bp.route("/api/projects/<project_id>", methods=["GET"])
def api_get_project(project_id: str):
    cfg = _cfg()
    try:
        summary = get_project_summary(cfg.projects_dir, project_id)
        roster = load_subject_roster(cfg.rosters_dir, summary.get("subject_name", ""))
        with db_session(cfg.projects_dir, project_id) as conn:
            if roster["students"]:
                enrich_project_students_from_roster(conn, roster["students"])
            students = _fetch_students(conn)
            questions = _fetch_questions(conn)
            preset_comments = _fetch_preset_comments(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)

    return jsonify(
        {
            "project": summary,
            "students": students,
            "questions": questions,
            "preset_comments": preset_comments,
            "roster_students": roster["students"],
            "project_dir": str(project_dir_for(cfg.projects_dir, project_id)),
        }
    )


@bp.route("/api/projects/<project_id>", methods=["PATCH"])
def api_update_project(project_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    try:
        with db_session(cfg.projects_dir, project_id) as conn:
            meta = conn.execute("SELECT * FROM project_meta LIMIT 1").fetchone()
            if meta is None:
                return _json_error("プロジェクトが見つかりません。", 404)

            name = (body.get("name", meta["name"]) or "").strip()
            if not name:
                return _json_error("課題名を入力してください。", 400)

            cur_subject = meta["subject_name"] if "subject_name" in meta.keys() else ""
            subject_name = str(body.get("subject_name", cur_subject) or "").strip()

            if "total_max_score" in body:
                try:
                    new_total_x100 = parse_max_score_x100(body.get("total_max_score"))
                except ScoreValidationError as exc:
                    return _json_error(str(exc), 400)
            else:
                new_total_x100 = meta["total_max_score_x100"]

            new_auto_equal = (
                bool(body.get("auto_equal_points"))
                if "auto_equal_points" in body
                else bool(meta["auto_equal_points"])
            )

            q_count = conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
            if new_auto_equal and q_count > 0:
                per_q_x100 = compute_equal_score_x100(new_total_x100, q_count)
                conflicts = find_equal_recalc_conflicts(conn, per_q_x100)
                if conflicts:
                    return _json_error(
                        f"均等配点（1問 {format_score_x100(per_q_x100)}点）を超える既存得点が{len(conflicts)}件あるため変更できません。先に対象答案の得点を修正してください。",
                        409,
                        conflicts=conflicts,
                    )
            else:
                per_q_x100 = None

            with transaction(conn):
                ts = now_iso()
                conn.execute(
                    """
                    UPDATE project_meta
                    SET name = ?, subject_name = ?, total_max_score_x100 = ?, auto_equal_points = ?, updated_at = ?
                    """,
                    (name, subject_name, new_total_x100, 1 if new_auto_equal else 0, ts),
                )
                if per_q_x100 is not None:
                    conn.execute(
                        "UPDATE questions SET max_score_x100 = ?, updated_at = ?",
                        (per_q_x100, ts),
                    )
            if subject_name != cur_subject:
                roster = load_subject_roster(cfg.rosters_dir, subject_name)
                if roster["students"]:
                    enrich_project_students_from_roster(conn, roster["students"])
            questions = _fetch_questions(conn)
        summary = get_project_summary(cfg.projects_dir, project_id)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return jsonify({"project": summary, "questions": questions})


@bp.route("/api/projects/<project_id>", methods=["DELETE"])
def api_delete_project(project_id: str):
    cfg = _cfg()
    try:
        delete_project(cfg.projects_dir, project_id)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return jsonify({"deleted": True, "project_id": project_id})


# ---------------------------------------------------------------------------
# Students
# ---------------------------------------------------------------------------


@bp.route("/api/projects/<project_id>/students", methods=["POST"])
def api_create_student(project_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    label = (body.get("label") or "").strip()
    if not label:
        return _json_error("学生の識別ラベルを入力してください。", 400)
    student_number = str(body.get("student_number") or "").strip()
    full_name = str(body.get("full_name") or "").strip()

    try:
        with db_session(cfg.projects_dir, project_id) as conn:
            meta = conn.execute("SELECT subject_name FROM project_meta LIMIT 1").fetchone()
            subject_name = (meta["subject_name"] or "").strip() if meta else ""
            roster = load_subject_roster(cfg.rosters_dir, subject_name)
            if roster["students"]:
                lookup_num = normalize_student_number(student_number or label)
                matched_r = next(
                    (
                        r
                        for r in roster["students"]
                        if normalize_student_number(r.get("student_number") or "").lower()
                        == lookup_num.lower()
                    ),
                    None,
                )
                if matched_r:
                    if not student_number:
                        student_number = matched_r["student_number"]
                    if not full_name and matched_r.get("full_name"):
                        full_name = matched_r["full_name"]
                    if (
                        full_name
                        and normalize_student_number(label).lower()
                        == matched_r["student_number"].lower()
                    ):
                        label = f"{matched_r['student_number']}_{full_name}"

            max_order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) FROM students"
            ).fetchone()[0]
            already_graded = has_any_graded_answers(conn)
            sid = new_id("stu")
            ts = now_iso()
            with transaction(conn):
                conn.execute(
                    """
                    INSERT INTO students (id, label, student_number, full_name, sort_order, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sid, label, student_number, full_name, max_order + 1, ts, ts),
                )
                if not already_graded:
                    resort_students_naturally(conn)
                touch_project(conn, ts)
            students = _fetch_students(conn)
            stats = get_project_stats(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)

    created = next(s for s in students if s["id"] == sid)
    return jsonify({"student": created, "students": students, "stats": stats}), 201


@bp.route("/api/projects/<project_id>/students/<student_id>", methods=["PATCH"])
def api_update_student(project_id: str, student_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    try:
        validate_safe_id(student_id, "学生ID")
        with db_session(cfg.projects_dir, project_id) as conn:
            row = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
            if row is None:
                return _json_error("指定された学生が見つかりません。", 404)
            label = (body.get("label", row["label"]) or "").strip()
            if not label:
                return _json_error("学生の識別ラベルは必須です。", 400)
            student_number = str(body.get("student_number", row["student_number"]) or "").strip()
            full_name = str(body.get("full_name", row["full_name"]) or "").strip()
            ts = now_iso()
            with transaction(conn):
                conn.execute(
                    """
                    UPDATE students
                    SET label = ?, student_number = ?, full_name = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (label, student_number, full_name, ts, student_id),
                )
                touch_project(conn, ts)
            students = _fetch_students(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return jsonify({"students": students})


@bp.route("/api/projects/<project_id>/students/reorder", methods=["POST"])
def api_reorder_students(project_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    student_ids = body.get("student_ids")
    if not isinstance(student_ids, list):
        return _json_error("student_ids を配列で指定してください。", 400)
    try:
        with db_session(cfg.projects_dir, project_id) as conn:
            with transaction(conn):
                for idx, sid in enumerate(student_ids):
                    conn.execute(
                        "UPDATE students SET sort_order = ? WHERE id = ?",
                        (idx, sid),
                    )
                touch_project(conn)
            students = _fetch_students(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return jsonify({"students": students})


@bp.route("/api/projects/<project_id>/students/<student_id>", methods=["DELETE"])
def api_delete_student(project_id: str, student_id: str):
    cfg = _cfg()
    confirm = request.args.get("confirm") == "true"
    try:
        validate_safe_id(student_id, "学生ID")
        with db_session(cfg.projects_dir, project_id) as conn:
            row = conn.execute("SELECT * FROM students WHERE id = ?", (student_id,)).fetchone()
            if row is None:
                return _json_error("指定された学生が見つかりません。", 404)
            graded_cnt = conn.execute(
                """
                SELECT COUNT(*) FROM answers
                WHERE student_id = ? AND (status != 'ungraded' OR grade_mark != '' OR score_x100 IS NOT NULL OR comment != '')
                """,
                (student_id,),
            ).fetchone()[0]
            if graded_cnt > 0 and not confirm:
                return _json_error(
                    f"この学生には採点データ（{graded_cnt}件）が紐付いています。削除を確認してください。",
                    409,
                    requires_confirmation=True,
                )
            with transaction(conn):
                conn.execute("DELETE FROM students WHERE id = ?", (student_id,))
                touch_project(conn)
            students = _fetch_students(conn)
            stats = get_project_stats(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return jsonify({"students": students, "stats": stats})


# ---------------------------------------------------------------------------
# Questions & Reference Images
# ---------------------------------------------------------------------------


@bp.route("/api/projects/<project_id>/questions", methods=["POST"])
def api_create_question(project_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        return _json_error("設問名を入力してください。", 400)

    raw_max = body.get("max_score")
    explicit_max = raw_max is not None and str(raw_max).strip() != ""

    prompt = str(body.get("prompt") or "")
    model_answer = str(body.get("model_answer") or "")
    rubric = str(body.get("rubric") or "")
    reference_info = str(body.get("reference_info") or "")

    try:
        with db_session(cfg.projects_dir, project_id) as conn:
            meta = conn.execute(
                "SELECT total_max_score_x100, auto_equal_points FROM project_meta LIMIT 1"
            ).fetchone()
            auto_equal = bool(meta["auto_equal_points"]) if meta else False
            total_max_x100 = meta["total_max_score_x100"] if meta else 2000

            existing_count = conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
            recalc_all = auto_equal and not explicit_max

            if recalc_all:
                max_score_x100 = compute_equal_score_x100(total_max_x100, existing_count + 1)
                conflicts = find_equal_recalc_conflicts(conn, max_score_x100)
                if conflicts:
                    return _json_error(
                        f"問題追加後の均等配点（1問 {format_score_x100(max_score_x100)}点）を超える既存得点が{len(conflicts)}件あります。先に対象答案の得点を修正するか、均等配分をOFFにしてください。",
                        409,
                        conflicts=conflicts,
                    )
            else:
                try:
                    max_score_x100 = parse_max_score_x100(raw_max)
                except ScoreValidationError as exc:
                    return _json_error(str(exc), 400)

            max_order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) FROM questions"
            ).fetchone()[0]
            qid = new_id("qst")
            ts = now_iso()
            with transaction(conn):
                conn.execute(
                    """
                    INSERT INTO questions (
                        id, name, prompt, max_score_x100, model_answer, rubric,
                        reference_info, sort_order, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        qid,
                        name,
                        prompt,
                        max_score_x100,
                        model_answer,
                        rubric,
                        reference_info,
                        max_order + 1,
                        ts,
                        ts,
                    ),
                )
                if recalc_all:
                    conn.execute(
                        "UPDATE questions SET max_score_x100 = ?, updated_at = ?",
                        (max_score_x100, ts),
                    )
                touch_project(conn, ts)
            questions = _fetch_questions(conn)
            stats = get_project_stats(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)

    created = next(q for q in questions if q["id"] == qid)
    return jsonify({"question": created, "questions": questions, "stats": stats}), 201


@bp.route("/api/projects/<project_id>/questions/bulk", methods=["POST"])
def api_bulk_create_questions(project_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    try:
        count = int(body.get("count", 0))
    except (TypeError, ValueError):
        return _json_error("問題数は 1〜50 の整数で指定してください。", 400)
    if count < 1 or count > 50:
        return _json_error("問題数は 1〜50 の範囲で指定してください。", 400)

    prefix = (body.get("prefix") or "問").strip() or "問"

    try:
        with db_session(cfg.projects_dir, project_id) as conn:
            meta = conn.execute(
                "SELECT total_max_score_x100, auto_equal_points FROM project_meta LIMIT 1"
            ).fetchone()
            auto_equal = bool(meta["auto_equal_points"]) if meta else True
            total_max_x100 = meta["total_max_score_x100"] if meta else 2000

            existing_rows = conn.execute("SELECT name, sort_order FROM questions").fetchall()
            existing_names = {r["name"] for r in existing_rows}
            existing_count = len(existing_rows)
            new_total_q = existing_count + count

            per_q_x100 = compute_equal_score_x100(total_max_x100, new_total_q)
            if auto_equal:
                conflicts = find_equal_recalc_conflicts(conn, per_q_x100)
                if conflicts:
                    return _json_error(
                        f"問題追加後の均等配点（1問 {format_score_x100(per_q_x100)}点）を超える既存得点が{len(conflicts)}件あります。",
                        409,
                        conflicts=conflicts,
                    )

            max_order = max((r["sort_order"] for r in existing_rows), default=-1)
            ts = now_iso()
            next_num = 1
            with transaction(conn):
                for _ in range(count):
                    while f"{prefix}{next_num}" in existing_names:
                        next_num += 1
                    qname = f"{prefix}{next_num}"
                    existing_names.add(qname)
                    next_num += 1
                    max_order += 1
                    conn.execute(
                        """
                        INSERT INTO questions (
                            id, name, prompt, max_score_x100, model_answer, rubric,
                            reference_info, sort_order, created_at, updated_at
                        ) VALUES (?, ?, '', ?, '', '', '', ?, ?, ?)
                        """,
                        (new_id("qst"), qname, per_q_x100, max_order, ts, ts),
                    )
                if auto_equal:
                    conn.execute(
                        "UPDATE questions SET max_score_x100 = ?, updated_at = ?",
                        (per_q_x100, ts),
                    )
                touch_project(conn, ts)
            questions = _fetch_questions(conn)
            stats = get_project_stats(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)

    return jsonify({"questions": questions, "stats": stats}), 201


@bp.route("/api/projects/<project_id>/questions/<question_id>", methods=["DELETE"])
def api_delete_question(project_id: str, question_id: str):
    cfg = _cfg()
    confirm = request.args.get("confirm") == "true"
    try:
        validate_safe_id(question_id, "設問ID")
        with db_session(cfg.projects_dir, project_id) as conn:
            row = conn.execute("SELECT id FROM questions WHERE id = ?", (question_id,)).fetchone()
            if row is None:
                return _json_error("指定された設問が見つかりません。", 404)
            graded_cnt = conn.execute(
                """
                SELECT COUNT(*) FROM answers
                WHERE question_id = ? AND (status != 'ungraded' OR grade_mark != '' OR score_x100 IS NOT NULL OR comment != '')
                """,
                (question_id,),
            ).fetchone()[0]
            if graded_cnt > 0 and not confirm:
                return _json_error(
                    f"この設問には採点データ（{graded_cnt}件）が紐付いています。削除を確認してください。",
                    409,
                    requires_confirmation=True,
                )

            meta = conn.execute(
                "SELECT total_max_score_x100, auto_equal_points FROM project_meta LIMIT 1"
            ).fetchone()
            auto_equal = bool(meta["auto_equal_points"]) if meta else False
            total_max_x100 = meta["total_max_score_x100"] if meta else 2000

            ts = now_iso()
            with transaction(conn):
                conn.execute("DELETE FROM questions WHERE id = ?", (question_id,))
                rem_count = conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
                if auto_equal and rem_count > 0:
                    new_max = compute_equal_score_x100(total_max_x100, rem_count)
                    conn.execute(
                        "UPDATE questions SET max_score_x100 = ?, updated_at = ?",
                        (new_max, ts),
                    )
                touch_project(conn, ts)
            questions = _fetch_questions(conn)
            stats = get_project_stats(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return jsonify({"questions": questions, "stats": stats})


@bp.route("/api/projects/<project_id>/questions/<question_id>", methods=["PATCH"])
def api_update_question(project_id: str, question_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    try:
        validate_safe_id(question_id, "設問ID")
        with db_session(cfg.projects_dir, project_id) as conn:
            row = conn.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
            if row is None:
                return _json_error("指定された設問が見つかりません。", 404)

            name = (body.get("name", row["name"]) or "").strip()
            if not name:
                return _json_error("設問名は必須です。", 400)

            if "max_score" in body:
                try:
                    new_max_x100 = parse_max_score_x100(body.get("max_score"))
                except ScoreValidationError as exc:
                    return _json_error(str(exc), 400)
            else:
                new_max_x100 = row["max_score_x100"]

            # Never silently truncate existing scores if max_score is lowered
            if new_max_x100 < row["max_score_x100"]:
                conflicts = conn.execute(
                    """
                    SELECT a.id, a.score_x100, a.status, s.label AS student_label
                    FROM answers a
                    JOIN students s ON s.id = a.student_id
                    WHERE a.question_id = ? AND a.score_x100 IS NOT NULL AND a.score_x100 > ?
                    ORDER BY s.sort_order ASC
                    """,
                    (question_id, new_max_x100),
                ).fetchall()
                if conflicts:
                    conflict_list = [
                        {
                            "answer_id": c["id"],
                            "student_label": c["student_label"],
                            "score": format_score_x100(c["score_x100"]),
                            "status": c["status"],
                        }
                        for c in conflicts
                    ]
                    return _json_error(
                        f"新しい満点（{format_score_x100(new_max_x100)}）を超える既存得点が{len(conflict_list)}件あるため変更できません。先に対象答案の得点を修正してください。",
                        409,
                        conflicts=conflict_list,
                    )

            prompt = str(body.get("prompt", row["prompt"]))
            model_answer = str(body.get("model_answer", row["model_answer"]))
            rubric = str(body.get("rubric", row["rubric"]))
            reference_info = str(body.get("reference_info", row["reference_info"]))
            ts = now_iso()

            with transaction(conn):
                conn.execute(
                    """
                    UPDATE questions
                    SET name = ?, prompt = ?, max_score_x100 = ?, model_answer = ?,
                        rubric = ?, reference_info = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        name,
                        prompt,
                        new_max_x100,
                        model_answer,
                        rubric,
                        reference_info,
                        ts,
                        question_id,
                    ),
                )
                touch_project(conn, ts)
            questions = _fetch_questions(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)

    updated = next(q for q in questions if q["id"] == question_id)
    return jsonify({"question": updated, "questions": questions})


@bp.route("/api/projects/<project_id>/questions/reorder", methods=["POST"])
def api_reorder_questions(project_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    question_ids = body.get("question_ids")
    if not isinstance(question_ids, list):
        return _json_error("question_ids を配列で指定してください。", 400)
    try:
        with db_session(cfg.projects_dir, project_id) as conn:
            with transaction(conn):
                for idx, qid in enumerate(question_ids):
                    conn.execute(
                        "UPDATE questions SET sort_order = ? WHERE id = ?",
                        (idx, qid),
                    )
                touch_project(conn)
            questions = _fetch_questions(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return jsonify({"questions": questions})


@bp.route("/api/projects/<project_id>/questions/<question_id>/ref-images", methods=["POST"])
def api_upload_question_ref_images(project_id: str, question_id: str):
    cfg = _cfg()
    files = request.files.getlist("files")
    if not files:
        return _json_error("参考画像（PNG / JPG / HEIC / WEBP）を選択してください。", 400)

    try:
        validate_safe_id(question_id, "設問ID")
        pdir = project_dir_for(cfg.projects_dir, project_id)
        ref_dir = pdir / "ref_assets"
        ref_dir.mkdir(parents=True, exist_ok=True)

        added: list[dict] = []
        errors: list[dict] = []

        with db_session(cfg.projects_dir, project_id) as conn:
            q_exists = conn.execute(
                "SELECT 1 FROM questions WHERE id = ?", (question_id,)
            ).fetchone()
            if not q_exists:
                return _json_error("指定された設問が見つかりません。", 404)

            max_order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) FROM question_ref_images WHERE question_id = ?",
                (question_id,),
            ).fetchone()[0]

            for f in files:
                orig_name = Path(f.filename or "ref.png").name
                data = f.read(cfg.max_file_bytes + 1)
                if len(data) > cfg.max_file_bytes:
                    errors.append({"source": orig_name, "reason": "ファイルサイズ上限を超えています。"})
                    continue
                try:
                    width, height, sha256_hex, stored_ext = validate_image_bytes(data)
                except ImageValidationError as exc:
                    errors.append({"source": orig_name, "reason": str(exc)})
                    continue

                rid = new_id("ref")
                stored = f"{rid}{stored_ext}"
                dest = ref_dir / stored
                ts = now_iso()
                max_order += 1

                atomic_write_bytes(dest, data)
                try:
                    with transaction(conn):
                        conn.execute(
                            """
                            INSERT INTO question_ref_images (
                                id, question_id, stored_filename, original_filename,
                                sha256, size_bytes, width, height, sort_order, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                rid,
                                question_id,
                                stored,
                                orig_name,
                                sha256_hex,
                                len(data),
                                width,
                                height,
                                max_order,
                                ts,
                            ),
                        )
                        touch_project(conn, ts)
                except Exception:
                    dest.unlink(missing_ok=True)
                    raise
                added.append({"id": rid, "original_filename": orig_name})

            questions = _fetch_questions(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)

    status_code = 201 if added else 400
    return jsonify({"added": added, "errors": errors, "questions": questions}), status_code


@bp.route(
    "/api/projects/<project_id>/questions/<question_id>/ref-images/<ref_id>",
    methods=["DELETE"],
)
def api_delete_question_ref_image(project_id: str, question_id: str, ref_id: str):
    cfg = _cfg()
    try:
        validate_safe_id(question_id, "設問ID")
        validate_safe_id(ref_id, "参考画像ID")
        pdir = project_dir_for(cfg.projects_dir, project_id)
        with db_session(cfg.projects_dir, project_id) as conn:
            row = conn.execute(
                "SELECT stored_filename FROM question_ref_images WHERE id = ? AND question_id = ?",
                (ref_id, question_id),
            ).fetchone()
            if row is None:
                return _json_error("参考画像が見つかりません。", 404)
            stored = row["stored_filename"]
            with transaction(conn):
                conn.execute("DELETE FROM question_ref_images WHERE id = ?", (ref_id,))
                touch_project(conn)
            questions = _fetch_questions(conn)
        ref_path = (pdir / "ref_assets" / stored).resolve()
        if ref_path.is_relative_to((pdir / "ref_assets").resolve()):
            ref_path.unlink(missing_ok=True)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return jsonify({"questions": questions})


@bp.route("/api/projects/<project_id>/ref-images/<ref_id>", methods=["GET"])
def api_serve_ref_image(project_id: str, ref_id: str):
    cfg = _cfg()
    try:
        validate_safe_id(ref_id, "参考画像ID")
        pdir = project_dir_for(cfg.projects_dir, project_id)
        with db_session(cfg.projects_dir, project_id) as conn:
            row = conn.execute(
                "SELECT stored_filename FROM question_ref_images WHERE id = ?",
                (ref_id,),
            ).fetchone()
            if row is None:
                return _json_error("参考画像が見つかりません。", 404)
            stored = row["stored_filename"]
        ref_dir = (pdir / "ref_assets").resolve()
        target = (ref_dir / stored).resolve()
        if not target.is_relative_to(ref_dir) or not target.is_file():
            return _json_error("参考画像ファイルが存在しません。", 404)
        serve_path, mimetype = ensure_display_image(target, pdir / "display")
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    resp = send_file(serve_path, mimetype=mimetype)
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


# ---------------------------------------------------------------------------
# Images & Import
# ---------------------------------------------------------------------------


@bp.route("/api/projects/<project_id>/import", methods=["POST"])
def api_import_files(project_id: str):
    cfg = _cfg()
    files = request.files.getlist("files")
    if not files:
        return _json_error("取り込む画像（PNG / JPG / HEIC / WEBP）・PDF または ZIPファイルを選択してください。", 400)

    max_pdf_pages: int | None = None
    raw_pdf_limit = (request.form.get("max_pdf_pages") or "").strip()
    if raw_pdf_limit != "":
        try:
            max_pdf_pages = int(raw_pdf_limit)
        except ValueError:
            return _json_error("PDFページ上限は 0〜200 の整数で指定してください。", 400)
        if max_pdf_pages < 0 or max_pdf_pages > 200:
            return _json_error("PDFページ上限は 0〜200 の整数で指定してください。", 400)

    uploads = [(f.filename or "unnamed", f.stream) for f in files]
    try:
        report = import_uploaded_files(cfg, project_id, uploads, max_pdf_pages=max_pdf_pages)
        with db_session(cfg.projects_dir, project_id) as conn:
            stats = get_project_stats(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)

    return jsonify({"report": report, "stats": stats})


@bp.route("/api/projects/<project_id>/images", methods=["GET"])
def api_list_images(project_id: str):
    cfg = _cfg()
    assignment_filter = request.args.get("filter", "all")
    sort_by = request.args.get("sort", "natural")

    try:
        with db_session(cfg.projects_dir, project_id) as conn:
            img_rows = conn.execute(
                """
                SELECT
                    i.*,
                    (SELECT COUNT(*) FROM images i2 WHERE i2.sha256 = i.sha256) AS duplicate_group_size
                FROM images i
                """
            ).fetchall()
            link_rows = conn.execute(
                """
                SELECT
                    ai.image_id,
                    ai.answer_id,
                    ai.page_order,
                    a.student_id,
                    a.question_id,
                    a.status AS answer_status,
                    s.label AS student_label,
                    q.name AS question_name,
                    q.sort_order AS q_sort_order
                FROM answer_images ai
                JOIN answers a ON a.id = ai.answer_id
                JOIN students s ON s.id = a.student_id
                JOIN questions q ON q.id = a.question_id
                ORDER BY q.sort_order ASC, q.created_at ASC, ai.page_order ASC
                """
            ).fetchall()
            stats = get_project_stats(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)

    links_by_img: dict[str, list[dict]] = {}
    for lr in link_rows:
        links_by_img.setdefault(lr["image_id"], []).append(
            {
                "answer_id": lr["answer_id"],
                "page_order": lr["page_order"],
                "student_id": lr["student_id"],
                "student_label": lr["student_label"],
                "question_id": lr["question_id"],
                "question_name": lr["question_name"],
                "answer_status": lr["answer_status"],
            }
        )

    items = []
    for r in img_rows:
        assigns = links_by_img.get(r["id"], [])
        is_assigned = len(assigns) > 0
        if assignment_filter == "unassigned" and is_assigned:
            continue
        if assignment_filter == "assigned" and not is_assigned:
            continue
        first = assigns[0] if assigns else None
        q_names = [a["question_name"] for a in assigns]
        q_summary = "・".join(q_names) if q_names else None
        items.append(
            {
                "id": r["id"],
                "original_zip": r["original_zip"],
                "original_relpath": r["original_relpath"],
                "original_filename": r["original_filename"],
                "sha256": r["sha256"],
                "size_bytes": r["size_bytes"],
                "width": r["width"],
                "height": r["height"],
                "imported_at": r["imported_at"],
                "duplicate_group_size": r["duplicate_group_size"],
                "assigned": is_assigned,
                "assignments": assigns,
                "answer_id": first["answer_id"] if first else None,
                "page_order": first["page_order"] if first else None,
                "student_id": first["student_id"] if first else None,
                "student_label": first["student_label"] if first else None,
                "question_id": first["question_id"] if first else None,
                "question_name": q_summary,
                "answer_status": first["answer_status"] if first else None,
            }
        )

    if sort_by == "imported_at":
        items.sort(key=lambda x: (x["imported_at"], x["id"]))
    else:
        # Natural sort is used purely as display order for selection convenience
        items.sort(
            key=lambda x: (
                natural_sort_key(x["original_zip"]),
                natural_sort_key(x["original_relpath"]),
                natural_sort_key(x["original_filename"]),
                x["id"],
            )
        )

    return jsonify({"images": items, "stats": stats})


@bp.route("/api/projects/<project_id>/images/delete", methods=["POST"])
def api_delete_images(project_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    image_ids = body.get("image_ids")
    confirm = bool(body.get("confirm", False))

    if not isinstance(image_ids, list) or not image_ids:
        return _json_error("削除する画像を1枚以上選択してください。", 400)

    ordered_unique_ids: list[str] = []
    seen: set[str] = set()
    for iid in image_ids:
        if isinstance(iid, str) and iid not in seen:
            validate_safe_id(iid, "画像ID")
            seen.add(iid)
            ordered_unique_ids.append(iid)

    try:
        pdir = project_dir_for(cfg.projects_dir, project_id)
        with db_session(cfg.projects_dir, project_id) as conn:
            impacts = _find_graded_reassignment_impacts(conn, ordered_unique_ids, None)
            if impacts and not confirm:
                return _json_error(
                    "採点済みまたは入力途中の答案に紐付いている画像を削除しようとしています。答案の得点・コメントは残りますが、画像は失われます。削除してもよろしいですか？",
                    409,
                    requires_confirmation=True,
                    impacts=impacts,
                )

            placeholders = ",".join("?" for _ in ordered_unique_ids)
            img_rows = conn.execute(
                f"SELECT id, stored_filename FROM images WHERE id IN ({placeholders})",
                ordered_unique_ids,
            ).fetchall()
            stored_files = [r["stored_filename"] for r in img_rows]

            affected_ans_rows = conn.execute(
                f"SELECT DISTINCT answer_id FROM answer_images WHERE image_id IN ({placeholders})",
                ordered_unique_ids,
            ).fetchall()
            affected_answer_ids = {r["answer_id"] for r in affected_ans_rows}

            with transaction(conn):
                conn.execute(
                    f"DELETE FROM images WHERE id IN ({placeholders})",
                    ordered_unique_ids,
                )
                for aid in affected_answer_ids:
                    rem = conn.execute(
                        "SELECT image_id FROM answer_images WHERE answer_id = ? ORDER BY page_order ASC",
                        (aid,),
                    ).fetchall()
                    for idx, r in enumerate(rem):
                        conn.execute(
                            "UPDATE answer_images SET page_order = ? WHERE answer_id = ? AND image_id = ?",
                            (idx, aid, r["image_id"]),
                        )
                _cleanup_empty_ungraded_answers(conn, affected_answer_ids)
                touch_project(conn)
            stats = get_project_stats(conn)

        # Clean up managed asset/thumb/display copies on disk (never touches user's original files)
        assets_dir = (pdir / "assets").resolve()
        thumbs_dir = (pdir / "thumbs").resolve()
        display_dir = (pdir / "display").resolve()
        for fname in stored_files:
            stem = Path(fname).stem
            for base_dir, candidate in [
                (assets_dir, assets_dir / fname),
                (thumbs_dir, thumbs_dir / f"{stem}.png"),
                (display_dir, display_dir / f"{stem}.jpg"),
            ]:
                resolved = candidate.resolve()
                if resolved.is_relative_to(base_dir):
                    resolved.unlink(missing_ok=True)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)

    return jsonify({"deleted_count": len(stored_files), "stats": stats})


@bp.route("/api/projects/<project_id>/images/<image_id>/file", methods=["GET"])
def api_serve_image(project_id: str, image_id: str):
    cfg = _cfg()
    try:
        validate_safe_id(image_id, "画像ID")
        pdir = project_dir_for(cfg.projects_dir, project_id)
        with db_session(cfg.projects_dir, project_id) as conn:
            row = conn.execute(
                "SELECT stored_filename FROM images WHERE id = ?",
                (image_id,),
            ).fetchone()
            if row is None:
                return _json_error("画像が見つかりません。", 404)
            stored = row["stored_filename"]
        assets_dir = (pdir / "assets").resolve()
        target = (assets_dir / stored).resolve()
        if not target.is_relative_to(assets_dir) or not target.is_file():
            return _json_error("画像ファイルが存在しません。", 404)
        serve_path, mimetype = ensure_display_image(target, pdir / "display")
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    resp = send_file(serve_path, mimetype=mimetype)
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


@bp.route("/api/projects/<project_id>/images/<image_id>/thumb", methods=["GET"])
def api_serve_image_thumb(project_id: str, image_id: str):
    cfg = _cfg()
    try:
        validate_safe_id(image_id, "画像ID")
        pdir = project_dir_for(cfg.projects_dir, project_id)
        with db_session(cfg.projects_dir, project_id) as conn:
            row = conn.execute(
                "SELECT stored_filename FROM images WHERE id = ?",
                (image_id,),
            ).fetchone()
            if row is None:
                return _json_error("画像が見つかりません。", 404)
            stored = row["stored_filename"]
        assets_dir = (pdir / "assets").resolve()
        thumbs_dir = (pdir / "thumbs").resolve()
        orig = (assets_dir / stored).resolve()
        thumb = (thumbs_dir / f"{Path(stored).stem}.png").resolve()
        if not orig.is_relative_to(assets_dir) or not orig.is_file():
            return _json_error("画像ファイルが存在しません。", 404)
        if not thumb.is_relative_to(thumbs_dir):
            return _json_error("不正なサムネイルパスです。", 400)
        ensure_thumbnail(orig, thumb, max_size=cfg.thumb_max_size)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    resp = send_file(thumb, mimetype="image/png")
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


# ---------------------------------------------------------------------------
# Manual Assignment & Page Ordering
# ---------------------------------------------------------------------------


def _find_graded_reassignment_impacts(
    conn: sqlite3.Connection,
    image_ids: list[str],
    target_student_id: str | None,
) -> list[dict]:
    """Find graded/in-progress answers impacted when moving images to another student or unassigning.

    Sharing the same image across multiple questions of the SAME student never removes existing links.
    """
    if not image_ids:
        return []
    placeholders = ",".join("?" for _ in image_ids)
    rows = conn.execute(
        f"""
        SELECT
            ai.image_id,
            i.original_filename,
            a.id AS answer_id,
            a.student_id,
            a.status,
            a.grade_mark,
            a.score_x100,
            a.comment,
            a.hold_reason,
            s.label AS student_label,
            q.name AS question_name
        FROM answer_images ai
        JOIN images i ON i.id = ai.image_id
        JOIN answers a ON a.id = ai.answer_id
        JOIN students s ON s.id = a.student_id
        JOIN questions q ON q.id = a.question_id
        WHERE ai.image_id IN ({placeholders})
        """,
        image_ids,
    ).fetchall()

    impacts = []
    for r in rows:
        if target_student_id and r["student_id"] == target_student_id:
            continue
        has_grading_data = (
            r["status"] != "ungraded"
            or bool(r["grade_mark"])
            or r["score_x100"] is not None
            or bool(r["comment"])
            or bool(r["hold_reason"])
        )
        if has_grading_data:
            impacts.append(
                {
                    "image_id": r["image_id"],
                    "original_filename": r["original_filename"],
                    "answer_id": r["answer_id"],
                    "student_label": r["student_label"],
                    "question_name": r["question_name"],
                    "status": r["status"],
                    "score": format_score_x100(r["score_x100"]),
                }
            )
    return impacts


def _cleanup_empty_ungraded_answers(conn: sqlite3.Connection, answer_ids: set[str]) -> None:
    """Remove answers that have no images left ONLY if they contain no grading data."""
    for aid in answer_ids:
        img_cnt = conn.execute(
            "SELECT COUNT(*) FROM answer_images WHERE answer_id = ?", (aid,)
        ).fetchone()[0]
        if img_cnt > 0:
            continue
        ans = conn.execute(
            "SELECT status, grade_mark, score_x100, comment, hold_reason FROM answers WHERE id = ?",
            (aid,),
        ).fetchone()
        if (
            ans
            and ans["status"] == "ungraded"
            and not ans["grade_mark"]
            and ans["score_x100"] is None
            and not ans["comment"]
            and not ans["hold_reason"]
        ):
            conn.execute("DELETE FROM answers WHERE id = ?", (aid,))


@bp.route("/api/projects/<project_id>/assignments", methods=["POST"])
def api_assign_images(project_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    student_id = body.get("student_id")
    roster_student = body.get("roster_student")
    question_id = body.get("question_id")
    question_ids_raw = body.get("question_ids")
    image_ids = body.get("image_ids")
    confirm_reassign = bool(body.get("confirm_reassign", False))

    if (not student_id and not isinstance(roster_student, dict)) or (not question_id and not question_ids_raw):
        return _json_error("学生と設問を選択してください。", 400)
    if not isinstance(image_ids, list) or not image_ids:
        return _json_error("割り当てる画像を1枚以上選択してください。", 400)

    # Deduplicate preserving requested order
    ordered_unique_ids: list[str] = []
    seen: set[str] = set()
    for iid in image_ids:
        if isinstance(iid, str) and iid not in seen:
            seen.add(iid)
            ordered_unique_ids.append(iid)

    try:
        if student_id:
            validate_safe_id(student_id, "学生ID")
        with db_session(cfg.projects_dir, project_id) as conn:
            roster_create_spec: tuple[str, str, str] | None = None
            if student_id:
                if not conn.execute("SELECT 1 FROM students WHERE id = ?", (student_id,)).fetchone():
                    return _json_error("指定された学生が見つかりません。", 404)
            else:
                r_num = normalize_student_number(str(roster_student.get("student_number") or ""))
                r_name = str(roster_student.get("full_name") or "").strip()
                if not r_num:
                    return _json_error("名簿の学籍番号が不正です。", 400)
                existing_rows = conn.execute(
                    "SELECT id, student_number FROM students"
                ).fetchall()
                matched_existing = next(
                    (
                        r["id"]
                        for r in existing_rows
                        if normalize_student_number(r["student_number"] or "").lower() == r_num.lower()
                    ),
                    None,
                )
                if matched_existing:
                    student_id = matched_existing
                else:
                    r_label = f"{r_num}_{r_name}" if r_name else r_num
                    roster_create_spec = (r_label, r_num, r_name)

            if question_id == "__ALL__":
                target_qids = [
                    r["id"]
                    for r in conn.execute(
                        "SELECT id FROM questions ORDER BY sort_order ASC, created_at ASC, id ASC"
                    ).fetchall()
                ]
                if not target_qids:
                    return _json_error("設問がまだ登録されていません。先に設問を作成してください。", 400)
            elif isinstance(question_ids_raw, list) and question_ids_raw:
                target_qids = [validate_safe_id(q, "設問ID") for q in question_ids_raw]
                q_ph = ",".join("?" for _ in target_qids)
                found_qs = conn.execute(
                    f"SELECT id FROM questions WHERE id IN ({q_ph})", target_qids
                ).fetchall()
                if len(found_qs) != len(set(target_qids)):
                    return _json_error("指定された設問が見つかりません。", 404)
            else:
                validate_safe_id(question_id, "設問ID")
                if not conn.execute("SELECT 1 FROM questions WHERE id = ?", (question_id,)).fetchone():
                    return _json_error("指定された設問が見つかりません。", 404)
                target_qids = [question_id]

            placeholders = ",".join("?" for _ in ordered_unique_ids)
            found_imgs = conn.execute(
                f"SELECT id FROM images WHERE id IN ({placeholders})",
                ordered_unique_ids,
            ).fetchall()
            if len(found_imgs) != len(ordered_unique_ids):
                return _json_error("存在しない画像IDが含まれています。", 404)

            # Check impacts ONLY if any selected image currently belongs to a DIFFERENT student
            impacts = _find_graded_reassignment_impacts(conn, ordered_unique_ids, student_id)
            if impacts and not confirm_reassign:
                return _json_error(
                    "別学生の採点済みまたは入力途中の答案から画像を付け替えようとしています。得点は別の学生へ自動移動されず、元の答案に残ります。続行してもよろしいですか？",
                    409,
                    requires_confirmation=True,
                    impacts=impacts,
                )

            ts = now_iso()
            other_stu_answer_ids: set[str] = set()
            created_or_updated_answer_ids: list[str] = []

            already_graded = has_any_graded_answers(conn)
            with transaction(conn):
                if roster_create_spec is not None:
                    r_label, r_num, r_name = roster_create_spec
                    max_stu_order = conn.execute(
                        "SELECT COALESCE(MAX(sort_order), -1) FROM students"
                    ).fetchone()[0]
                    student_id = new_id("stu")
                    conn.execute(
                        """
                        INSERT INTO students (id, label, student_number, full_name, sort_order, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (student_id, r_label, r_num, r_name, max_stu_order + 1, ts, ts),
                    )
                    if not already_graded:
                        resort_students_naturally(conn)

                # Detach selected images ONLY from answers belonging to OTHER students
                other_rows = conn.execute(
                    f"""
                    SELECT ai.answer_id, ai.image_id
                    FROM answer_images ai
                    JOIN answers a ON a.id = ai.answer_id
                    WHERE ai.image_id IN ({placeholders}) AND a.student_id != ?
                    """,
                    (*ordered_unique_ids, student_id),
                ).fetchall()
                for orow in other_rows:
                    other_stu_answer_ids.add(orow["answer_id"])
                    conn.execute(
                        "DELETE FROM answer_images WHERE answer_id = ? AND image_id = ?",
                        (orow["answer_id"], orow["image_id"]),
                    )

                # Attach selected images to every requested question of THIS student (preserving other questions!)
                for qid in target_qids:
                    existing_ans = conn.execute(
                        "SELECT id FROM answers WHERE student_id = ? AND question_id = ?",
                        (student_id, qid),
                    ).fetchone()
                    if existing_ans:
                        target_answer_id = existing_ans["id"]
                    else:
                        target_answer_id = new_id("ans")
                        conn.execute(
                            """
                            INSERT INTO answers (id, student_id, question_id, grade_mark, score_x100, status, comment, hold_reason, updated_at)
                            VALUES (?, ?, ?, '', NULL, 'ungraded', '', '', ?)
                            """,
                            (target_answer_id, student_id, qid, ts),
                        )
                    created_or_updated_answer_ids.append(target_answer_id)

                    max_page = conn.execute(
                        "SELECT COALESCE(MAX(page_order), -1) FROM answer_images WHERE answer_id = ?",
                        (target_answer_id,),
                    ).fetchone()[0]

                    for iid in ordered_unique_ids:
                        already_here = conn.execute(
                            "SELECT 1 FROM answer_images WHERE answer_id = ? AND image_id = ?",
                            (target_answer_id, iid),
                        ).fetchone()
                        if already_here:
                            continue
                        max_page += 1
                        conn.execute(
                            "INSERT INTO answer_images (answer_id, image_id, page_order) VALUES (?, ?, ?)",
                            (target_answer_id, iid, max_page),
                        )

                # Normalize page_order sequentially for affected other-student answers
                for old_aid in other_stu_answer_ids:
                    rem = conn.execute(
                        "SELECT image_id FROM answer_images WHERE answer_id = ? ORDER BY page_order ASC",
                        (old_aid,),
                    ).fetchall()
                    for idx, r in enumerate(rem):
                        conn.execute(
                            "UPDATE answer_images SET page_order = ? WHERE answer_id = ? AND image_id = ?",
                            (idx, old_aid, r["image_id"]),
                        )

                _cleanup_empty_ungraded_answers(conn, other_stu_answer_ids)
                touch_project(conn, ts)

            first_answer = fetch_answers(conn, answer_id=created_or_updated_answer_ids[0])[0]
            students = _fetch_students(conn)
            stats = get_project_stats(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)

    return jsonify(
        {
            "answer": first_answer,
            "students": students,
            "updated_answer_count": len(created_or_updated_answer_ids),
            "stats": stats,
        }
    )


@bp.route("/api/projects/<project_id>/assignments/unassign", methods=["POST"])
def api_unassign_images(project_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    image_ids = body.get("image_ids")
    confirm_reassign = bool(body.get("confirm_reassign", False))

    if not isinstance(image_ids, list) or not image_ids:
        return _json_error("解除する画像を1枚以上選択してください。", 400)

    try:
        with db_session(cfg.projects_dir, project_id) as conn:
            impacts = _find_graded_reassignment_impacts(conn, image_ids, None)
            if impacts and not confirm_reassign:
                return _json_error(
                    "採点済みまたは入力途中の答案から画像の割り当てを解除します。得点・コメントは元の答案に残ります。続行してもよろしいですか？",
                    409,
                    requires_confirmation=True,
                    impacts=impacts,
                )

            placeholders = ",".join("?" for _ in image_ids)
            prev_rows = conn.execute(
                f"SELECT DISTINCT answer_id FROM answer_images WHERE image_id IN ({placeholders})",
                image_ids,
            ).fetchall()
            old_answer_ids = {r["answer_id"] for r in prev_rows}

            with transaction(conn):
                conn.execute(
                    f"DELETE FROM answer_images WHERE image_id IN ({placeholders})",
                    image_ids,
                )
                for old_aid in old_answer_ids:
                    rem = conn.execute(
                        "SELECT image_id FROM answer_images WHERE answer_id = ? ORDER BY page_order ASC",
                        (old_aid,),
                    ).fetchall()
                    for idx, r in enumerate(rem):
                        conn.execute(
                            "UPDATE answer_images SET page_order = ? WHERE answer_id = ? AND image_id = ?",
                            (idx, old_aid, r["image_id"]),
                        )
                _cleanup_empty_ungraded_answers(conn, old_answer_ids)
                touch_project(conn)
            stats = get_project_stats(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)

    return jsonify({"stats": stats})


@bp.route("/api/projects/<project_id>/assignments/auto-preview", methods=["GET"])
def api_auto_assign_preview(project_id: str):
    cfg = _cfg()
    try:
        with db_session(cfg.projects_dir, project_id) as conn:
            meta = conn.execute("SELECT subject_name FROM project_meta LIMIT 1").fetchone()
            subject_name = (meta["subject_name"] or "").strip() if meta else ""
            roster = load_subject_roster(cfg.rosters_dir, subject_name)
            preview = build_auto_assignment_preview(conn, roster_students=roster["students"])
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return jsonify({"preview": preview})


@bp.route("/api/projects/<project_id>/assignments/auto-apply", methods=["POST"])
def api_auto_assign_apply(project_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    question_id = body.get("question_id") or None
    all_questions = bool(body.get("all_questions", False))
    create_default_question = bool(body.get("create_default_question", False))
    try:
        if question_id and question_id != "__ALL__":
            validate_safe_id(question_id, "設問ID")
        with db_session(cfg.projects_dir, project_id) as conn:
            meta = conn.execute("SELECT subject_name FROM project_meta LIMIT 1").fetchone()
            subject_name = (meta["subject_name"] or "").strip() if meta else ""
            roster = load_subject_roster(cfg.rosters_dir, subject_name)
            result = apply_auto_assignment(
                conn,
                question_id=question_id,
                all_questions=all_questions,
                create_default_question=create_default_question,
                roster_students=roster["students"],
            )
            students = _fetch_students(conn)
            questions = _fetch_questions(conn)
            stats = get_project_stats(conn)
    except ValueError as exc:
        return _json_error(str(exc), 400)
    except FileNotFoundError as exc:
        return _json_error(str(exc), 404)
    return jsonify(
        {
            "result": result,
            "students": students,
            "questions": questions,
            "stats": stats,
        }
    )


@bp.route("/api/projects/<project_id>/answers/<answer_id>/pages", methods=["PUT"])
def api_reorder_answer_pages(project_id: str, answer_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    image_ids = body.get("image_ids")
    if not isinstance(image_ids, list):
        return _json_error("image_ids を配列で指定してください。", 400)

    try:
        validate_safe_id(answer_id, "答案ID")
        with db_session(cfg.projects_dir, project_id) as conn:
            existing = [
                r["image_id"]
                for r in conn.execute(
                    "SELECT image_id FROM answer_images WHERE answer_id = ?",
                    (answer_id,),
                ).fetchall()
            ]
            if not existing:
                return _json_error("指定された答案または画像が見つかりません。", 404)
            if set(image_ids) != set(existing) or len(image_ids) != len(existing):
                return _json_error("答案に紐付く画像ID一覧と一致しません。", 400)

            with transaction(conn):
                for idx, iid in enumerate(image_ids):
                    conn.execute(
                        "UPDATE answer_images SET page_order = ? WHERE answer_id = ? AND image_id = ?",
                        (idx, answer_id, iid),
                    )
                # Also mirror the fixed page order onto other questions of the SAME student sharing the exact same images
                owner_row = conn.execute(
                    "SELECT student_id FROM answers WHERE id = ?", (answer_id,)
                ).fetchone()
                if owner_row:
                    sibling_rows = conn.execute(
                        "SELECT id FROM answers WHERE student_id = ? AND id != ?",
                        (owner_row["student_id"], answer_id),
                    ).fetchall()
                    target_set = set(image_ids)
                    for sib in sibling_rows:
                        sib_imgs = [
                            r["image_id"]
                            for r in conn.execute(
                                "SELECT image_id FROM answer_images WHERE answer_id = ?",
                                (sib["id"],),
                            ).fetchall()
                        ]
                        if len(sib_imgs) == len(image_ids) and set(sib_imgs) == target_set:
                            for idx, iid in enumerate(image_ids):
                                conn.execute(
                                    "UPDATE answer_images SET page_order = ? WHERE answer_id = ? AND image_id = ?",
                                    (idx, sib["id"], iid),
                                )
                touch_project(conn)
            answer = fetch_answers(conn, answer_id=answer_id)[0]
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)

    return jsonify({"answer": answer})


# ---------------------------------------------------------------------------
# Answers & Grading
# ---------------------------------------------------------------------------


@bp.route("/api/projects/<project_id>/answers", methods=["GET"])
def api_list_answers(project_id: str):
    cfg = _cfg()
    question_id = request.args.get("question_id") or None
    student_id = request.args.get("student_id") or None
    status = request.args.get("status") or "all"
    sort_mode = request.args.get("sort_mode") or "by_question"

    if status != "all" and status not in VALID_STATUSES:
        return _json_error("不正な状態フィルターです。", 400)
    if sort_mode not in ("by_question", "by_student"):
        sort_mode = "by_question"

    try:
        with db_session(cfg.projects_dir, project_id) as conn:
            answers = fetch_answers(
                conn,
                question_id=question_id,
                student_id=student_id,
                status=status,
                sort_mode=sort_mode,
            )
            # Also compute counts scoped to question/student filter (across all statuses)
            scope_answers = fetch_answers(
                conn,
                question_id=question_id,
                student_id=student_id,
                status="all",
                sort_mode=sort_mode,
            )
            scope_counts = {"total": len(scope_answers), "ungraded": 0, "graded": 0, "hold": 0}
            for a in scope_answers:
                scope_counts[a["status"]] += 1
            stats = get_project_stats(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)

    return jsonify(
        {
            "answers": answers,
            "filtered_count": len(answers),
            "scope_counts": scope_counts,
            "stats": stats,
        }
    )


@bp.route("/api/projects/<project_id>/answers/<answer_id>", methods=["GET"])
def api_get_answer(project_id: str, answer_id: str):
    cfg = _cfg()
    try:
        validate_safe_id(answer_id, "答案ID")
        with db_session(cfg.projects_dir, project_id) as conn:
            answers = fetch_answers(conn, answer_id=answer_id)
            if not answers:
                return _json_error("指定された答案が見つかりません。", 404)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return jsonify({"answer": answers[0]})


@bp.route("/api/projects/<project_id>/answers/<answer_id>", methods=["PUT"])
def api_save_answer(project_id: str, answer_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}

    status = body.get("status")
    if status not in VALID_STATUSES:
        return _json_error("状態は ungraded / graded / hold のいずれかを指定してください。", 400)

    grade_mark = str(body.get("grade_mark") or "").strip()
    if grade_mark not in VALID_GRADE_MARKS:
        return _json_error("判定マークは ◯(circle) / △(triangle) / ×(cross) または空欄を指定してください。", 400)

    comment = str(body.get("comment") or "")
    hold_reason = str(body.get("hold_reason") or "")
    raw_score = body.get("score")
    client_seq = body.get("client_seq")

    try:
        validate_safe_id(answer_id, "答案ID")
        with db_session(cfg.projects_dir, project_id) as conn:
            row = conn.execute(
                """
                SELECT a.id, q.max_score_x100
                FROM answers a
                JOIN questions q ON q.id = a.question_id
                WHERE a.id = ?
                """,
                (answer_id,),
            ).fetchone()
            if row is None:
                return _json_error("指定された答案が見つかりません。", 404)

            max_score_x100 = row["max_score_x100"]
            try:
                score_x100 = parse_score_x100(
                    raw_score,
                    max_score_x100,
                    allow_empty=True,
                )
            except ScoreValidationError as exc:
                return _json_error(str(exc), 400)

            if status == "graded":
                if grade_mark == "circle" and score_x100 is None:
                    score_x100 = max_score_x100
                elif grade_mark == "cross" and score_x100 is None:
                    score_x100 = 0
                elif grade_mark == "triangle" and score_x100 is None:
                    return _json_error("△の場合は部分点（0〜満点）を手動で入力してください。", 400)
                elif not grade_mark and score_x100 is None:
                    return _json_error("採点済みにするには ◯・△・× を選ぶか、得点を入力してください。", 400)

            ts = now_iso()
            with transaction(conn):
                conn.execute(
                    """
                    UPDATE answers
                    SET grade_mark = ?, score_x100 = ?, status = ?, comment = ?, hold_reason = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (grade_mark, score_x100, status, comment, hold_reason, ts, answer_id),
                )
                touch_project(conn, ts)

            answer = fetch_answers(conn, answer_id=answer_id)[0]
            stats = get_project_stats(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    except sqlite3.Error:
        return _json_error("データベースへの保存に失敗しました。再試行してください。", 500)

    return jsonify({"answer": answer, "stats": stats, "client_seq": client_seq})


# ---------------------------------------------------------------------------
# Preset Comments
# ---------------------------------------------------------------------------


@bp.route("/api/projects/<project_id>/preset-comments", methods=["GET"])
def api_list_preset_comments(project_id: str):
    cfg = _cfg()
    try:
        with db_session(cfg.projects_dir, project_id) as conn:
            items = _fetch_preset_comments(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return jsonify({"preset_comments": items})


@bp.route("/api/projects/<project_id>/preset-comments", methods=["POST"])
def api_create_preset_comment(project_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()
    if not text:
        return _json_error("定型コメントを入力してください。", 400)
    try:
        with db_session(cfg.projects_dir, project_id) as conn:
            max_order = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) FROM preset_comments"
            ).fetchone()[0]
            cid = new_id("cmt")
            ts = now_iso()
            with transaction(conn):
                conn.execute(
                    "INSERT INTO preset_comments (id, text, sort_order, created_at) VALUES (?, ?, ?, ?)",
                    (cid, text, max_order + 1, ts),
                )
                touch_project(conn, ts)
            items = _fetch_preset_comments(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return jsonify({"preset_comments": items}), 201


@bp.route("/api/projects/<project_id>/preset-comments/<comment_id>", methods=["PATCH"])
def api_update_preset_comment(project_id: str, comment_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()
    if not text:
        return _json_error("定型コメントを入力してください。", 400)
    try:
        validate_safe_id(comment_id, "定型コメントID")
        with db_session(cfg.projects_dir, project_id) as conn:
            with transaction(conn):
                cur = conn.execute(
                    "UPDATE preset_comments SET text = ? WHERE id = ?",
                    (text, comment_id),
                )
                if cur.rowcount == 0:
                    return _json_error("定型コメントが見つかりません。", 404)
                touch_project(conn)
            items = _fetch_preset_comments(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return jsonify({"preset_comments": items})


@bp.route("/api/projects/<project_id>/preset-comments/<comment_id>", methods=["DELETE"])
def api_delete_preset_comment(project_id: str, comment_id: str):
    cfg = _cfg()
    try:
        validate_safe_id(comment_id, "定型コメントID")
        with db_session(cfg.projects_dir, project_id) as conn:
            with transaction(conn):
                conn.execute("DELETE FROM preset_comments WHERE id = ?", (comment_id,))
                touch_project(conn)
            items = _fetch_preset_comments(conn)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return jsonify({"preset_comments": items})


# ---------------------------------------------------------------------------
# Export (CSV / XLSX)
# ---------------------------------------------------------------------------


@bp.route("/api/projects/combined-export", methods=["POST"])
def api_combined_export():
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    project_ids = body.get("project_ids")
    fmt = body.get("format", "xlsx")
    mode = body.get("mode", "summary")

    if not isinstance(project_ids, list) or not project_ids:
        return _json_error("まとめて出力するプロジェクトを1件以上選択してください。", 400)

    try:
        result = export_combined_projects(cfg.data_dir, project_ids, fmt, mode=mode)
    except ValueError as exc:
        return _json_error(str(exc), 400)
    except FileNotFoundError as exc:
        return _json_error(str(exc), 404)

    result["download_url"] = f"/api/combined-exports/{result['filename']}"
    return jsonify({"export": result}), 201


@bp.route("/api/combined-exports/<filename>", methods=["GET"])
def api_download_combined_export(filename: str):
    cfg = _cfg()
    try:
        safe_name = _validate_download_filename(filename)
        combined_dir = (cfg.data_dir / "combined_exports").resolve()
        target = (combined_dir / safe_name).resolve()
        if not target.is_relative_to(combined_dir) or not target.is_file():
            return _json_error("まとめ出力ファイルが見つかりません。", 404)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)

    mimetype = (
        "text/csv; charset=utf-8"
        if target.suffix.lower() == ".csv"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return send_file(target, mimetype=mimetype, as_attachment=True, download_name=target.name)


@bp.route("/api/projects/<project_id>/export/summary", methods=["GET"])
def api_export_summary(project_id: str):
    cfg = _cfg()
    try:
        summary = get_export_summary(cfg.projects_dir, project_id)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return jsonify({"summary": summary})


@bp.route("/api/projects/<project_id>/export", methods=["POST"])
def api_export_project(project_id: str):
    cfg = _cfg()
    body = request.get_json(silent=True) or {}
    fmt = body.get("format", "csv")
    try:
        result = export_project(cfg.projects_dir, project_id, fmt)
    except ValueError as exc:
        return _json_error(str(exc), 400)
    except FileNotFoundError as exc:
        return _json_error(str(exc), 404)

    result["download_url"] = f"/api/projects/{project_id}/exports/{result['filename']}"
    return jsonify({"export": result}), 201


@bp.route("/api/projects/<project_id>/exports/<filename>", methods=["GET"])
def api_download_export(project_id: str, filename: str):
    cfg = _cfg()
    try:
        safe_name = _validate_download_filename(filename)
        pdir = project_dir_for(cfg.projects_dir, project_id)
        exports_dir = (pdir / "exports").resolve()
        target = (exports_dir / safe_name).resolve()
        if not target.is_relative_to(exports_dir) or not target.is_file():
            return _json_error("出力ファイルが見つかりません。", 404)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)

    mimetype = (
        "text/csv; charset=utf-8"
        if target.suffix.lower() == ".csv"
        else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    return send_file(target, mimetype=mimetype, as_attachment=True, download_name=target.name)


# ---------------------------------------------------------------------------
# Backup & Restore
# ---------------------------------------------------------------------------


@bp.route("/api/projects/<project_id>/backups", methods=["GET"])
def api_list_backups(project_id: str):
    cfg = _cfg()
    try:
        items = list_project_backups(cfg.projects_dir, project_id)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    for item in items:
        item["download_url"] = f"/api/projects/{project_id}/backups/{item['filename']}"
    return jsonify({"backups": items})


@bp.route("/api/projects/<project_id>/backup", methods=["POST"])
def api_create_backup(project_id: str):
    cfg = _cfg()
    try:
        result = create_project_backup(cfg.projects_dir, project_id)
    except BackupValidationError as exc:
        return _json_error(str(exc), 400)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)

    result["download_url"] = f"/api/projects/{project_id}/backups/{result['filename']}"
    return jsonify({"backup": result}), 201


@bp.route("/api/projects/<project_id>/backups/<filename>", methods=["GET"])
def api_download_backup(project_id: str, filename: str):
    cfg = _cfg()
    try:
        safe_name = _validate_download_filename(filename)
        pdir = project_dir_for(cfg.projects_dir, project_id)
        backups_dir = (pdir / "backups").resolve()
        target = (backups_dir / safe_name).resolve()
        if not target.is_relative_to(backups_dir) or not target.is_file():
            return _json_error("バックアップファイルが見つかりません。", 404)
    except (ValueError, FileNotFoundError) as exc:
        return _json_error(str(exc), 404)
    return send_file(target, mimetype="application/zip", as_attachment=True, download_name=target.name)


@bp.route("/api/projects/restore", methods=["POST"])
def api_restore_backup():
    cfg = _cfg()
    file_obj = request.files.get("file")
    if file_obj is None:
        return _json_error("復元するバックアップZIPファイルを選択してください。", 400)
    name_override = request.form.get("name") or None
    try:
        restored = restore_project_backup(cfg, file_obj.stream, new_name_override=name_override)
    except BackupValidationError as exc:
        return _json_error(str(exc), 400)
    return jsonify({"project": restored}), 201
