"""Generate obviously fake dummy PNG/ZIP inputs and optionally seed a demo project.

Covers all Section 13 verification scenarios without using any real student data:
- 3 fictional students x 2 dummy questions
- Multi-page answer (2 PNGs for 1 answer)
- Same filename inside different ZIPs (distinct content)
- Japanese + space characters in filenames
- Duplicate content (identical SHA-256) re-imported
- Unassigned image, corrupt PNG, unsupported file, nested ZIP inside ZIP
- Subfolders inside ZIP & multiple ZIPs for simultaneous import
"""

from __future__ import annotations

import argparse
import io
from pathlib import Path
import sys
import zipfile

from PIL import Image, ImageDraw, ImageFont

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.config import AppConfig
from app.db import create_project, db_session, new_id, now_iso, project_dir_for, touch_project, transaction
from app.images import atomic_write_bytes, validate_png_bytes
from app.importer import import_uploaded_files


def _load_font(size: int = 24):
    candidates = [
        r"C:\Windows\Fonts\meiryo.ttc",
        r"C:\Windows\Fonts\msgothic.ttc",
        r"C:\Windows\Fonts\YuGothR.ttc",
        r"C:\Windows\Fonts\arial.ttf",
        "/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def make_dummy_png_bytes(
    title: str,
    lines: list[str],
    *,
    width: int = 1200,
    height: int = 900,
    accent_color: tuple[int, int, int] = (31, 95, 214),
) -> bytes:
    """Create a realistic-resolution clearly fake handwritten-style dummy answer PNG."""
    img = Image.new("RGB", (width, height), (252, 252, 248))
    draw = ImageDraw.Draw(img)

    # Ruled notebook lines
    for y in range(140, height - 60, 56):
        draw.line([(60, y), (width - 60, y)], fill=(224, 232, 242), width=2)

    # Outer border + DUMMY watermark banner
    draw.rectangle([(24, 24), (width - 24, height - 24)], outline=accent_color, width=4)
    draw.rectangle([(24, 24), (width - 24, 96)], fill=accent_color)

    font_header = _load_font(28)
    font_body = _load_font(26)
    font_small = _load_font(20)

    draw.text((48, 44), f"[DUMMY / 架空サンプル] {title}", fill=(255, 255, 255), font=font_header)

    y = 148
    for line in lines:
        draw.text((80, y), line, fill=(28, 36, 48), font=font_body)
        y += 56

    # Simple geometric sketch box to make zoom / rotation visually obvious
    box_x0, box_y0 = width - 380, height - 300
    draw.rectangle([(box_x0, box_y0), (width - 70, height - 80)], outline=(70, 85, 105), width=3)
    draw.line([(box_x0 + 30, height - 110), (width - 100, height - 110)], fill=(40, 40, 40), width=3)
    draw.line([(box_x0 + 30, height - 110), (box_x0 + 30, box_y0 + 30)], fill=(40, 40, 40), width=3)
    draw.line([(box_x0 + 30, height - 110), (width - 120, box_y0 + 50)], fill=accent_color, width=5)
    draw.text((box_x0 + 40, box_y0 + 18), "DUMMY GRAPH", fill=(70, 85, 105), font=font_small)
    draw.text((48, height - 56), "※ 開発・検証用の架空データです（実答案ではありません）", fill=(120, 128, 140), font=font_small)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_dummy_ref_png_bytes() -> bytes:
    """Create a dummy reference diagram PNG for a question rubric."""
    return make_dummy_png_bytes(
        "参考図（ダミー解答解説）",
        [
            "【ダミー設定】問1の採点補助用の参考図です。",
            "式展開: f(x) = 2x + 3 -> f(4) = 11",
            "部分点の目安: 式が正しく計算ミスのみの場合は半分の点など（ダミー）",
        ],
        width=900,
        height=540,
        accent_color=(22, 101, 52),
    )


def generate_dummy_input_files(out_dir: Path, *, include_security_samples: bool = False) -> dict[str, Path]:
    """Generate dummy PNG and ZIP files on disk for manual or automated import testing."""
    out_dir.mkdir(parents=True, exist_ok=True)
    generated: dict[str, Path] = {}

    # Core answer PNGs for 3 fictional students x 2 dummy questions
    stu_a_q1_p1 = make_dummy_png_bytes(
        "ダミー学生A - ダミー問1 (Page 1/2)",
        [
            "学籍番号(架空): 000101 / ダミー学生A",
            "ダミー問1 解答 1ページ目",
            "途中式: 2x + 3 = 11",
            "2x = 8  (次ページへ続く)",
        ],
    )
    stu_a_q1_p2 = make_dummy_png_bytes(
        "ダミー学生A - ダミー問1 (Page 2/2)",
        [
            "学籍番号(架空): 000101 / ダミー学生A",
            "ダミー問1 解答 2ページ目",
            "よって x = 4",
            "検算: 2(4) + 3 = 11 OK",
        ],
        accent_color=(15, 118, 110),
    )
    stu_a_q2 = make_dummy_png_bytes(
        "ダミー学生A - ダミー問2",
        [
            "学籍番号(架空): 000101 / ダミー学生A",
            "ダミー問2 解答（記述ダミー）",
            "傾きが正であるため単調増加する。",
        ],
    )
    stu_b_q1 = make_dummy_png_bytes(
        "ダミー学生B - ダミー問1",
        [
            "学籍番号(架空): 000102 / ダミー学生B",
            "ダミー問1 解答",
            "2x + 3 = 11 -> 2x = 14 -> x = 7 (符号ミス例)",
        ],
        accent_color=(180, 83, 9),
    )
    stu_b_q2 = make_dummy_png_bytes(
        "ダミー学生B - ダミー問2",
        [
            "学籍番号(架空): 000102 / ダミー学生B",
            "ダミー問2 解答（日本語スペース付きファイル名）",
            "切片は3、傾きは2である。",
        ],
        accent_color=(180, 83, 9),
    )
    stu_c_q1 = make_dummy_png_bytes(
        "ダミー学生C - ダミー問1",
        [
            "学籍番号(架空): 000103 / ダミー学生C",
            "ダミー問1 解答",
            "白紙に近い例（0点テスト向けダミー）",
        ],
        accent_color=(109, 40, 217),
    )
    stu_c_q2 = make_dummy_png_bytes(
        "ダミー学生C - ダミー問2",
        [
            "学籍番号(架空): 000103 / ダミー学生C",
            "ダミー問2 解答（保留テスト向けダミー）",
            "別解のような記述があるが要確認",
        ],
        accent_color=(109, 40, 217),
    )
    unassigned_png = make_dummy_png_bytes(
        "未割当サンプル画像",
        [
            "どの学生にも割り当てない確認用ダミー画像",
            "未割当のまま集計出力しても学生行へ混ざらないことを確認する。",
        ],
        accent_color=(153, 27, 27),
    )

    # 1. ZIP #1: subfolders + same filename "subfolder/answer.png" + corrupt PNG + unsupported + nested ZIP
    zip1_path = out_dir / "dummy_batch1.zip"
    nested_zip_buf = io.BytesIO()
    with zipfile.ZipFile(nested_zip_buf, "w") as nzf:
        nzf.writestr("inside_nested.png", stu_c_q1)

    with zipfile.ZipFile(zip1_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("group_A/subfolder/answer.png", stu_a_q1_p1)
        zf.writestr("group_A/subfolder/answer_p2.png", stu_a_q1_p2)
        zf.writestr("group_A/ダミー問2 解答.png", stu_a_q2)
        zf.writestr("group_A/broken_corrupt.png", b"NOT_A_VALID_PNG_CONTENT")
        zf.writestr("group_A/unsupported_note.txt", b"Unsupported text file")
        zf.writestr("group_A/nested_inner.zip", nested_zip_buf.getvalue())
    generated["zip1"] = zip1_path

    # 2. ZIP #2: SAME filename "subfolder/answer.png" with DIFFERENT student content!
    zip2_path = out_dir / "dummy_batch2.zip"
    with zipfile.ZipFile(zip2_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("group_A/subfolder/answer.png", stu_b_q1)  # Intentionally identical relpath!
        zf.writestr("group_C/q1_c.png", stu_c_q1)
        zf.writestr("group_C/q2_c.png", stu_c_q2)
    generated["zip2"] = zip2_path

    # 3. Standalone PNGs: Japanese+space name, Duplicate content, Unassigned, Corrupt PNG, Reference PNG
    jp_space_path = out_dir / "提出 問2 ダミー学生B.png"
    jp_space_path.write_bytes(stu_b_q2)
    generated["jp_space_png"] = jp_space_path

    dup_path = out_dir / "duplicate_copy_studentA_q1p1.png"
    dup_path.write_bytes(stu_a_q1_p1)  # Identical SHA-256 to group_A/subfolder/answer.png in zip1!
    generated["duplicate_png"] = dup_path

    unassigned_path = out_dir / "未割当_確認用ダミー画像.png"
    unassigned_path.write_bytes(unassigned_png)
    generated["unassigned_png"] = unassigned_path

    corrupt_path = out_dir / "broken_standalone.png"
    corrupt_path.write_bytes(b"\x89PNG\r\n\x1a\nCORRUPTED_DATA")
    generated["corrupt_png"] = corrupt_path

    ref_path = out_dir / "dummy_reference_diagram.png"
    ref_path.write_bytes(make_dummy_ref_png_bytes())
    generated["ref_png"] = ref_path

    if include_security_samples:
        unsafe_zip = out_dir / "test_unsafe_paths.zip"
        with zipfile.ZipFile(unsafe_zip, "w") as zf:
            zf.writestr("../escape_parent.png", stu_c_q1)
            zf.writestr("/abs/root.png", stu_c_q1)
            zf.writestr("C:\\windows_abs.png", stu_c_q1)
            zf.writestr("safe_valid.png", stu_c_q2)
        generated["unsafe_zip"] = unsafe_zip

    return generated


def seed_demo_project(cfg: AppConfig, dummy_files: dict[str, Path]) -> dict:
    """Create a clearly distinguished demo project pre-populated with dummy answers."""
    proj = create_project(
        cfg.projects_dir,
        "【デモ用】ダミー採点サンプル（3名×2設問）",
        is_demo=True,
    )
    pid = proj["id"]
    pdir = project_dir_for(cfg.projects_dir, pid)
    ts = now_iso()

    # 1. Create fictional students & dummy questions
    with db_session(cfg.projects_dir, pid) as conn:
        students = [
            (new_id("stu"), "ダミー学生A", "000101", "架空 太郎", 0),
            (new_id("stu"), "ダミー学生B", "000102", "架空 花子", 1),
            (new_id("stu"), "ダミー学生C", "000103", "架空 次郎", 2),
        ]
        questions = [
            (
                new_id("qst"),
                "ダミー問1（計算）",
                "【ダミー設定】方程式 2x + 3 = 11 を解き、途中式を示せ。",
                1000,  # 10.00点
                "【ダミー設定】\n2x + 3 = 11\n2x = 8\nx = 4",
                "【ダミー設定】\n・移項と途中式が正しい: 5点\n・最終解答 x = 4 が正しい: 5点\n・小数点（例: 7.5）も入力可能です。",
                "【ダミー参照】sample_answer_guide.pdf p.1（自動取得しません）",
                0,
            ),
            (
                new_id("qst"),
                "ダミー問2（記述）",
                "【ダミー設定】一次関数 y = 2x + 3 のグラフの特徴を簡潔に述べよ。",
                500,  # 5.00点
                "【ダミー設定】\n傾き2で右上がりの直線であり、y切片は3である。",
                "【ダミー設定】\n・傾きまたは単調増加への言及: 2.5点\n・切片への言及: 2.5点",
                "【ダミー参照】sample_slides.pptx slide 4（自動取得しません）",
                1,
            ),
        ]
        with transaction(conn):
            for s in students:
                conn.execute(
                    """
                    INSERT INTO students (id, label, student_number, full_name, sort_order, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (*s, ts, ts),
                )
            for q in questions:
                conn.execute(
                    """
                    INSERT INTO questions (
                        id, name, prompt, max_score_x100, model_answer, rubric,
                        reference_info, sort_order, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (*q, ts, ts),
                )

            # Attach dummy reference PNG to Q1
            ref_bytes = dummy_files["ref_png"].read_bytes()
            w, h, sha = validate_png_bytes(ref_bytes)
            rid = new_id("ref")
            stored_ref = f"{rid}.png"
            atomic_write_bytes(pdir / "ref_assets" / stored_ref, ref_bytes)
            conn.execute(
                """
                INSERT INTO question_ref_images (
                    id, question_id, stored_filename, original_filename,
                    sha256, size_bytes, width, height, sort_order, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (rid, questions[0][0], stored_ref, dummy_files["ref_png"].name, sha, len(ref_bytes), w, h, ts),
            )
            touch_project(conn, ts)

    # 2. Import dummy ZIPs and PNGs through the real importer
    upload_paths = [
        dummy_files["zip1"],
        dummy_files["zip2"],
        dummy_files["jp_space_png"],
        dummy_files["duplicate_png"],
        dummy_files["unassigned_png"],
    ]
    opened = []
    try:
        for p in upload_paths:
            fh = p.open("rb")
            opened.append((p.name, fh))
        report = import_uploaded_files(cfg, pid, opened)
    finally:
        for _, fh in opened:
            fh.close()

    # 3. Assign images to the 3 students x 2 questions (leaving duplicate & unassigned untouched!)
    imported = report["imported"]

    def find_img(zip_name: str, rel_suffix: str) -> str:
        for item in imported:
            if item["original_zip"] == zip_name and item["original_relpath"].endswith(rel_suffix):
                return item["id"]
        raise RuntimeError(f"Dummy image not found: {zip_name} / {rel_suffix}")

    stu_a, stu_b, stu_c = students[0][0], students[1][0], students[2][0]
    q1, q2 = questions[0][0], questions[1][0]

    mapping = [
        (stu_a, q1, [find_img("dummy_batch1.zip", "subfolder/answer.png"), find_img("dummy_batch1.zip", "subfolder/answer_p2.png")]),
        (stu_a, q2, [find_img("dummy_batch1.zip", "ダミー問2 解答.png")]),
        (stu_b, q1, [find_img("dummy_batch2.zip", "subfolder/answer.png")]),
        (stu_b, q2, [find_img("", "提出 問2 ダミー学生B.png")]),
        (stu_c, q1, [find_img("dummy_batch2.zip", "q1_c.png")]),
        (stu_c, q2, [find_img("dummy_batch2.zip", "q2_c.png")]),
    ]

    with db_session(cfg.projects_dir, pid) as conn:
        with transaction(conn):
            for sid, qid, img_ids in mapping:
                aid = new_id("ans")
                conn.execute(
                    """
                    INSERT INTO answers (id, student_id, question_id, score_x100, status, comment, hold_reason, updated_at)
                    VALUES (?, ?, ?, NULL, 'ungraded', '', '', ?)
                    """,
                    (aid, sid, qid, ts),
                )
                for page_idx, iid in enumerate(img_ids):
                    conn.execute(
                        "INSERT INTO answer_images (answer_id, image_id, page_order) VALUES (?, ?, ?)",
                        (aid, iid, page_idx),
                    )
            touch_project(conn, ts)

    return {"project": proj, "import_report": report}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="開発・検証用ダミーデータ（PNG/ZIP）を生成します。")
    parser.add_argument(
        "--out-dir",
        type=str,
        default=str(ROOT_DIR / "dummy_inputs"),
        help="ダミーPNG/ZIPファイルの出力先フォルダ",
    )
    parser.add_argument(
        "--seed-project",
        action="store_true",
        help="ダミーファイルを自動取り込み・対応付け済みのデモ用プロジェクトも作成する",
    )
    parser.add_argument(
        "--with-security-samples",
        action="store_true",
        help="パストラバーサル検証用の不正ZIPサンプルも生成する",
    )
    parser.add_argument(
        "--data-dir",
        type=str,
        default=None,
        help="--seed-project 時のデータ保存先（既定: local_grader/data）",
    )
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir).resolve()
    files = generate_dummy_input_files(out_dir, include_security_samples=args.with_security_samples)
    print(f"ダミー入力ファイルを生成しました: {out_dir}")
    for key, path in files.items():
        print(f"  - {key}: {path.name}")

    if args.seed_project:
        cfg = AppConfig.from_env({"data_dir": args.data_dir} if args.data_dir else None)
        res = seed_demo_project(cfg, files)
        rep = res["import_report"]
        print("")
        print(f"デモ用プロジェクトを作成しました: {res['project']['name']} (ID: {res['project']['id']})")
        print(
            f"  取り込み結果: 成功 {rep['imported_count']} / 重複検出 {rep['duplicate_count']} / "
            f"スキップ {rep['skipped_count']} / エラー {rep['error_count']}"
        )
        print(f"  保存先: {cfg.projects_dir / res['project']['id']}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
