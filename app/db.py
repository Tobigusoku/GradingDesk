"""SQLite storage layer for per-project grading databases."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
import re
import shutil
import sqlite3
from typing import Iterator
import uuid

from .config import (
    DEFAULT_DUMMY_PRESET_COMMENTS,
    DEFAULT_PRESET_COMMENTS,
    GRADE_MARK_LABELS,
    SCHEMA_VERSION,
    STATUS_LABELS,
)
from .scores import format_score_x100

SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{4,64}$")

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS project_meta (
    id TEXT PRIMARY KEY,
    subject_name TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    is_demo INTEGER NOT NULL DEFAULT 0,
    total_max_score_x100 INTEGER NOT NULL DEFAULT 2000 CHECK (total_max_score_x100 > 0),
    auto_equal_points INTEGER NOT NULL DEFAULT 1,
    schema_version INTEGER NOT NULL,
    restored_from_project_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS students (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    student_number TEXT NOT NULL DEFAULT '',
    full_name TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS questions (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    prompt TEXT NOT NULL DEFAULT '',
    max_score_x100 INTEGER NOT NULL CHECK (max_score_x100 > 0),
    model_answer TEXT NOT NULL DEFAULT '',
    rubric TEXT NOT NULL DEFAULT '',
    reference_info TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS question_ref_images (
    id TEXT PRIMARY KEY,
    question_id TEXT NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    stored_filename TEXT NOT NULL UNIQUE,
    original_filename TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS images (
    id TEXT PRIMARY KEY,
    stored_filename TEXT NOT NULL UNIQUE,
    original_zip TEXT NOT NULL DEFAULT '',
    original_relpath TEXT NOT NULL DEFAULT '',
    original_filename TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    imported_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_images_sha256 ON images(sha256);

CREATE TABLE IF NOT EXISTS answers (
    id TEXT PRIMARY KEY,
    student_id TEXT NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    question_id TEXT NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    grade_mark TEXT NOT NULL DEFAULT '' CHECK (grade_mark IN ('', 'circle', 'triangle', 'cross')),
    score_x100 INTEGER,
    status TEXT NOT NULL DEFAULT 'ungraded' CHECK (status IN ('ungraded', 'graded', 'hold')),
    comment TEXT NOT NULL DEFAULT '',
    hold_reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE(student_id, question_id)
);

CREATE TABLE IF NOT EXISTS answer_images (
    answer_id TEXT NOT NULL REFERENCES answers(id) ON DELETE CASCADE,
    image_id TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    page_order INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (answer_id, image_id)
);

CREATE INDEX IF NOT EXISTS idx_answer_images_answer_order
    ON answer_images(answer_id, page_order);

CREATE INDEX IF NOT EXISTS idx_answer_images_image
    ON answer_images(image_id);

CREATE TABLE IF NOT EXISTS preset_comments (
    id TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def new_id(prefix: str = "") -> str:
    raw = uuid.uuid4().hex[:16]
    return f"{prefix}_{raw}" if prefix else raw


def validate_safe_id(value: str, label: str = "ID") -> str:
    if not isinstance(value, str) or not SAFE_ID_RE.match(value):
        raise ValueError(f"不正な{label}です。")
    return value


def natural_sort_key(text: str) -> list[tuple[int, int | str]]:
    """Natural sort key for display suggestions only (never assumed to be page order)."""
    parts = re.split(r"(\d+)", text or "")
    key: list[tuple[int, int | str]] = []
    for part in parts:
        if part.isdigit():
            key.append((0, int(part)))
        else:
            key.append((1, part.lower()))
    return key


_FW_ALNUM_TRANS_DB = str.maketrans(
    "０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ",
    "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
)


def has_any_graded_answers(conn: sqlite3.Connection) -> bool:
    """Return True if at least one answer in the project has grading progress (graded/hold/score/comment)."""
    cnt = conn.execute(
        """
        SELECT COUNT(*) FROM answers
        WHERE status != 'ungraded'
           OR grade_mark != ''
           OR score_x100 IS NOT NULL
           OR comment != ''
        """
    ).fetchone()[0]
    return cnt > 0


def resort_students_naturally(conn: sqlite3.Connection) -> None:
    """Reorder all students in natural student_number / label order (updates sort_order in place)."""
    rows = conn.execute("SELECT id, label, student_number FROM students").fetchall()
    ordered = sorted(
        rows,
        key=lambda r: (
            natural_sort_key(
                (r["student_number"] or "").translate(_FW_ALNUM_TRANS_DB).strip()
                or (r["label"] or "").translate(_FW_ALNUM_TRANS_DB).strip()
            ),
            natural_sort_key(r["label"] or ""),
            r["id"],
        ),
    )
    for idx, r in enumerate(ordered):
        conn.execute("UPDATE students SET sort_order = ? WHERE id = ?", (idx, r["id"]))


def project_dir_for(projects_dir: Path, project_id: str) -> Path:
    validate_safe_id(project_id, "プロジェクトID")
    base = projects_dir.resolve()
    target = (base / project_id).resolve()
    if not target.is_relative_to(base) or target == base:
        raise ValueError("不正なプロジェクトパスです。")
    return target


def project_db_path(projects_dir: Path, project_id: str) -> Path:
    return project_dir_for(projects_dir, project_id) / "project.sqlite"


def open_connection(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 10000;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def ensure_schema_migrations(conn: sqlite3.Connection) -> None:
    """Safely upgrade existing project databases to include newer columns."""
    ans_cols = {r[1] for r in conn.execute("PRAGMA table_info(answers)").fetchall()}
    if ans_cols and "grade_mark" not in ans_cols:
        conn.execute("ALTER TABLE answers ADD COLUMN grade_mark TEXT NOT NULL DEFAULT '';")

    meta_cols = {r[1] for r in conn.execute("PRAGMA table_info(project_meta)").fetchall()}
    if meta_cols and "subject_name" not in meta_cols:
        conn.execute("ALTER TABLE project_meta ADD COLUMN subject_name TEXT NOT NULL DEFAULT '';")
    if meta_cols and "total_max_score_x100" not in meta_cols:
        conn.execute(
            "ALTER TABLE project_meta ADD COLUMN total_max_score_x100 INTEGER NOT NULL DEFAULT 2000;"
        )
    if meta_cols and "auto_equal_points" not in meta_cols:
        # Preserve legacy project manual max_score values until user explicitly enables equal mode
        conn.execute(
            "ALTER TABLE project_meta ADD COLUMN auto_equal_points INTEGER NOT NULL DEFAULT 0;"
        )

    # Strip leftover "【ダミー例】" prefix from preset comments in non-demo projects
    if meta_cols:
        meta_row = conn.execute("SELECT is_demo FROM project_meta LIMIT 1").fetchone()
        if meta_row and not meta_row["is_demo"]:
            conn.execute(
                "UPDATE preset_comments SET text = SUBSTR(text, 7) WHERE text LIKE '【ダミー例】%';"
            )

    # Migrate legacy answer_images table that enforced UNIQUE(image_id) so 1 image can be shared across questions
    idx_rows = conn.execute("PRAGMA index_list(answer_images)").fetchall()
    has_single_image_unique = False
    for idx in idx_rows:
        if idx["unique"] and idx["origin"] == "u":
            icols = [r["name"] for r in conn.execute(f'PRAGMA index_info("{idx["name"]}")').fetchall()]
            if icols == ["image_id"]:
                has_single_image_unique = True
                break
    if has_single_image_unique:
        conn.execute("PRAGMA foreign_keys = OFF;")
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE answer_images_new (
                    answer_id TEXT NOT NULL REFERENCES answers(id) ON DELETE CASCADE,
                    image_id TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
                    page_order INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (answer_id, image_id)
                );
                """
            )
            conn.execute(
                "INSERT OR IGNORE INTO answer_images_new (answer_id, image_id, page_order) "
                "SELECT answer_id, image_id, page_order FROM answer_images;"
            )
            conn.execute("DROP TABLE answer_images;")
            conn.execute("ALTER TABLE answer_images_new RENAME TO answer_images;")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_answer_images_answer_order "
                "ON answer_images(answer_id, page_order);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_answer_images_image "
                "ON answer_images(image_id);"
            )
            conn.execute("COMMIT;")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.execute("PRAGMA foreign_keys = ON;")


def compute_equal_score_x100(total_max_x100: int, question_count: int) -> int:
    """Compute per-question max score in hundredths for total_max / question_count."""
    if question_count <= 0:
        return total_max_x100
    dec = (Decimal(total_max_x100) / Decimal(question_count)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return max(1, int(dec))


def find_equal_recalc_conflicts(conn: sqlite3.Connection, new_max_x100: int) -> list[dict]:
    """Return existing answers whose saved numeric score would exceed new_max_x100."""
    rows = conn.execute(
        """
        SELECT a.id, a.score_x100, a.status, s.label AS student_label, q.name AS question_name
        FROM answers a
        JOIN students s ON s.id = a.student_id
        JOIN questions q ON q.id = a.question_id
        WHERE a.score_x100 IS NOT NULL AND a.score_x100 > ?
        ORDER BY q.sort_order ASC, s.sort_order ASC
        """,
        (new_max_x100,),
    ).fetchall()
    return [
        {
            "answer_id": r["id"],
            "student_label": r["student_label"],
            "question_name": r["question_name"],
            "score": format_score_x100(r["score_x100"]),
            "status": r["status"],
        }
        for r in rows
    ]


@contextmanager
def db_session(projects_dir: Path, project_id: str) -> Iterator[sqlite3.Connection]:
    db_path = project_db_path(projects_dir, project_id)
    if not db_path.is_file():
        raise FileNotFoundError("指定されたプロジェクトが見つかりません。")
    conn = open_connection(db_path)
    try:
        ensure_schema_migrations(conn)
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE;")
    try:
        yield conn
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK;")
        raise
    else:
        if conn.in_transaction:
            conn.execute("COMMIT;")


def create_project(
    projects_dir: Path,
    name: str,
    *,
    subject_name: str = "",
    is_demo: bool = False,
    project_id: str | None = None,
    total_max_score_x100: int = 2000,
    auto_equal_points: bool = True,
) -> dict:
    clean_name = (name or "").strip()
    clean_subject = (subject_name or "").strip()
    if not clean_name:
        raise ValueError("課題名を入力してください。")

    pid = validate_safe_id(project_id, "課題ID") if project_id else new_id("prj")
    pdir = project_dir_for(projects_dir, pid)
    if pdir.exists():
        raise FileExistsError("同じIDの課題が既に存在します。")

    pdir.mkdir(parents=True, exist_ok=False)
    (pdir / "assets").mkdir(exist_ok=True)
    (pdir / "thumbs").mkdir(exist_ok=True)
    (pdir / "ref_assets").mkdir(exist_ok=True)
    (pdir / "backups").mkdir(exist_ok=True)
    (pdir / "exports").mkdir(exist_ok=True)

    ts = now_iso()
    db_path = pdir / "project.sqlite"
    conn = open_connection(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        with transaction(conn):
            conn.execute(
                """
                INSERT INTO project_meta (
                    id, subject_name, name, is_demo, total_max_score_x100, auto_equal_points,
                    schema_version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    clean_subject,
                    clean_name,
                    1 if is_demo else 0,
                    total_max_score_x100,
                    1 if auto_equal_points else 0,
                    SCHEMA_VERSION,
                    ts,
                    ts,
                ),
            )
            initial_presets = DEFAULT_DUMMY_PRESET_COMMENTS if is_demo else DEFAULT_PRESET_COMMENTS
            for idx, text in enumerate(initial_presets):
                conn.execute(
                    """
                    INSERT INTO preset_comments (id, text, sort_order, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (new_id("cmt"), text, idx, ts),
                )
    finally:
        conn.close()

    return get_project_summary(projects_dir, pid)


def touch_project(conn: sqlite3.Connection, ts: str | None = None) -> str:
    stamp = ts or now_iso()
    conn.execute("UPDATE project_meta SET updated_at = ?", (stamp,))
    return stamp


def get_project_stats(conn: sqlite3.Connection) -> dict:
    total_students = conn.execute("SELECT COUNT(*) FROM students").fetchone()[0]
    total_questions = conn.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
    total_images = conn.execute("SELECT COUNT(*) FROM images").fetchone()[0]
    assigned_images = conn.execute("SELECT COUNT(DISTINCT image_id) FROM answer_images").fetchone()[0]
    unassigned_images = total_images - assigned_images

    rows = conn.execute(
        "SELECT status, COUNT(*) AS cnt FROM answers GROUP BY status"
    ).fetchall()
    counts = {"ungraded": 0, "graded": 0, "hold": 0}
    for row in rows:
        counts[row["status"]] = row["cnt"]
    total_answers = sum(counts.values())

    return {
        "students": total_students,
        "questions": total_questions,
        "images": total_images,
        "assigned_images": assigned_images,
        "unassigned_images": unassigned_images,
        "total_answers": total_answers,
        "ungraded": counts["ungraded"],
        "graded": counts["graded"],
        "hold": counts["hold"],
    }


def get_project_summary(projects_dir: Path, project_id: str) -> dict:
    with db_session(projects_dir, project_id) as conn:
        meta = conn.execute("SELECT * FROM project_meta LIMIT 1").fetchone()
        if meta is None:
            raise ValueError("プロジェクトメタデータが見つかりません。")
        stats = get_project_stats(conn)
        return {
            "id": meta["id"],
            "subject_name": meta["subject_name"] or "",
            "name": meta["name"],
            "is_demo": bool(meta["is_demo"]),
            "total_max_score": format_score_x100(meta["total_max_score_x100"]),
            "total_max_score_x100": meta["total_max_score_x100"],
            "auto_equal_points": bool(meta["auto_equal_points"]),
            "schema_version": meta["schema_version"],
            "restored_from_project_id": meta["restored_from_project_id"],
            "created_at": meta["created_at"],
            "updated_at": meta["updated_at"],
            "stats": stats,
        }


def delete_project(projects_dir: Path, project_id: str) -> None:
    """Safely delete a project directory strictly inside projects_dir."""
    pdir = project_dir_for(projects_dir, project_id)
    if not pdir.is_dir():
        raise FileNotFoundError("指定された課題が見つかりません。")
    shutil.rmtree(pdir)


def list_projects(projects_dir: Path) -> list[dict]:
    if not projects_dir.exists():
        return []
    result: list[dict] = []
    for child in sorted(projects_dir.iterdir()):
        if not child.is_dir():
            continue
        if not SAFE_ID_RE.match(child.name):
            continue
        db_path = child / "project.sqlite"
        if not db_path.is_file():
            continue
        try:
            result.append(get_project_summary(projects_dir, child.name))
        except Exception:
            # Skip broken/incomplete directories safely without crashing listing
            continue
    result.sort(key=lambda item: item["updated_at"], reverse=True)
    return result


def serialize_answer_row(row: sqlite3.Row, images: list[dict]) -> dict:
    score_x100 = row["score_x100"]
    max_score_x100 = row["max_score_x100"]
    grade_mark = row["grade_mark"] or ""
    return {
        "id": row["id"],
        "student_id": row["student_id"],
        "student_label": row["student_label"],
        "student_number": row["student_number"],
        "student_full_name": row["student_full_name"],
        "student_sort_order": row["student_sort_order"],
        "question_id": row["question_id"],
        "question_name": row["question_name"],
        "question_sort_order": row["question_sort_order"],
        "grade_mark": grade_mark,
        "grade_mark_label": GRADE_MARK_LABELS.get(grade_mark, ""),
        "score": format_score_x100(score_x100),
        "score_x100": score_x100,
        "max_score": format_score_x100(max_score_x100),
        "max_score_x100": max_score_x100,
        "status": row["status"],
        "status_label": STATUS_LABELS.get(row["status"], row["status"]),
        "comment": row["comment"],
        "hold_reason": row["hold_reason"],
        "updated_at": row["updated_at"],
        "images": images,
        "page_count": len(images),
    }


def fetch_answers(
    conn: sqlite3.Connection,
    *,
    question_id: str | None = None,
    student_id: str | None = None,
    status: str | None = None,
    sort_mode: str = "by_question",
    answer_id: str | None = None,
) -> list[dict]:
    where_clauses: list[str] = []
    params: list[object] = []

    if answer_id:
        where_clauses.append("a.id = ?")
        params.append(answer_id)
    if question_id:
        where_clauses.append("a.question_id = ?")
        params.append(question_id)
    if student_id:
        where_clauses.append("a.student_id = ?")
        params.append(student_id)
    if status and status != "all":
        where_clauses.append("a.status = ?")
        params.append(status)

    where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

    if sort_mode == "by_student":
        order_sql = "ORDER BY s.sort_order ASC, s.created_at ASC, q.sort_order ASC, q.created_at ASC, a.id ASC"
    else:
        order_sql = "ORDER BY q.sort_order ASC, q.created_at ASC, s.sort_order ASC, s.created_at ASC, a.id ASC"

    rows = conn.execute(
        f"""
        SELECT
            a.id,
            a.student_id,
            s.label AS student_label,
            s.student_number,
            s.full_name AS student_full_name,
            s.sort_order AS student_sort_order,
            a.question_id,
            q.name AS question_name,
            q.max_score_x100,
            q.sort_order AS question_sort_order,
            a.grade_mark,
            a.score_x100,
            a.status,
            a.comment,
            a.hold_reason,
            a.updated_at
        FROM answers a
        JOIN students s ON s.id = a.student_id
        JOIN questions q ON q.id = a.question_id
        {where_sql}
        {order_sql}
        """,
        params,
    ).fetchall()

    if not rows:
        return []

    answer_ids = [r["id"] for r in rows]
    placeholders = ",".join("?" for _ in answer_ids)
    img_rows = conn.execute(
        f"""
        SELECT
            ai.answer_id,
            ai.page_order,
            i.id,
            i.stored_filename,
            i.original_zip,
            i.original_relpath,
            i.original_filename,
            i.sha256,
            i.size_bytes,
            i.width,
            i.height,
            i.imported_at
        FROM answer_images ai
        JOIN images i ON i.id = ai.image_id
        WHERE ai.answer_id IN ({placeholders})
        ORDER BY ai.answer_id ASC, ai.page_order ASC, i.imported_at ASC, i.id ASC
        """,
        answer_ids,
    ).fetchall()

    by_answer: dict[str, list[dict]] = {aid: [] for aid in answer_ids}
    for ir in img_rows:
        by_answer[ir["answer_id"]].append(
            {
                "id": ir["id"],
                "page_order": ir["page_order"],
                "original_zip": ir["original_zip"],
                "original_relpath": ir["original_relpath"],
                "original_filename": ir["original_filename"],
                "sha256": ir["sha256"],
                "size_bytes": ir["size_bytes"],
                "width": ir["width"],
                "height": ir["height"],
                "imported_at": ir["imported_at"],
            }
        )

    return [serialize_answer_row(r, by_answer[r["id"]]) for r in rows]
