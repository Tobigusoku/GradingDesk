"""Automated verification suite covering A02-A04, A06-A12 for local_grader."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
import shutil
import sqlite3
import stat
import sys
import zipfile

from openpyxl import load_workbook
import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app import create_app
from app.config import AppConfig
from app.exporter import EXPORT_COLUMNS
from scripts.generate_dummy_data import (
    generate_dummy_input_files,
    make_dummy_png_bytes,
    seed_demo_project,
)


@pytest.fixture()
def app_ctx(tmp_path: Path):
    data_dir = tmp_path / "data"
    app = create_app({"data_dir": data_dir, "testing": True})
    client = app.test_client()
    token = app.config["CSRF_TOKEN"]
    headers = {"X-CSRF-Token": token}
    return app, client, headers, data_dir


def _post_json(client, headers, url, payload):
    return client.post(url, json=payload, headers=headers)


def _put_json(client, headers, url, payload):
    return client.put(url, json=payload, headers=headers)


def _patch_json(client, headers, url, payload):
    return client.patch(url, json=payload, headers=headers)


# ---------------------------------------------------------------------------
# A02: Multi-PNG & Multi-ZIP Import, Same Filename Isolation, Duplicates
# ---------------------------------------------------------------------------
def test_a02_import_multi_zip_png_same_name_and_duplicates(app_ctx, tmp_path: Path):
    _, client, headers, _ = app_ctx
    dummy_dir = tmp_path / "dummy_src"
    dummy_files = generate_dummy_input_files(dummy_dir)

    pid = _post_json(client, headers, "/api/projects", {"name": "A02テスト"}).get_json()["project"]["id"]

    # Simultaneous upload of 2 ZIPs (with identical inner path) + JP space PNG + duplicate PNG + unassigned PNG
    upload_list = [
        dummy_files["zip1"],
        dummy_files["zip2"],
        dummy_files["jp_space_png"],
        dummy_files["duplicate_png"],
        dummy_files["unassigned_png"],
        dummy_files["corrupt_png"],
    ]
    opened = [p.open("rb") for p in upload_list]
    try:
        data = {"files": [(fh, p.name) for fh, p in zip(opened, upload_list)]}
        resp = client.post(
            f"/api/projects/{pid}/import",
            data=data,
            headers=headers,
            content_type="multipart/form-data",
        )
    finally:
        for fh in opened:
            fh.close()

    assert resp.status_code == 200
    report = resp.get_json()["report"]
    # zip1 has 3 valid PNGs + 1 valid PNG inside nested_inner.zip (depth 2) + 1 corrupt PNG + 1 txt
    # zip2 has 3 valid PNGs (including same relpath group_A/subfolder/answer.png)
    # standalone: jp_space + duplicate + unassigned (3 valid) + corrupt (1 error)
    assert report["imported_count"] == 10
    assert report["duplicate_count"] == 2  # nested_inner.zip/inside_nested.png matches q1_c, plus duplicate_copy matches p1
    assert report["error_count"] == 2      # 1 corrupt inside zip1 + 1 corrupt standalone
    assert report["skipped_count"] == 1    # 1 txt

    # Verify same relpath in zip1 & zip2 did NOT overwrite each other (different hashes & IDs)
    imgs = client.get(f"/api/projects/{pid}/images?filter=all").get_json()["images"]
    assert len(imgs) == 10
    same_path_imgs = [i for i in imgs if i["original_relpath"] == "group_A/subfolder/answer.png"]
    assert len(same_path_imgs) == 2
    assert same_path_imgs[0]["id"] != same_path_imgs[1]["id"]
    assert same_path_imgs[0]["sha256"] != same_path_imgs[1]["sha256"]
    assert {i["original_zip"] for i in same_path_imgs} == {"dummy_batch1.zip", "dummy_batch2.zip"}

    # Delete original source files and verify managed copies are still served
    shutil.rmtree(dummy_dir)
    for img in same_path_imgs:
        r_file = client.get(f"/api/projects/{pid}/images/{img['id']}/file")
        assert r_file.status_code == 200
        assert r_file.data[:8] == b"\x89PNG\r\n\x1a\n"
        r_thumb = client.get(f"/api/projects/{pid}/images/{img['id']}/thumb")
        assert r_thumb.status_code == 200


def test_a02_two_level_nested_zip_box_workflow(app_ctx):
    """Box-style outer ZIP (01.zip) -> per-student inner ZIPs -> subfolder PNGs, with depth=2 guard & CP932 decoding."""
    _, client, headers, _ = app_ctx
    pid = _post_json(client, headers, "/api/projects", {"name": "二重ZIPテスト"}).get_json()["project"]["id"]

    png_a1 = make_dummy_png_bytes("A1", ["Student A page 1"], width=200, height=140)
    png_a2 = make_dummy_png_bytes("A2", ["Student A page 2"], width=200, height=140)
    png_b1 = make_dummy_png_bytes("B1", ["Student B CP932"], width=200, height=140)
    png_c1 = make_dummy_png_bytes("C1", ["Student C ok"], width=200, height=140)

    # Inner ZIP A (normal subfolders)
    inner_a = io.BytesIO()
    with zipfile.ZipFile(inner_a, "w") as zf:
        zf.writestr("submit_A/page1.png", png_a1)
        zf.writestr("submit_A/page2.png", png_a2)

    # Inner ZIP B (genuine non-UTF8 CP932-encoded Japanese filename, as created by Japanese Windows Explorer)
    cp932_name = "提出/問1.png"
    cp932_bytes = cp932_name.encode("cp932")
    placeholder = ("x" * (len(cp932_bytes) - 4) + ".png").encode("ascii")
    inner_b_tmp = io.BytesIO()
    with zipfile.ZipFile(inner_b_tmp, "w") as zf:
        zf.writestr(placeholder.decode("ascii"), png_b1)
    # Replace ASCII placeholder bytes with exact-length CP932 bytes (flag bit 0x800 remains 0)
    inner_b_bytes = inner_b_tmp.getvalue().replace(placeholder, cp932_bytes)

    # 3rd-level ZIP (should be skipped safely due to max_zip_depth=2)
    deep_zip = io.BytesIO()
    with zipfile.ZipFile(deep_zip, "w") as zf:
        zf.writestr("too_deep.png", png_c1)

    # Inner ZIP C (contains traversal + 3rd-level zip + 1 valid PNG)
    inner_c = io.BytesIO()
    with zipfile.ZipFile(inner_c, "w") as zf:
        zf.writestr("../escape_from_inner.png", png_c1)
        zf.writestr("third_level.zip", deep_zip.getvalue())
        zf.writestr("valid_c.png", png_c1)

    # Outer Box ZIP (01.zip)
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w") as zf:
        zf.writestr("01/studentA.zip", inner_a.getvalue())
        zf.writestr("01/studentB.zip", inner_b_bytes)
        zf.writestr("01/studentC.zip", inner_c.getvalue())
        zf.writestr("01/broken_inner.zip", b"NOT_A_ZIP")
    outer.seek(0)

    resp = client.post(
        f"/api/projects/{pid}/import",
        data={"files": (outer, "01.zip")},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    rep = resp.get_json()["report"]
    assert rep["imported_count"] == 4
    assert rep["skipped_count"] == 1  # third_level.zip skipped at depth limit
    assert rep["error_count"] == 2    # ../escape_from_inner.png + broken_inner.zip

    relpaths = {img["original_relpath"] for img in rep["imported"]}
    assert relpaths == {
        "01/studentA.zip/submit_A/page1.png",
        "01/studentA.zip/submit_A/page2.png",
        "01/studentB.zip/提出/問1.png",
        "01/studentC.zip/valid_c.png",
    }
    assert all(img["original_zip"] == "01.zip" for img in rep["imported"])


def test_a02_jpg_heic_webp_import_display_and_backup_restore(app_ctx, tmp_path: Path):
    """JPG (with EXIF rotation), HEIC, and WEBP import, browser display serving, and backup/restore."""
    from PIL import Image
    import pillow_heif

    pillow_heif.register_heif_opener()

    _, client, headers, _ = app_ctx
    pid = _post_json(client, headers, "/api/projects", {"name": "JPG_HEICテスト"}).get_json()["project"]["id"]

    # Create real JPEG with EXIF orientation=6 (rotated 90 deg: raw 300x180 -> display 180x300)
    raw_img = Image.new("RGB", (300, 180), (240, 245, 255))
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: Rotate 90 CW
    jpg_buf = io.BytesIO()
    raw_img.save(jpg_buf, format="JPEG", exif=exif)
    jpg_bytes = jpg_buf.getvalue()

    # Create real HEIC via pillow-heif
    heic_buf = io.BytesIO()
    Image.new("RGB", (240, 160), (255, 240, 230)).save(heic_buf, format="HEIF")
    heic_bytes = heic_buf.getvalue()

    # Create real WEBP
    webp_buf = io.BytesIO()
    Image.new("RGB", (220, 150), (235, 255, 240)).save(webp_buf, format="WEBP")
    webp_bytes = webp_buf.getvalue()

    # Pack into 2-level Box-like ZIP along with fake corrupt .heic
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("photo_vertical.JPG", jpg_bytes)
        zf.writestr("iphone_shot.HEIC", heic_bytes)
        zf.writestr("corrupt_fake.heic", b"NOT_REAL_HEIC")
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w") as zf:
        zf.writestr("01/stu1.zip", inner.getvalue())
    outer.seek(0)

    resp = client.post(
        f"/api/projects/{pid}/import",
        data={
            "files": [
                (outer, "01.zip"),
                (io.BytesIO(webp_bytes), "standalone.webp"),
            ]
        },
        headers=headers,
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    rep = resp.get_json()["report"]
    assert rep["imported_count"] == 3
    assert rep["error_count"] == 1  # corrupt_fake.heic rejected

    by_name = {i["original_filename"]: i for i in rep["imported"]}
    # EXIF-rotated JPEG reports upright display dimensions (180x300)
    assert (by_name["photo_vertical.JPG"]["width"], by_name["photo_vertical.JPG"]["height"]) == (180, 300)

    # HEIC serves browser-compatible JPEG on /file and PNG on /thumb
    r_heic_file = client.get(f"/api/projects/{pid}/images/{by_name['iphone_shot.HEIC']['id']}/file")
    assert r_heic_file.status_code == 200
    assert r_heic_file.mimetype == "image/jpeg"
    assert r_heic_file.data[:2] == b"\xff\xd8"

    r_jpg_file = client.get(f"/api/projects/{pid}/images/{by_name['photo_vertical.JPG']['id']}/file")
    assert r_jpg_file.status_code == 200
    assert r_jpg_file.mimetype == "image/jpeg"

    r_webp_file = client.get(f"/api/projects/{pid}/images/{by_name['standalone.webp']['id']}/file")
    assert r_webp_file.status_code == 200
    assert r_webp_file.mimetype == "image/webp"

    for item in rep["imported"]:
        r_thumb = client.get(f"/api/projects/{pid}/images/{item['id']}/thumb")
        assert r_thumb.status_code == 200
        assert r_thumb.mimetype == "image/png"

    # Backup and restore project containing JPG / HEIC / WEBP originals
    bkp = _post_json(client, headers, f"/api/projects/{pid}/backup", {}).get_json()["backup"]
    bkp_bytes = Path(bkp["path"]).read_bytes()
    r_res = client.post(
        "/api/projects/restore",
        data={"file": (io.BytesIO(bkp_bytes), bkp["filename"])},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert r_res.status_code == 201
    new_pid = r_res.get_json()["project"]["id"]
    restored_heic = client.get(f"/api/projects/{new_pid}/images/{by_name['iphone_shot.HEIC']['id']}/file")
    assert restored_heic.status_code == 200
    assert restored_heic.mimetype == "image/jpeg"


def test_a02_pdf_multipage_and_folder_auto_student_mapping(app_ctx):
    """Multi-page PDF auto-rendering + Box folder (01/ID_Name/zip/files) auto student mapping."""
    from PIL import Image

    _, client, headers, _ = app_ctx
    pid = _post_json(client, headers, "/api/projects", {"name": "PDF自動割当テスト"}).get_json()["project"]["id"]

    # Build a genuine 2-page PDF locally using Pillow
    pdf_p1 = Image.new("RGB", (400, 300), (255, 250, 240))
    pdf_p2 = Image.new("RGB", (400, 300), (240, 250, 255))
    pdf_buf = io.BytesIO()
    pdf_p1.save(pdf_buf, format="PDF", save_all=True, append_images=[pdf_p2])
    pdf_bytes = pdf_buf.getvalue()

    # Build student A's inner ZIP with 2 JPEGs (out of order in ZIP to verify natural sort)
    jpg1_buf = io.BytesIO()
    Image.new("RGB", (240, 180), (250, 240, 240)).save(jpg1_buf, format="JPEG")
    jpg2_buf = io.BytesIO()
    Image.new("RGB", (240, 180), (240, 240, 250)).save(jpg2_buf, format="JPEG")

    inner_a = io.BytesIO()
    with zipfile.ZipFile(inner_a, "w") as zf:
        zf.writestr("sub/ans_2.jpeg", jpg2_buf.getvalue())
        zf.writestr("sub/ans_1.jpeg", jpg1_buf.getvalue())

    # Build a 15-page PDF (e.g. accidentally uploaded lecture slides) -> must be rejected!
    slide_pages = [Image.new("RGB", (200, 150), (245, 245, 245)) for _ in range(15)]
    slides_buf = io.BytesIO()
    slide_pages[0].save(slides_buf, format="PDF", save_all=True, append_images=slide_pages[1:])
    slides_pdf_bytes = slides_buf.getvalue()

    # Outer Box ZIP: 01/24FI070_山田太郎/回答.zip/... + 01/24FI071佐藤花子/report.pdf + 15-page lecture slides + loose 01/stray.jpg
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w") as zf:
        zf.writestr("01/24FI070_山田太郎/回答.zip", inner_a.getvalue())
        zf.writestr("01/24FI071佐藤花子/report.pdf", pdf_bytes)
        zf.writestr("01/24FI072_誤提出/lecture_slides.pdf", slides_pdf_bytes)
        zf.writestr("01/stray.jpg", jpg1_buf.getvalue())
    outer.seek(0)

    imp = client.post(
        f"/api/projects/{pid}/import",
        data={"files": (outer, "01.zip")},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert imp.status_code == 200
    rep = imp.get_json()["report"]
    # 2 JPEGs (stu A) + 2 rendered PDF pages (stu B) + 1 stray JPG = 5 imported; 15-page PDF rejected (1 error)
    assert rep["imported_count"] == 5
    assert rep["error_count"] == 1
    assert "15ページ" in rep["errors"][0]["reason"]

    # Auto-assign preview should detect 2 students (24FI070, 24FI071) and leave 1 stray unmatched
    pv = client.get(f"/api/projects/{pid}/assignments/auto-preview").get_json()["preview"]
    assert pv["group_count"] == 2
    assert pv["matched_images"] == 4
    assert pv["unmatched_count"] == 1
    assert [(g["student_number"], g["full_name"], g["image_count"]) for g in pv["groups"]] == [
        ("24FI070", "山田太郎", 2),
        ("24FI071", "佐藤花子", 2),
    ]

    # Apply auto-assignment (creating default question since project has none yet)
    apply_res = _post_json(
        client,
        headers,
        f"/api/projects/{pid}/assignments/auto-apply",
        {"create_default_question": True},
    )
    assert apply_res.status_code == 200
    res_data = apply_res.get_json()
    assert res_data["result"]["created_students"] == 2
    assert res_data["result"]["assigned_images"] == 4
    assert res_data["result"]["created_question"] is True
    assert res_data["stats"]["unassigned_images"] == 1  # stray.jpg remained unassigned

    # Verify natural sort put ans_1.jpeg before ans_2.jpeg and PDF p01 before p02
    answers = client.get(f"/api/projects/{pid}/answers").get_json()["answers"]
    assert len(answers) == 2
    by_snum = {a["student_number"]: a for a in answers}
    assert [i["original_filename"] for i in by_snum["24FI070"]["images"]] == ["ans_1.jpeg", "ans_2.jpeg"]
    assert [i["original_filename"] for i in by_snum["24FI071"]["images"]] == [
        "report.pdf [p01/02]",
        "report.pdf [p02/02]",
    ]
    # Verify rendered PDF pages serve as valid PNG
    for img in by_snum["24FI071"]["images"]:
        r_pdf_page = client.get(f"/api/projects/{pid}/images/{img['id']}/file")
        assert r_pdf_page.status_code == 200
        assert r_pdf_page.mimetype == "image/png"


# ---------------------------------------------------------------------------
# A03: Invalid Inputs, Unsafe ZIP Paths, Symlinks, Actual Decompressed Limits
# ---------------------------------------------------------------------------
def test_a03_unsafe_zip_paths_and_symlinks_rejected(app_ctx, tmp_path: Path):
    _, client, headers, data_dir = app_ctx
    pid = _post_json(client, headers, "/api/projects", {"name": "A03安全性"}).get_json()["project"]["id"]

    valid_png = make_dummy_png_bytes("Valid", ["Safe PNG"], width=320, height=200)
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("../escape.png", valid_png)
        zf.writestr("/abs/root.png", valid_png)
        zf.writestr("C:\\Windows\\evil.png", valid_png)
        zf.writestr("\\\\server\\share\\unc.png", valid_png)
        # Symlink entry
        sym_info = zipfile.ZipInfo("link.png")
        sym_info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(sym_info, "/etc/passwd")
        # Valid entry in same ZIP should still succeed!
        zf.writestr("ok_dir/good.png", valid_png)
    zbuf.seek(0)

    resp = client.post(
        f"/api/projects/{pid}/import",
        data={"files": (zbuf, "unsafe_mix.zip")},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    rep = resp.get_json()["report"]
    assert rep["imported_count"] == 1
    assert rep["error_count"] == 5
    assert not (data_dir / "escape.png").exists()


def test_a03_decompressed_size_and_count_limits(tmp_path: Path):
    # Use small limits to verify actual stream enforcement without generating huge files
    data_dir = tmp_path / "data_lim"
    app = create_app(
        {
            "data_dir": data_dir,
            "testing": True,
            "max_file_bytes": 4096,
            "max_import_files": 2,
            "max_import_total_bytes": 10000,
        }
    )
    client = app.test_client()
    headers = {"X-CSRF-Token": app.config["CSRF_TOKEN"]}
    pid = _post_json(client, headers, "/api/projects", {"name": "上限テスト"}).get_json()["project"]["id"]

    # Create a highly compressible fake PNG payload larger than 4096 bytes when decompressed
    small_png = make_dummy_png_bytes("S", ["ok"], width=120, height=80)
    assert len(small_png) < 4096
    oversized_bytes = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 10000)

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a_ok.png", small_png)
        zf.writestr("b_huge.png", oversized_bytes)
        zf.writestr("c_third_over_count.png", small_png)
    zbuf.seek(0)

    resp = client.post(
        f"/api/projects/{pid}/import",
        data={"files": (zbuf, "limits.zip")},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    rep = resp.get_json()["report"]
    assert rep["imported_count"] == 1  # a_ok.png succeeded and was preserved
    assert rep["error_count"] == 2     # b_huge exceeded per-file bytes; c_third exceeded max_import_files=2
    assert rep["limit_reached"] is True


# ---------------------------------------------------------------------------
# A04, A06, A07: Mapping, Page Order, Reassign Guard, Score Validation, Max Score Guard
# ---------------------------------------------------------------------------
def test_a04_a06_a07_mapping_scoring_and_guards(app_ctx, tmp_path: Path):
    _, client, headers, _ = app_ctx
    pid = _post_json(client, headers, "/api/projects", {"name": "採点テスト"}).get_json()["project"]["id"]

    s1 = _post_json(
        client, headers, f"/api/projects/{pid}/students", {"label": "学生A", "student_number": "000101"}
    ).get_json()["student"]["id"]
    s2 = _post_json(
        client, headers, f"/api/projects/{pid}/students", {"label": "学生B", "student_number": "000102"}
    ).get_json()["student"]["id"]

    q1 = _post_json(
        client,
        headers,
        f"/api/projects/{pid}/questions",
        {"name": "問1", "max_score": "10", "model_answer": "x=4", "rubric": "途中式5点"},
    ).get_json()["question"]["id"]
    q2 = _post_json(
        client,
        headers,
        f"/api/projects/{pid}/questions",
        {"name": "問2", "max_score": "5", "model_answer": "傾き2"},
    ).get_json()["question"]["id"]

    # Upload 3 valid PNGs
    p1 = make_dummy_png_bytes("P1", ["1"], width=240, height=160)
    p2 = make_dummy_png_bytes("P2", ["2"], width=240, height=160)
    p3 = make_dummy_png_bytes("P3", ["3"], width=240, height=160)
    imp = client.post(
        f"/api/projects/{pid}/import",
        data={
            "files": [
                (io.BytesIO(p1), "p1.png"),
                (io.BytesIO(p2), "p2.png"),
                (io.BytesIO(p3), "p3.png"),
            ]
        },
        headers=headers,
        content_type="multipart/form-data",
    ).get_json()["report"]["imported"]
    img1, img2, img3 = imp[0]["id"], imp[1]["id"], imp[2]["id"]

    # Assign 2 pages to (s1, q1) -> single answer row, not doubled!
    res_assign = _post_json(
        client,
        headers,
        f"/api/projects/{pid}/assignments",
        {"student_id": s1, "question_id": q1, "image_ids": [img1, img2]},
    )
    assert res_assign.status_code == 200
    ans_a1 = res_assign.get_json()["answer"]
    assert ans_a1["page_count"] == 2
    assert [i["id"] for i in ans_a1["images"]] == [img1, img2]

    # Manual page reorder -> reverse [img2, img1]
    res_reord = _put_json(
        client,
        headers,
        f"/api/projects/{pid}/answers/{ans_a1['id']}/pages",
        {"image_ids": [img2, img1]},
    )
    assert res_reord.status_code == 200
    assert [i["id"] for i in res_reord.get_json()["answer"]["images"]] == [img2, img1]

    # Assign img3 to (s2, q1)
    ans_b1 = _post_json(
        client,
        headers,
        f"/api/projects/{pid}/assignments",
        {"student_id": s2, "question_id": q1, "image_ids": [img3]},
    ).get_json()["answer"]

    # A06: Reject invalid scores & invalid grade_mark (graded with neither mark nor score, out-of-range, etc.)
    for bad_payload in [
        {"score": "", "grade_mark": "", "status": "graded"},
        {"score": "", "grade_mark": "invalid_mark", "status": "graded"},
        {"score": "-1", "status": "graded"},
        {"score": "10.01", "status": "graded"},
        {"score": "5.125", "status": "graded"},
        {"score": "NaN", "status": "graded"},
        {"score": "Infinity", "status": "graded"},
        {"score": "abc", "status": "ungraded"},
    ]:
        r_bad = _put_json(client, headers, f"/api/projects/{pid}/answers/{ans_a1['id']}", bad_payload)
        assert r_bad.status_code == 400

    # Valid ◯ auto-fills full max_score (10) even when score is omitted!
    r_mark_only = _put_json(
        client,
        headers,
        f"/api/projects/{pid}/answers/{ans_a1['id']}",
        {"grade_mark": "circle", "score": "", "status": "graded", "comment": "丸で満点自動入力"},
    )
    assert r_mark_only.status_code == 200
    assert r_mark_only.get_json()["answer"]["grade_mark"] == "circle"
    assert r_mark_only.get_json()["answer"]["grade_mark_label"] == "◯"
    assert r_mark_only.get_json()["answer"]["score"] == "10"

    # △ without manual partial score MUST be rejected (HTTP 400)
    r_tri_empty = _put_json(
        client,
        headers,
        f"/api/projects/{pid}/answers/{ans_a1['id']}",
        {"grade_mark": "triangle", "score": "", "status": "graded"},
    )
    assert r_tri_empty.status_code == 400

    # Valid decimal score + triangle mark on ans_a1 (7.25 + △)
    r_ok = _put_json(
        client,
        headers,
        f"/api/projects/{pid}/answers/{ans_a1['id']}",
        {"grade_mark": "triangle", "score": "7.25", "status": "graded", "comment": "良好"},
    )
    assert r_ok.status_code == 200
    assert r_ok.get_json()["answer"]["grade_mark"] == "triangle"
    assert r_ok.get_json()["answer"]["score"] == "7.25"
    assert r_ok.get_json()["answer"]["score_x100"] == 725

    # Valid × auto-fills 0 even when score is omitted!
    r_zero = _put_json(
        client,
        headers,
        f"/api/projects/{pid}/answers/{ans_b1['id']}",
        {"grade_mark": "cross", "score": "", "status": "graded", "comment": "バツで0点自動入力"},
    )
    assert r_zero.status_code == 200
    assert r_zero.get_json()["answer"]["grade_mark"] == "cross"
    assert r_zero.get_json()["answer"]["score"] == "0"
    assert r_zero.get_json()["answer"]["score_x100"] == 0

    # Lowering q1 max_score below 7.25 MUST be rejected (HTTP 409) without truncating!
    r_low = _patch_json(client, headers, f"/api/projects/{pid}/questions/{q1}", {"max_score": "5"})
    assert r_low.status_code == 409
    assert len(r_low.get_json()["conflicts"]) == 1
    assert r_low.get_json()["conflicts"][0]["score"] == "7.25"

    # Reassigning img1 from graded ans_a1 to (s2, q2) requires confirmation (HTTP 409)
    r_need_conf = _post_json(
        client,
        headers,
        f"/api/projects/{pid}/assignments",
        {"student_id": s2, "question_id": q2, "image_ids": [img1]},
    )
    assert r_need_conf.status_code == 409
    assert r_need_conf.get_json()["requires_confirmation"] is True

    # Confirm reassign: img1 moves, but score 7.25 stays on ans_a1 and is NOT moved to (s2, q2)!
    r_conf = _post_json(
        client,
        headers,
        f"/api/projects/{pid}/assignments",
        {"student_id": s2, "question_id": q2, "image_ids": [img1], "confirm_reassign": True},
    )
    assert r_conf.status_code == 200
    ans_b2 = r_conf.get_json()["answer"]
    assert ans_b2["score"] == ""
    assert ans_b2["status"] == "ungraded"
    recheck_a1 = client.get(f"/api/projects/{pid}/answers/{ans_a1['id']}").get_json()["answer"]
    assert recheck_a1["score"] == "7.25"

    # A07: Sorting & filtering never alters answer IDs or score associations
    by_q = client.get(f"/api/projects/{pid}/answers?sort_mode=by_question").get_json()["answers"]
    by_s = client.get(f"/api/projects/{pid}/answers?sort_mode=by_student").get_json()["answers"]
    assert {a["id"]: a["score"] for a in by_q} == {a["id"]: a["score"] for a in by_s}


# ---------------------------------------------------------------------------
# A08 & A09: Persistence Across Restart & Simulated DB Write Failure
# ---------------------------------------------------------------------------
def test_a08_restart_persistence_and_a09_save_failure(tmp_path: Path, monkeypatch):
    data_dir = tmp_path / "data_persist"
    dummy_dir = tmp_path / "dummy_src"
    cfg = AppConfig.from_env({"data_dir": data_dir})
    files = generate_dummy_input_files(dummy_dir)
    seeded = seed_demo_project(cfg, files)
    pid = seeded["project"]["id"]

    # Session 1: Grade an answer and hold another
    app1 = create_app({"data_dir": data_dir, "testing": True})
    c1 = app1.test_client()
    h1 = {"X-CSRF-Token": app1.config["CSRF_TOKEN"]}
    answers1 = c1.get(f"/api/projects/{pid}/answers").get_json()["answers"]
    a0, a1 = answers1[0], answers1[1]

    assert _put_json(
        c1,
        h1,
        f"/api/projects/{pid}/answers/{a0['id']}",
        {"score": "8.5", "status": "graded", "comment": "よくできました\n2行目"},
    ).status_code == 200
    assert _put_json(
        c1,
        h1,
        f"/api/projects/{pid}/answers/{a1['id']}",
        {"score": "3", "status": "hold", "comment": "", "hold_reason": "別解を確認"},
    ).status_code == 200

    # A09: Simulate SQLite write error during save
    from app import routes as routes_mod

    orig_tx = routes_mod.transaction

    def failing_tx(_conn):
        raise sqlite3.OperationalError("simulated disk full / lock failure")

    monkeypatch.setattr(routes_mod, "transaction", failing_tx)
    r_fail = _put_json(
        c1,
        h1,
        f"/api/projects/{pid}/answers/{a0['id']}",
        {"score": "1", "status": "graded", "comment": "上書きされるべきでない"},
    )
    assert r_fail.status_code == 500
    monkeypatch.setattr(routes_mod, "transaction", orig_tx)

    # Session 2: Brand-new app instance (simulates full restart)
    app2 = create_app({"data_dir": data_dir, "testing": True})
    c2 = app2.test_client()
    restored_a0 = c2.get(f"/api/projects/{pid}/answers/{a0['id']}").get_json()["answer"]
    restored_a1 = c2.get(f"/api/projects/{pid}/answers/{a1['id']}").get_json()["answer"]
    assert restored_a0["score"] == "8.5"
    assert restored_a0["status"] == "graded"
    assert restored_a0["comment"] == "よくできました\n2行目"
    assert restored_a1["score"] == "3"
    assert restored_a1["status"] == "hold"
    assert restored_a1["hold_reason"] == "別解を確認"


# ---------------------------------------------------------------------------
# A10: CSV & XLSX Export (Formula Injection, Leading Zeros, Blank vs 0, No Overwrite)
# ---------------------------------------------------------------------------
def test_a10_csv_and_xlsx_export_integrity(tmp_path: Path):
    data_dir = tmp_path / "data_export"
    dummy_dir = tmp_path / "dummy_src"
    cfg = AppConfig.from_env({"data_dir": data_dir})
    files = generate_dummy_input_files(dummy_dir)
    pid = seed_demo_project(cfg, files)["project"]["id"]

    app = create_app({"data_dir": data_dir, "testing": True})
    client = app.test_client()
    headers = {"X-CSRF-Token": app.config["CSRF_TOKEN"]}

    answers = client.get(f"/api/projects/{pid}/answers?sort_mode=by_question").get_json()["answers"]
    # 6 answers total (3 students x 2 questions), plus 2 unassigned images (duplicate + unassigned)
    assert len(answers) == 6

    # Set diverse edge cases:
    # answers[0]: ◯ + 7.5 graded with formula-starting comment & newline & comma
    _put_json(
        client,
        headers,
        f"/api/projects/{pid}/answers/{answers[0]['id']}",
        {"grade_mark": "circle", "score": "7.5", "status": "graded", "comment": "=SUM(A1:A2), 日本語\n改行テスト"},
    )
    # answers[1]: × + 0 graded with leading-space formula comment
    _put_json(
        client,
        headers,
        f"/api/projects/{pid}/answers/{answers[1]['id']}",
        {"grade_mark": "cross", "score": "0", "status": "graded", "comment": "  +cmd|' /C calc'!A0"},
    )
    # answers[2]: hold with tentative score & @ formula hold reason
    _put_json(
        client,
        headers,
        f"/api/projects/{pid}/answers/{answers[2]['id']}",
        {"score": "4", "status": "hold", "comment": "-1+1", "hold_reason": "@SUM(1,2)"},
    )
    # answers[3..5]: remain ungraded with blank score

    summary = client.get(f"/api/projects/{pid}/export/summary").get_json()["summary"]
    assert summary["total_answers"] == 6
    assert summary["graded"] == 2
    assert summary["hold"] == 1
    assert summary["ungraded"] == 3
    assert summary["unassigned_images"] == 3  # duplicate + unassigned + nested_inner.zip/inside_nested.png

    # Export CSV twice to verify no silent overwrite
    e1 = _post_json(client, headers, f"/api/projects/{pid}/export", {"format": "csv"}).get_json()["export"]
    e2 = _post_json(client, headers, f"/api/projects/{pid}/export", {"format": "csv"}).get_json()["export"]
    assert e1["filename"] != e2["filename"]
    assert Path(e1["path"]).is_file() and Path(e2["path"]).is_file()

    # Inspect CSV bytes (UTF-8 BOM)
    raw_csv = Path(e1["path"]).read_bytes()
    assert raw_csv.startswith(b"\xef\xbb\xbf")
    rows = list(csv.DictReader(io.StringIO(raw_csv.decode("utf-8-sig"))))
    assert list(rows[0].keys()) == EXPORT_COLUMNS
    assert len(rows) == 6  # Unassigned images are NOT emitted as student rows!

    assert rows[0]["grade_mark"] == "◯"
    assert rows[0]["score"] == "7.5"
    assert rows[0]["status"] == "採点済み"
    assert rows[0]["student_number"] == "000101"
    assert rows[0]["comment"].startswith("'=SUM(A1:A2)")
    assert "\n改行テスト" in rows[0]["comment"]

    assert rows[1]["grade_mark"] == "×"
    assert rows[1]["score"] == "0"
    assert rows[1]["comment"].startswith("'  +cmd")

    assert rows[2]["score"] == "4"
    assert rows[2]["status"] == "保留"
    assert rows[2]["comment"].startswith("'-1+1")
    assert rows[2]["hold_reason"].startswith("'@SUM")

    # Unentered score stays blank, never 0
    assert rows[3]["score"] == ""
    assert rows[3]["status"] == "未採点"

    # Export XLSX and verify types, leading zeros, non-formula cells, blank vs 0
    ex = _post_json(client, headers, f"/api/projects/{pid}/export", {"format": "xlsx"}).get_json()["export"]
    wb = load_workbook(ex["path"], data_only=False)
    ws = wb.active
    header_vals = [ws.cell(1, c).value for c in range(1, len(EXPORT_COLUMNS) + 1)]
    assert header_vals == EXPORT_COLUMNS
    assert ws.max_row == 7  # 1 header + 6 answer rows

    col = {name: idx + 1 for idx, name in enumerate(EXPORT_COLUMNS)}
    # Leading zero preserved as string
    c_snum = ws.cell(2, col["student_number"])
    assert c_snum.data_type == "s"
    assert c_snum.value == "000101"

    # Grade mark exported as string symbol (◯ / × / '')
    assert ws.cell(2, col["grade_mark"]).data_type == "s"
    assert ws.cell(2, col["grade_mark"]).value == "◯"
    assert ws.cell(3, col["grade_mark"]).value == "×"

    # Numeric scores remain numeric (not string-escaped)
    assert ws.cell(2, col["score"]).value == 7.5
    assert ws.cell(3, col["score"]).value == 0
    assert ws.cell(5, col["score"]).value is None  # Blank stays blank!

    # Formula-like user strings MUST NOT be formula cells ('f')
    c_comment0 = ws.cell(2, col["comment"])
    assert c_comment0.data_type == "s"
    assert c_comment0.quotePrefix is True
    assert c_comment0.value == "=SUM(A1:A2), 日本語\n改行テスト"

    c_hold2 = ws.cell(4, col["hold_reason"])
    assert c_hold2.data_type == "s"
    assert c_hold2.quotePrefix is True


def test_a10_combined_multi_project_xlsx_and_csv_export(app_ctx):
    """Combine multiple session projects into 2-sheet XLSX (各回合計 + 設問別内訳) and horizontal CSV."""
    _, client, headers, _ = app_ctx

    # Create 2 session projects intentionally out of order ("第10回" before "第2回") to verify natural sort
    p10 = _post_json(client, headers, "/api/projects", {"name": "第10回課題"}).get_json()["project"]["id"]
    p2 = _post_json(client, headers, "/api/projects", {"name": "第2回課題"}).get_json()["project"]["id"]

    png_bytes = make_dummy_png_bytes("Ans", ["Sample"], width=160, height=120)

    def setup_session(pid: str, stu_specs: list[tuple[str, str, str]], q_specs: list[tuple[str, str]]):
        s_map = {}
        for lbl, num, name in stu_specs:
            s_map[num] = _post_json(
                client, headers, f"/api/projects/{pid}/students", {"label": lbl, "student_number": num, "full_name": name}
            ).get_json()["student"]["id"]
        q_map = {}
        for qname, qmax in q_specs:
            q_map[qname] = _post_json(
                client, headers, f"/api/projects/{pid}/questions", {"name": qname, "max_score": qmax}
            ).get_json()["question"]["id"]
        return s_map, q_map

    def assign_and_grade(pid: str, sid: str, qid: str, score: str, status: str, comment: str = "", mark: str = ""):
        iid = client.post(
            f"/api/projects/{pid}/import",
            data={"files": (io.BytesIO(png_bytes), "a.png")},
            headers=headers,
            content_type="multipart/form-data",
        ).get_json()["report"]["imported"][0]["id"]
        aid = _post_json(
            client, headers, f"/api/projects/{pid}/assignments", {"student_id": sid, "question_id": qid, "image_ids": [iid]}
        ).get_json()["answer"]["id"]
        _put_json(
            client,
            headers,
            f"/api/projects/{pid}/answers/{aid}",
            {"grade_mark": mark, "score": score, "status": status, "comment": comment},
        )

    # 第2回課題: 2 questions (10 + 10 = 20 pts); 000101 has ONLY student_number (no name yet!)
    s2, q2 = setup_session(
        p2,
        [("000101", "000101", ""), ("000102_佐藤花子", "000102", "佐藤花子")],
        [("問1", "10"), ("問2", "10")],
    )
    assign_and_grade(p2, s2["000101"], q2["問1"], "7.5", "graded", "=SUM(A1)", "triangle")
    assign_and_grade(p2, s2["000101"], q2["問2"], "10", "graded", "満点", "circle")
    # 000102 has one graded and one hold -> session total must stay blank with note!
    assign_and_grade(p2, s2["000102"], q2["問1"], "8", "graded", "", "circle")
    assign_and_grade(p2, s2["000102"], q2["問2"], "5", "hold", "要確認", "")

    # 第10回課題: 1 question (20 pts), 000101 added name later (and full-width ID test!), 000102 unsubmitted
    s10, q10 = setup_session(
        p10,
        [("０００１０１_山田太郎", "０００１０１", "山田太郎")],
        [("問1", "20")],
    )
    assign_and_grade(p10, s10["０００１０１"], q10["問1"], "0", "graded", "0点確認", "cross")

    # 1. Combined XLSX (2 sheets: 各回合計 + 設問別内訳)
    r_xlsx = _post_json(
        client,
        headers,
        "/api/projects/combined-export",
        {"project_ids": [p10, p2], "format": "xlsx"},
    )
    assert r_xlsx.status_code == 201
    exp_x = r_xlsx.get_json()["export"]
    # Natural sort puts 第2回課題 BEFORE 第10回課題!
    assert exp_x["project_names"] == ["第2回課題", "第10回課題"]
    assert exp_x["student_count"] == 2

    # Verify download endpoint works
    assert client.get(exp_x["download_url"]).status_code == 200

    wb = load_workbook(exp_x["path"], data_only=False)
    assert wb.sheetnames == ["各回合計", "設問別内訳"]

    ws_sum = wb["各回合計"]
    assert [ws_sum.cell(1, c).value for c in range(1, 6)] == ["学籍番号", "氏名", "第2回課題", "第10回課題", "未確定メモ"]
    # Row 2: 000101 山田太郎 -> 第2回 17.5, 第10回 0 (numeric!)
    assert ws_sum.cell(2, 1).data_type == "s" and ws_sum.cell(2, 1).value == "000101"
    assert ws_sum.cell(2, 2).value == "山田太郎"
    assert ws_sum.cell(2, 3).value == 17.5
    assert ws_sum.cell(2, 4).value == 0
    assert not ws_sum.cell(2, 5).value
    # Row 3: 000102 佐藤花子 -> 第2回 blank (hold present!), 第10回 0 (unsubmitted -> filled with 0!)
    assert ws_sum.cell(3, 1).value == "000102"
    assert ws_sum.cell(3, 3).value is None
    assert ws_sum.cell(3, 4).value == 0
    assert "第2回課題:保留あり" in ws_sum.cell(3, 5).value

    ws_det = wb["設問別内訳"]
    # Row 1 group headers, Row 2 subheaders: 問1, 問2, 合計, コメント | 問1, 合計, コメント
    assert ws_det.cell(1, 3).value == "第2回課題"
    assert [ws_det.cell(2, c).value for c in range(3, 7)] == ["問1", "問2", "合計", "コメント"]
    assert ws_det.cell(1, 7).value == "第10回課題"
    assert [ws_det.cell(2, c).value for c in range(7, 10)] == ["問1", "合計", "コメント"]
    # Row 3: 000101 -> 7.5, 10, 17.5, comment (safe non-formula string, no ◯/△/× mark!)
    assert ws_det.cell(3, 3).value == 7.5
    assert ws_det.cell(3, 4).value == 10
    assert ws_det.cell(3, 5).value == 17.5
    assert ws_det.cell(3, 6).data_type == "s"
    assert "[問1] =SUM(A1)" in ws_det.cell(3, 6).value
    assert "◯" not in ws_det.cell(3, 6).value and "△" not in ws_det.cell(3, 6).value

    # 2. Combined CSV (summary & detail)
    r_csv = _post_json(
        client,
        headers,
        "/api/projects/combined-export",
        {"project_ids": [p10, p2], "format": "csv", "mode": "detail"},
    )
    assert r_csv.status_code == 201
    raw_csv = Path(r_csv.get_json()["export"]["path"]).read_bytes()
    assert raw_csv.startswith(b"\xef\xbb\xbf")
    csv_rows = list(csv.DictReader(io.StringIO(raw_csv.decode("utf-8-sig"))))
    assert len(csv_rows) == 2
    assert csv_rows[0]["学籍番号"] == "000101"
    assert csv_rows[0]["第2回課題_問1"] == "7.5"
    assert csv_rows[0]["第2回課題_合計"] == "17.5"
    assert csv_rows[0]["第10回課題_合計"] == "0"
    assert csv_rows[1]["第2回課題_合計"] == ""
    assert csv_rows[1]["第10回課題_合計"] == "0"


def test_equal_20_point_auto_distribution_and_rounding(app_ctx):
    """Verify 20 / N equal point calculation, add/delete recalculation, and exact 20 total on 3x◯."""
    _, client, headers, _ = app_ctx

    # Default new project has total_max_score=20, auto_equal_points=True
    p_res = _post_json(client, headers, "/api/projects", {"name": "第3回課題"}).get_json()["project"]
    pid = p_res["id"]
    assert p_res["total_max_score"] == "20"
    assert p_res["auto_equal_points"] is True

    # Bulk create 4 questions -> 20 / 4 = 5 pts each
    qs4 = _post_json(client, headers, f"/api/projects/{pid}/questions/bulk", {"count": 4}).get_json()["questions"]
    assert len(qs4) == 4
    assert [q["max_score"] for q in qs4] == ["5", "5", "5", "5"]

    # Delete 1 question -> remaining 3 questions auto-recalculate to 20 / 3 = 6.67 pts each
    qs3 = client.delete(f"/api/projects/{pid}/questions/{qs4[3]['id']}", headers=headers).get_json()["questions"]
    assert len(qs3) == 3
    assert [q["max_score"] for q in qs3] == ["6.67", "6.67", "6.67"]

    # Add 1 student and grade all 3 questions with ◯ (auto full marks = 6.67 each)
    sid = _post_json(
        client, headers, f"/api/projects/{pid}/students", {"label": "24FI099_テスト", "student_number": "24FI099", "full_name": "テスト"}
    ).get_json()["student"]["id"]
    png = make_dummy_png_bytes("Q", ["ok"], width=120, height=90)
    for q in qs3:
        iid = client.post(
            f"/api/projects/{pid}/import",
            data={"files": (io.BytesIO(png), "a.png")},
            headers=headers,
            content_type="multipart/form-data",
        ).get_json()["report"]["imported"][0]["id"]
        aid = _post_json(
            client, headers, f"/api/projects/{pid}/assignments", {"student_id": sid, "question_id": q["id"], "image_ids": [iid]}
        ).get_json()["answer"]["id"]
        r = _put_json(
            client, headers, f"/api/projects/{pid}/answers/{aid}", {"grade_mark": "circle", "score": "", "status": "graded"}
        )
        assert r.status_code == 200
        assert r.get_json()["answer"]["score"] == "6.67"

    # Combined XLSX summary should show exact 20 (NOT 20.01!) for 3/3 full marks
    exp = _post_json(
        client, headers, "/api/projects/combined-export", {"project_ids": [pid], "format": "xlsx"}
    ).get_json()["export"]
    wb = load_workbook(exp["path"], data_only=False)
    ws_sum = wb["各回合計"]
    assert ws_sum.cell(2, 3).value == 20


def test_shared_image_across_multiple_questions_and_migration(app_ctx, tmp_path: Path):
    """1 image containing answers for multiple questions can be shared across Q1..Q4 of the same student."""
    _, client, headers, data_dir = app_ctx
    pid = _post_json(client, headers, "/api/projects", {"name": "複数問1画像テスト"}).get_json()["project"]["id"]

    qs = _post_json(client, headers, f"/api/projects/{pid}/questions/bulk", {"count": 4}).get_json()["questions"]
    q1, q2 = qs[0]["id"], qs[1]["id"]
    s1 = _post_json(
        client, headers, f"/api/projects/{pid}/students", {"label": "24FI070_山田太郎", "student_number": "24FI070"}
    ).get_json()["student"]["id"]

    png = make_dummy_png_bytes("Sheet", ["Q1..Q4 on 1 sheet"], width=200, height=150)
    iid = client.post(
        f"/api/projects/{pid}/import",
        data={"files": (io.BytesIO(png), "sheet.png")},
        headers=headers,
        content_type="multipart/form-data",
    ).get_json()["report"]["imported"][0]["id"]

    # Assign to Q1, then assign the SAME image to Q2 -> Q1 MUST still keep the image!
    assert _post_json(
        client, headers, f"/api/projects/{pid}/assignments", {"student_id": s1, "question_id": q1, "image_ids": [iid]}
    ).status_code == 200
    assert _post_json(
        client, headers, f"/api/projects/{pid}/assignments", {"student_id": s1, "question_id": q2, "image_ids": [iid]}
    ).status_code == 200

    # Assign to __ALL__ -> all 4 questions have the image, stats count distinct images accurately
    res_all = _post_json(
        client, headers, f"/api/projects/{pid}/assignments", {"student_id": s1, "question_id": "__ALL__", "image_ids": [iid]}
    )
    assert res_all.status_code == 200
    stats = res_all.get_json()["stats"]
    assert stats["images"] == 1
    assert stats["assigned_images"] == 1
    assert stats["unassigned_images"] == 0

    answers = client.get(f"/api/projects/{pid}/answers").get_json()["answers"]
    assert len(answers) == 4
    assert all(len(a["images"]) == 1 and a["images"][0]["id"] == iid for a in answers)

    # GET /images returns the single image ONCE with all 4 questions listed
    imgs = client.get(f"/api/projects/{pid}/images?filter=all").get_json()["images"]
    assert len(imgs) == 1
    assert len(imgs[0]["assignments"]) == 4
    assert imgs[0]["question_name"] == "問1・問2・問3・問4"

    # Auto-assign with all_questions=True shares a new student's image across all 4 questions at once
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w") as zf:
        zf.writestr("01/24FI071_佐藤花子/all_in_one.png", png)
    outer.seek(0)
    client.post(
        f"/api/projects/{pid}/import",
        data={"files": (outer, "01.zip")},
        headers=headers,
        content_type="multipart/form-data",
    )
    res_auto = _post_json(
        client, headers, f"/api/projects/{pid}/assignments/auto-apply", {"all_questions": True}
    )
    assert res_auto.status_code == 200
    assert res_auto.get_json()["result"]["updated_answers"] == 4
    s2_answers = [
        a for a in client.get(f"/api/projects/{pid}/answers").get_json()["answers"] if a["student_number"] == "24FI071"
    ]
    assert len(s2_answers) == 4
    assert all(a["page_count"] == 1 for a in s2_answers)

    # Verify legacy DB with UNIQUE(image_id) migrates seamlessly on open
    legacy_db = data_dir / "projects" / pid / "project.sqlite"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute("PRAGMA foreign_keys = OFF;")
    conn.execute("DROP TABLE answer_images;")
    conn.execute(
        """
        CREATE TABLE answer_images (
            answer_id TEXT NOT NULL REFERENCES answers(id) ON DELETE CASCADE,
            image_id TEXT NOT NULL UNIQUE REFERENCES images(id) ON DELETE CASCADE,
            page_order INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (answer_id, image_id)
        );
        """
    )
    conn.commit()
    conn.close()

    # Re-assigning iid to __ALL__ via API triggers auto-migration and succeeds for all 4 questions!
    r_mig = _post_json(
        client, headers, f"/api/projects/{pid}/assignments", {"student_id": s1, "question_id": "__ALL__", "image_ids": [iid]}
    )
    assert r_mig.status_code == 200
    assert r_mig.get_json()["updated_answer_count"] == 4

    # Reordering pages on Q1 also syncs the fixed page order to Q2..Q4 of the same student
    png2 = make_dummy_png_bytes("Sheet2", ["Page 2"], width=200, height=150)
    iid2 = client.post(
        f"/api/projects/{pid}/import",
        data={"files": (io.BytesIO(png2), "sheet2.png")},
        headers=headers,
        content_type="multipart/form-data",
    ).get_json()["report"]["imported"][0]["id"]
    _post_json(
        client, headers, f"/api/projects/{pid}/assignments", {"student_id": s1, "question_id": "__ALL__", "image_ids": [iid, iid2]}
    )
    s1_ans = [a for a in client.get(f"/api/projects/{pid}/answers").get_json()["answers"] if a["student_id"] == s1]
    assert _put_json(
        client, headers, f"/api/projects/{pid}/answers/{s1_ans[0]['id']}/pages", {"image_ids": [iid2, iid]}
    ).status_code == 200
    s1_ans_after = [a for a in client.get(f"/api/projects/{pid}/answers").get_json()["answers"] if a["student_id"] == s1]
    assert all([img["id"] for img in a["images"]] == [iid2, iid] for a in s1_ans_after)

    # Deleting an image linked to a graded answer requires confirm=True; once confirmed, removes DB row + managed files
    _put_json(
        client, headers, f"/api/projects/{pid}/answers/{s1_ans_after[0]['id']}", {"grade_mark": "circle", "score": "", "status": "graded"}
    )
    r_del_guard = _post_json(client, headers, f"/api/projects/{pid}/images/delete", {"image_ids": [iid2]})
    assert r_del_guard.status_code == 409
    assert r_del_guard.get_json()["requires_confirmation"] is True

    r_del_ok = _post_json(
        client, headers, f"/api/projects/{pid}/images/delete", {"image_ids": [iid2], "confirm": True}
    )
    assert r_del_ok.status_code == 200
    assert r_del_ok.get_json()["deleted_count"] == 1
    assert client.get(f"/api/projects/{pid}/images/{iid2}/file").status_code == 404
    assert not (data_dir / "projects" / pid / "assets" / f"{iid2}.png").exists()


# ---------------------------------------------------------------------------
# A11: Online SQLite Backup & Validated Non-Destructive Restore
# ---------------------------------------------------------------------------
def test_a11_backup_and_non_destructive_restore(tmp_path: Path):
    data_dir = tmp_path / "data_bkp"
    dummy_dir = tmp_path / "dummy_src"
    cfg = AppConfig.from_env({"data_dir": data_dir})
    files = generate_dummy_input_files(dummy_dir)
    pid = seed_demo_project(cfg, files)["project"]["id"]

    app = create_app({"data_dir": data_dir, "testing": True})
    client = app.test_client()
    headers = {"X-CSRF-Token": app.config["CSRF_TOKEN"]}

    answers = client.get(f"/api/projects/{pid}/answers").get_json()["answers"]
    _put_json(
        client,
        headers,
        f"/api/projects/{pid}/answers/{answers[0]['id']}",
        {"score": "9.5", "status": "graded", "comment": "バックアップ確認用"},
    )

    # Create first backup, then second backup (verify first backup is NOT nested inside second!)
    b1 = _post_json(client, headers, f"/api/projects/{pid}/backup", {}).get_json()["backup"]
    b2 = _post_json(client, headers, f"/api/projects/{pid}/backup", {}).get_json()["backup"]
    with zipfile.ZipFile(b2["path"], "r") as zf:
        names = zf.namelist()
        assert "manifest.json" in names
        assert "project.sqlite" in names
        assert not any(n.startswith("backups/") or n.startswith("exports/") for n in names)

    # Remove original dummy inputs, then restore backup into a new project
    shutil.rmtree(dummy_dir)
    bkp_bytes = Path(b2["path"]).read_bytes()
    r_restore = client.post(
        "/api/projects/restore",
        data={"file": (io.BytesIO(bkp_bytes), b2["filename"]), "name": "復元先プロジェクト"},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert r_restore.status_code == 201
    new_proj = r_restore.get_json()["project"]
    assert new_proj["id"] != pid
    assert new_proj["name"] == "復元先プロジェクト"
    assert new_proj["restored_from_project_id"] == pid

    # Delete original project folder completely, verify restored project still serves DB + images + ref images!
    shutil.rmtree(data_dir / "projects" / pid)
    r_detail = client.get(f"/api/projects/{new_proj['id']}").get_json()
    q1_ref_id = r_detail["questions"][0]["ref_images"][0]["id"]
    assert client.get(f"/api/projects/{new_proj['id']}/ref-images/{q1_ref_id}").status_code == 200

    restored_answers = client.get(f"/api/projects/{new_proj['id']}/answers").get_json()["answers"]
    graded = [a for a in restored_answers if a["status"] == "graded"]
    assert len(graded) == 1
    assert graded[0]["score"] == "9.5"
    assert graded[0]["comment"] == "バックアップ確認用"
    first_img_id = graded[0]["images"][0]["id"]
    assert client.get(f"/api/projects/{new_proj['id']}/images/{first_img_id}/file").status_code == 200

    # Invalid backups (bad version, missing asset, corrupt zip) must be rejected without touching existing projects
    bad_ver_buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(bkp_bytes), "r") as src, zipfile.ZipFile(bad_ver_buf, "w") as dst:
        for item in src.infolist():
            content = src.read(item.filename)
            if item.filename == "manifest.json":
                m = json.loads(content.decode("utf-8"))
                m["backup_format_version"] = 999
                content = json.dumps(m).encode("utf-8")
            dst.writestr(item, content)
    bad_ver_buf.seek(0)
    assert (
        client.post(
            "/api/projects/restore",
            data={"file": (bad_ver_buf, "bad_ver.zip")},
            headers=headers,
            content_type="multipart/form-data",
        ).status_code
        == 400
    )

    # Missing asset inside backup
    missing_asset_buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(bkp_bytes), "r") as src, zipfile.ZipFile(missing_asset_buf, "w") as dst:
        skipped_one = False
        for item in src.infolist():
            if item.filename.startswith("assets/") and not skipped_one:
                skipped_one = True
                continue
            dst.writestr(item, src.read(item.filename))
    missing_asset_buf.seek(0)
    assert (
        client.post(
            "/api/projects/restore",
            data={"file": (missing_asset_buf, "missing_asset.zip")},
            headers=headers,
            content_type="multipart/form-data",
        ).status_code
        == 400
    )

    # Ensure only the valid restored project remains
    projects = client.get("/api/projects").get_json()["projects"]
    assert len(projects) == 1
    assert projects[0]["id"] == new_proj["id"]


# ---------------------------------------------------------------------------
# A12: Local Security (Host, Origin, CSRF, CSP, No External CDN, Path Traversal)
# ---------------------------------------------------------------------------
def test_a12_local_security_and_no_external_assets(app_ctx):
    _, client, headers, _ = app_ctx

    # Index HTML has strict CSP, no wildcard CORS, no external http/https URLs
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "Access-Control-Allow-Origin" not in r_home.headers
    assert "default-src 'self'" in r_home.headers.get("Content-Security-Policy", "")
    html_text = r_home.data.decode("utf-8")
    assert "http://" not in html_text
    assert "https://" not in html_text

    # Static JS/CSS must have executable MIME types even on Windows with nosniff
    r_js = client.get("/static/app.js")
    assert r_js.status_code == 200
    assert "javascript" in r_js.mimetype
    r_css = client.get("/static/styles.css")
    assert r_css.status_code == 200
    assert r_css.mimetype == "text/css"

    # Non-loopback Host header rejected
    r_bad_host = client.get("/api/projects", headers={"Host": "evil.example.com"})
    assert r_bad_host.status_code == 403

    # Missing CSRF token rejected on POST
    r_no_csrf = client.post("/api/projects", json={"name": "無許可"})
    assert r_no_csrf.status_code == 403

    # Foreign Origin rejected even with valid CSRF token
    r_bad_origin = client.post(
        "/api/projects",
        json={"name": "外部Origin"},
        headers={**headers, "Origin": "http://evil.example.com"},
    )
    assert r_bad_origin.status_code == 403

    # Arbitrary path attempt on image endpoint rejected
    pid = _post_json(client, headers, "/api/projects", {"name": "パス検証"}).get_json()["project"]["id"]
    assert client.get(f"/api/projects/{pid}/images/..%2F..%2Fetc%2Fpasswd/file").status_code in (400, 404)


# ---------------------------------------------------------------------------
# Subject Grouping, Update/Delete, Filename Auto-Mapping & PDF Page Limit Override
# ---------------------------------------------------------------------------
def test_subject_grouping_update_delete_and_migration(app_ctx):
    """Assignments support subject_name grouping, custom total_max_score, PATCH, DELETE, and legacy migration."""
    _, client, headers, data_dir = app_ctx

    p1 = _post_json(
        client,
        headers,
        "/api/projects",
        {
            "subject_name": "線形代数",
            "name": "第1回課題",
            "total_max_score": "100",
            "auto_equal_points": False,
        },
    )
    assert p1.status_code == 201
    proj1 = p1.get_json()["project"]
    assert proj1["subject_name"] == "線形代数"
    assert proj1["total_max_score"] == "100"
    assert proj1["auto_equal_points"] is False

    p2 = _post_json(
        client,
        headers,
        "/api/projects",
        {"name": "未分類課題"},
    ).get_json()["project"]
    assert p2["subject_name"] == ""

    # Rename & assign subject via PATCH
    r_upd = _patch_json(
        client,
        headers,
        f"/api/projects/{p2['id']}",
        {"subject_name": "情報基礎", "name": "期末レポート"},
    )
    assert r_upd.status_code == 200
    assert r_upd.get_json()["project"]["subject_name"] == "情報基礎"
    assert r_upd.get_json()["project"]["name"] == "期末レポート"

    # Simulate legacy DB lacking subject_name column -> auto-migrates cleanly on GET
    legacy_db = data_dir / "projects" / proj1["id"] / "project.sqlite"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        """
        CREATE TABLE project_meta_old (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            is_demo INTEGER NOT NULL DEFAULT 0,
            schema_version INTEGER NOT NULL,
            restored_from_project_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            total_max_score_x100 INTEGER NOT NULL DEFAULT 2000,
            auto_equal_points INTEGER NOT NULL DEFAULT 1
        );
        """
    )
    conn.execute(
        "INSERT INTO project_meta_old SELECT id, name, is_demo, schema_version, restored_from_project_id, created_at, updated_at, total_max_score_x100, auto_equal_points FROM project_meta;"
    )
    conn.execute("DROP TABLE project_meta;")
    conn.execute("ALTER TABLE project_meta_old RENAME TO project_meta;")
    conn.commit()
    conn.close()

    r_get = client.get(f"/api/projects/{proj1['id']}")
    assert r_get.status_code == 200
    assert r_get.get_json()["project"]["subject_name"] == ""

    # DELETE assignment removes directory on disk cleanly
    proj_dir = data_dir / "projects" / proj1["id"]
    assert proj_dir.is_dir()
    r_del = client.delete(f"/api/projects/{proj1['id']}", headers=headers)
    assert r_del.status_code == 200
    assert not proj_dir.exists()
    assert client.get(f"/api/projects/{proj1['id']}").status_code == 404


def test_filename_auto_student_mapping_and_pdf_limit_override(app_ctx):
    """Filename-based student detection (Moodle/Classroom) and configurable max_pdf_pages override."""
    from PIL import Image

    _, client, headers, _ = app_ctx
    pid = _post_json(
        client, headers, "/api/projects", {"subject_name": "プログラミング演習", "name": "レポート1"}
    ).get_json()["project"]["id"]

    # 1-page PDF named with student ID + name
    pdf1_buf = io.BytesIO()
    Image.new("RGB", (300, 220), (255, 250, 240)).save(pdf1_buf, format="PDF")
    pdf1_bytes = pdf1_buf.getvalue()

    # 15-page PDF (rejected by default 14-page cap, accepted when max_pdf_pages=0)
    pages15 = [Image.new("RGB", (200, 150), (240, 245, 255)) for _ in range(15)]
    pdf15_buf = io.BytesIO()
    pages15[0].save(pdf15_buf, format="PDF", save_all=True, append_images=pages15[1:])
    pdf15_bytes = pdf15_buf.getvalue()

    # Flat ZIP with Moodle/Classroom-style filenames including page suffix (_1, _2)
    jpg_buf = io.BytesIO()
    Image.new("RGB", (200, 140), (240, 255, 245)).save(jpg_buf, format="JPEG")
    flat_zip = io.BytesIO()
    with zipfile.ZipFile(flat_zip, "w") as zf:
        zf.writestr("submissions/24FI071_佐藤花子_1.jpg", jpg_buf.getvalue())
        zf.writestr("submissions/24FI071_佐藤花子_2.jpg", jpg_buf.getvalue())
    flat_zip.seek(0)

    # Default import: 15-page PDF rejected, standalone PDF + 2 flat-ZIP JPGs succeed
    r1 = client.post(
        f"/api/projects/{pid}/import",
        data={
            "files": [
                (io.BytesIO(pdf1_bytes), "24FI070_山田太郎.pdf"),
                (flat_zip, "moodle_download.zip"),
                (io.BytesIO(pdf15_bytes), "24FI072_鈴木一郎.pdf"),
            ]
        },
        headers=headers,
        content_type="multipart/form-data",
    )
    assert r1.status_code == 200
    rep1 = r1.get_json()["report"]
    assert rep1["imported_count"] == 3
    assert rep1["error_count"] == 1
    assert "15ページ" in rep1["errors"][0]["reason"]

    pv1 = client.get(f"/api/projects/{pid}/assignments/auto-preview").get_json()["preview"]
    assert pv1["group_count"] == 2
    assert [(g["student_number"], g["full_name"], g["image_count"]) for g in pv1["groups"]] == [
        ("24FI070", "山田太郎", 1),
        ("24FI071", "佐藤花子", 2),
    ]

    # Re-import 15-page PDF with max_pdf_pages=0 (no exclusion limit) -> all 15 pages imported & detected!
    r2 = client.post(
        f"/api/projects/{pid}/import",
        data={
            "files": [(io.BytesIO(pdf15_bytes), "24FI072_鈴木一郎.pdf")],
            "max_pdf_pages": "0",
        },
        headers=headers,
        content_type="multipart/form-data",
    )
    assert r2.status_code == 200
    rep2 = r2.get_json()["report"]
    assert rep2["imported_count"] == 15
    assert rep2["error_count"] == 0

    pv2 = client.get(f"/api/projects/{pid}/assignments/auto-preview").get_json()["preview"]
    assert pv2["group_count"] == 3
    assert [(g["student_number"], g["full_name"], g["image_count"]) for g in pv2["groups"]] == [
        ("24FI070", "山田太郎", 1),
        ("24FI071", "佐藤花子", 2),
        ("24FI072", "鈴木一郎", 15),
    ]


def test_subject_roster_paste_xlsx_submission_status_and_combined_export(app_ctx):
    """Subject roster (Excel paste + XLSX upload), missing-submission tracking, ID-only auto-map, and 0-filled export."""
    from openpyxl import Workbook
    from PIL import Image

    _, client, headers, _ = app_ctx

    # 1. Register subject roster via Excel TSV copy-paste (with header, full-width ID, duplicate)
    tsv_text = "学籍番号\t氏名\n２４ＦＩ０７１\t佐藤花子\n24FI070\t山田太郎\n24FI070\t山田太郎\n"
    r_put = _put_json(
        client, headers, "/api/rosters", {"subject_name": "線形代数", "text": tsv_text}
    )
    assert r_put.status_code == 200
    assert r_put.get_json()["roster"]["count"] == 2
    assert r_put.get_json()["rosters"]["線形代数"] == 2

    # 2. Overwrite roster via real XLSX upload (custom order: 24FI072, 24FI070, 24FI071; numeric ID test)
    wb_in = Workbook()
    ws_in = wb_in.active
    ws_in.append(["No", "学籍番号", "氏名", "備考"])
    ws_in.append([1, "24FI072", "鈴木一郎", ""])
    ws_in.append([2, "24FI070", "山田太郎", ""])
    ws_in.append([3, 2400103.0, "高橋健太", ""])
    xlsx_buf = io.BytesIO()
    wb_in.save(xlsx_buf)
    xlsx_buf.seek(0)

    r_up = client.post(
        "/api/rosters/upload",
        data={"subject_name": "線形代数", "file": (xlsx_buf, "roster.xlsx")},
        headers=headers,
        content_type="multipart/form-data",
    )
    assert r_up.status_code == 200
    roster_students = r_up.get_json()["roster"]["students"]
    assert [(s["student_number"], s["full_name"]) for s in roster_students] == [
        ("24FI072", "鈴木一郎"),
        ("24FI070", "山田太郎"),
        ("2400103", "高橋健太"),
    ]

    # 3. Create 2 sessions under "線形代数"
    p1 = _post_json(
        client, headers, "/api/projects", {"subject_name": "線形代数", "name": "第1回課題"}
    ).get_json()["project"]["id"]
    p2 = _post_json(
        client, headers, "/api/projects", {"subject_name": "線形代数", "name": "第2回課題"}
    ).get_json()["project"]["id"]

    # Session 1: upload ID-only filename "24FI070.pdf" (no name!) + non-roster student "99XX999_聴講生.png"
    pdf_buf = io.BytesIO()
    Image.new("RGB", (240, 180), (255, 250, 240)).save(pdf_buf, format="PDF")
    png_bytes = make_dummy_png_bytes("Extra", ["Auditor"], width=160, height=120)

    client.post(
        f"/api/projects/{p1}/import",
        data={
            "files": [
                (io.BytesIO(pdf_buf.getvalue()), "24FI070.pdf"),
                (io.BytesIO(png_bytes), "99XX999_聴講生.png"),
            ]
        },
        headers=headers,
        content_type="multipart/form-data",
    )

    # Auto-preview uses the subject roster to match "24FI070.pdf" AND fill in full_name "山田太郎"!
    pv = client.get(f"/api/projects/{p1}/assignments/auto-preview").get_json()["preview"]
    assert pv["group_count"] == 2
    by_num = {g["student_number"]: g for g in pv["groups"]}
    assert by_num["24FI070"]["full_name"] == "山田太郎"
    assert by_num["99XX999"]["full_name"] == "聴講生"

    _post_json(
        client, headers, f"/api/projects/{p1}/assignments/auto-apply", {"create_default_question": True}
    )

    # Submission status on session 1: 1 roster submitted, 2 missing (24FI072, 2400103), 1 extra (99XX999)
    st = client.get(f"/api/projects/{p1}/submission-status").get_json()["submission_status"]
    assert st["has_roster"] is True
    assert st["roster_count"] == 3
    assert st["submitted_roster_count"] == 1
    assert st["missing_count"] == 2
    assert [m["student_number"] for m in st["missing"]] == ["24FI072", "2400103"]
    assert st["extra_count"] == 1
    assert st["extra"][0]["student_number"] == "99XX999"

    # Grade both answers in session 1 (24FI070 -> 20 pts, 99XX999 -> 15 pts); session 2 has 0 submissions
    for ans in client.get(f"/api/projects/{p1}/answers").get_json()["answers"]:
        score = "20" if ans["student_number"] == "24FI070" else "15"
        mark = "circle" if score == "20" else "triangle"
        _put_json(
            client,
            headers,
            f"/api/projects/{p1}/answers/{ans['id']}",
            {"grade_mark": mark, "score": score, "status": "graded"},
        )

    # Combined XLSX always sorts students strictly by student_number ascending (with 名簿外 at bottom), fills unsubmitted with 0
    exp = _post_json(
        client, headers, "/api/projects/combined-export", {"project_ids": [p1, p2], "format": "xlsx"}
    ).get_json()["export"]
    wb_out = load_workbook(exp["path"], data_only=False)
    ws_sum = wb_out["各回合計"]
    rows_out = [
        [ws_sum.cell(r, c).value for c in range(1, 6)]
        for r in range(2, ws_sum.max_row + 1)
    ]
    assert rows_out == [
        ["24FI070", "山田太郎", 20, 0, None],
        ["24FI072", "鈴木一郎", 0, 0, None],
        ["2400103", "高橋健太", 0, 0, None],
        ["99XX999", "聴講生", 15, 0, "名簿外"],
    ]

    # Delete roster cleanly
    r_del = client.delete("/api/rosters?subject_name=線形代数", headers=headers)
    assert r_del.status_code == 200
    assert r_del.get_json()["deleted"] is True
    assert "線形代数" not in r_del.get_json()["rosters"]


def test_manual_assign_to_unregistered_roster_student(app_ctx):
    """Manual assignment directly accepts a missing roster student and auto-creates them in the assignment."""
    _, client, headers, _ = app_ctx

    _put_json(
        client,
        headers,
        "/api/rosters",
        {"subject_name": "微分積分", "text": "24FI080\t田中花子\n24FI081\t高橋太郎\n"},
    )
    pid = _post_json(
        client, headers, "/api/projects", {"subject_name": "微分積分", "name": "第1回"}
    ).get_json()["project"]["id"]
    _post_json(client, headers, f"/api/projects/{pid}/questions/bulk", {"count": 2})

    # Upload an image with a generic filename that cannot be auto-mapped
    png = make_dummy_png_bytes("Manual", ["Unmatched photo"], width=160, height=120)
    iid = client.post(
        f"/api/projects/{pid}/import",
        data={"files": (io.BytesIO(png), "IMG_9999.png")},
        headers=headers,
        content_type="multipart/form-data",
    ).get_json()["report"]["imported"][0]["id"]

    # Before assignment: both roster students are missing, project has 0 students
    st_before = client.get(f"/api/projects/{pid}/submission-status").get_json()["submission_status"]
    assert st_before["missing_count"] == 2

    # Assign directly using roster_student payload (without pre-creating student manually)
    r_asgn = _post_json(
        client,
        headers,
        f"/api/projects/{pid}/assignments",
        {
            "roster_student": {"student_number": "24FI080", "full_name": "田中花子"},
            "question_id": "__ALL__",
            "image_ids": [iid],
        },
    )
    assert r_asgn.status_code == 200
    body = r_asgn.get_json()
    assert body["updated_answer_count"] == 2
    assert len(body["students"]) == 1
    assert body["students"][0]["student_number"] == "24FI080"
    assert body["students"][0]["full_name"] == "田中花子"

    # After assignment: only 24FI081 remains missing!
    st_after = client.get(f"/api/projects/{pid}/submission-status").get_json()["submission_status"]
    assert st_after["submitted_roster_count"] == 1
    assert st_after["missing_count"] == 1
    assert [m["student_number"] for m in st_after["missing"]] == ["24FI081"]


def test_student_id_folder_with_both_loose_jpegs_and_redundant_zip(app_ctx):
    """Student folder '24FI070' containing loose JPEGs + non-ID '回答.zip' with same JPEGs maps cleanly to 24FI070 without duplicates."""
    from PIL import Image

    _, client, headers, _ = app_ctx
    _put_json(
        client, headers, "/api/rosters", {"subject_name": "線形代数", "text": "24FI070\t山田太郎\n"}
    )
    pid = _post_json(
        client, headers, "/api/projects", {"subject_name": "線形代数", "name": "第2回"}
    ).get_json()["project"]["id"]

    j1 = io.BytesIO()
    Image.new("RGB", (200, 140), (255, 240, 240)).save(j1, format="JPEG")
    j2 = io.BytesIO()
    Image.new("RGB", (200, 140), (240, 240, 255)).save(j2, format="JPEG")
    b1, b2 = j1.getvalue(), j2.getvalue()

    inner_zip = io.BytesIO()
    with zipfile.ZipFile(inner_zip, "w") as zf:
        zf.writestr("page1.jpeg", b1)
        zf.writestr("page2.jpeg", b2)

    outer_zip = io.BytesIO()
    with zipfile.ZipFile(outer_zip, "w") as zf:
        zf.writestr("24FI070/page1.jpeg", b1)
        zf.writestr("24FI070/page2.jpeg", b2)
        zf.writestr("24FI070/提出まとめ.zip", inner_zip.getvalue())
    outer_zip.seek(0)

    client.post(
        f"/api/projects/{pid}/import",
        data={"files": (outer_zip, "submissions.zip")},
        headers=headers,
        content_type="multipart/form-data",
    )

    pv = client.get(f"/api/projects/{pid}/assignments/auto-preview").get_json()["preview"]
    assert pv["group_count"] == 1
    assert pv["groups"][0]["student_number"] == "24FI070"
    assert pv["groups"][0]["full_name"] == "山田太郎"
    assert pv["groups"][0]["image_count"] == 2
    assert pv["skipped_zip_duplicates"] == 2
    assert pv["unmatched_count"] == 0


def test_smart_student_insert_order_and_roster_name_enrichment(app_ctx):
    """Late-added students slot into student_number order if ungraded, append at bottom if grading started, and enrich names from roster."""
    _, client, headers, _ = app_ctx
    pid = _post_json(
        client, headers, "/api/projects", {"subject_name": "確率統計", "name": "第1回"}
    ).get_json()["project"]["id"]
    _post_json(client, headers, f"/api/projects/{pid}/questions/bulk", {"count": 1})

    png = make_dummy_png_bytes("Ans", ["Sample"], width=160, height=120)

    def upload_one(fname: str) -> str:
        return client.post(
            f"/api/projects/{pid}/import",
            data={"files": (io.BytesIO(png), fname)},
            headers=headers,
            content_type="multipart/form-data",
        ).get_json()["report"]["imported"][0]["id"]

    # Create 24FI001 and 24FI010 (ID-only, before roster exists!)
    s1 = _post_json(
        client, headers, f"/api/projects/{pid}/students", {"label": "24FI001", "student_number": "24FI001"}
    ).get_json()["student"]["id"]
    s10 = _post_json(
        client, headers, f"/api/projects/{pid}/students", {"label": "24FI010", "student_number": "24FI010"}
    ).get_json()["student"]["id"]
    _post_json(client, headers, f"/api/projects/{pid}/assignments", {"student_id": s1, "question_id": "__ALL__", "image_ids": [upload_one("a.png")]})
    _post_json(client, headers, f"/api/projects/{pid}/assignments", {"student_id": s10, "question_id": "__ALL__", "image_ids": [upload_one("b.png")]})

    # Register roster AFTER students were created -> existing ID-only students automatically gain full_name & upgraded label!
    _put_json(
        client,
        headers,
        "/api/rosters",
        {
            "subject_name": "確率統計",
            "text": "24FI001\t相沢一郎\n24FI003\t伊藤三郎\n24FI005\t上田五郎\n24FI010\t遠藤十郎\n",
        },
    )
    proj_after_roster = client.get(f"/api/projects/{pid}").get_json()
    assert [(s["student_number"], s["full_name"], s["label"]) for s in proj_after_roster["students"]] == [
        ("24FI001", "相沢一郎", "24FI001_相沢一郎"),
        ("24FI010", "遠藤十郎", "24FI010_遠藤十郎"),
    ]

    # Before ANY answer is graded: manually assign 24FI005 -> slots between 24FI001 and 24FI010!
    r_mid = _post_json(
        client,
        headers,
        f"/api/projects/{pid}/assignments",
        {
            "roster_student": {"student_number": "24FI005", "full_name": "上田五郎"},
            "question_id": "__ALL__",
            "image_ids": [upload_one("c.png")],
        },
    )
    assert r_mid.status_code == 200
    assert [s["student_number"] for s in r_mid.get_json()["students"]] == ["24FI001", "24FI005", "24FI010"]

    # Grade one answer (24FI001) -> now grading has started!
    ans_list = client.get(f"/api/projects/{pid}/answers").get_json()["answers"]
    _put_json(
        client,
        headers,
        f"/api/projects/{pid}/answers/{ans_list[0]['id']}",
        {"grade_mark": "circle", "score": "", "status": "graded"},
    )

    # Now manually assign 24FI003 AFTER grading started -> appends at the bottom so grader finds it immediately!
    r_late = _post_json(
        client,
        headers,
        f"/api/projects/{pid}/assignments",
        {
            "roster_student": {"student_number": "24FI003", "full_name": "伊藤三郎"},
            "question_id": "__ALL__",
            "image_ids": [upload_one("d.png")],
        },
    )
    assert r_late.status_code == 200
    assert [s["student_number"] for s in r_late.get_json()["students"]] == [
        "24FI001",
        "24FI005",
        "24FI010",
        "24FI003",
    ]

    # Even though 24FI003 is at the bottom in the grading list, BOTH single-project CSV and combined XLSX sort strictly by student_number!
    ex_single = _post_json(client, headers, f"/api/projects/{pid}/export", {"format": "csv"}).get_json()["export"]
    single_rows = list(csv.DictReader(io.StringIO(Path(ex_single["path"]).read_text(encoding="utf-8-sig"))))
    assert [r["student_number"] for r in single_rows] == ["24FI001", "24FI003", "24FI005", "24FI010"]

    ex_comb = _post_json(client, headers, "/api/projects/combined-export", {"project_ids": [pid], "format": "xlsx"}).get_json()["export"]
    wb_c = load_workbook(ex_comb["path"], data_only=False)
    ws_c = wb_c["各回合計"]
    assert [ws_c.cell(r, 1).value for r in range(2, ws_c.max_row + 1)] == ["24FI001", "24FI003", "24FI005", "24FI010"]


def test_macos_nfd_filenames_and_os_metadata_skipping(app_ctx):
    """macOS Finder ZIPs with NFD Japanese names, __MACOSX, ._ resource forks, and .DS_Store import & match NFC rosters cleanly."""
    import unicodedata

    _, client, headers, _ = app_ctx
    # Register NFC roster ("すがわら")
    _put_json(
        client,
        headers,
        "/api/rosters",
        {"subject_name": "情報処理", "text": "24FI090\tすがわら太郎\n"},
    )
    pid = _post_json(
        client, headers, "/api/projects", {"subject_name": "情報処理", "name": "Mac提出テスト"}
    ).get_json()["project"]["id"]

    png = make_dummy_png_bytes("Mac", ["NFD filename test"], width=160, height=120)
    # Create macOS NFD decomposed path: "すがわら" -> "すか\u3099わら"
    nfd_folder = unicodedata.normalize("NFD", "24FI090_すがわら太郎")
    assert nfd_folder != "24FI090_すがわら太郎"

    mac_zip = io.BytesIO()
    with zipfile.ZipFile(mac_zip, "w") as zf:
        zf.writestr(".DS_Store", b"\x00\x00\x00\x01Bud1")
        zf.writestr(f"__MACOSX/{nfd_folder}/._ans.png", b"\x00\x05\x16\x07appledouble")
        zf.writestr(f"{nfd_folder}/.DS_Store", b"\x00\x00\x00\x01Bud1")
        zf.writestr(f"{nfd_folder}/._ans.png", b"\x00\x05\x16\x07appledouble")
        zf.writestr(f"{nfd_folder}/ans.png", png)
    mac_zip.seek(0)

    r_imp = client.post(
        f"/api/projects/{pid}/import",
        data={
            "files": [
                (mac_zip, "mac_submissions.zip"),
                (io.BytesIO(b"\x00\x05\x16\x07"), "._standalone.png"),
            ]
        },
        headers=headers,
        content_type="multipart/form-data",
    )
    assert r_imp.status_code == 200
    rep = r_imp.get_json()["report"]
    # Zero false errors from ._*.png or .DS_Store! Only the 1 real PNG is imported, 5 OS metadata entries cleanly skipped
    assert rep["imported_count"] == 1
    assert rep["error_count"] == 0
    assert rep["skipped_count"] == 5

    # Normalized to NFC -> matches NFC roster cleanly with 0 missing & 0 extra!
    _post_json(
        client, headers, f"/api/projects/{pid}/assignments/auto-apply", {"create_default_question": True}
    )
    st = client.get(f"/api/projects/{pid}/submission-status").get_json()["submission_status"]
    assert st["submitted_roster_count"] == 1
    assert st["missing_count"] == 0
    assert st["extra_count"] == 0


def test_roster_webclass_and_reversed_column_auto_detection(app_ctx):
    """WebClass header (username/user_id/course_perm) and headerless Name-first paste auto-detect columns cleanly."""
    _, client, headers, _ = app_ctx

    # 1. WebClass TSV with header: col0=username, col1=user_id, col2=course_perm (author=teacher/TA auto-skipped, user=student kept!)
    webclass_tsv = (
        "username\tuser_id\tcourse_perm\n"
        "担当教授\tprof001\tauthor\n"
        "TA太郎\tta0001\tauthor\n"
        "山田太郎\t24FI070\tuser\n"
        "佐藤花子\t24FI071\tuser\n"
    )
    r_wc = _put_json(
        client, headers, "/api/rosters", {"subject_name": "情報基礎", "text": webclass_tsv}
    )
    assert r_wc.status_code == 200
    assert [(s["student_number"], s["full_name"]) for s in r_wc.get_json()["roster"]["students"]] == [
        ("24FI070", "山田太郎"),
        ("24FI071", "佐藤花子"),
    ]

    # 2. Headerless reversed paste (Name in col 0, Student ID in col 1, role in col 2)
    reversed_no_header = (
        "山田太郎\t24FI070\t学生\n"
        "佐藤花子\t24FI071\t学生\n"
        "担当先生\tprof001\t教員\n"
    )
    r_rev = _put_json(
        client, headers, "/api/rosters", {"subject_name": "情報基礎", "text": reversed_no_header}
    )
    assert r_rev.status_code == 200
    assert [(s["student_number"], s["full_name"]) for s in r_rev.get_json()["roster"]["students"]] == [
        ("24FI070", "山田太郎"),
        ("24FI071", "佐藤花子"),
    ]

    # 3. Headerless space-separated with Name (including space) first, ID last
    space_reversed = "山田 太郎 24FI070\n佐藤 花子 24FI071\n"
    r_sp = _put_json(
        client, headers, "/api/rosters", {"subject_name": "情報基礎", "text": space_reversed}
    )
    assert r_sp.status_code == 200
    assert [(s["student_number"], s["full_name"]) for s in r_sp.get_json()["roster"]["students"]] == [
        ("24FI070", "山田 太郎"),
        ("24FI071", "佐藤 花子"),
    ]

    # 4. Manual add & remove via structured students array
    r_man = _put_json(
        client,
        headers,
        "/api/rosters",
        {
            "subject_name": "情報基礎",
            "students": [
                {"student_number": "24FI070", "full_name": "山田 太郎"},
                {"student_number": "24FI099", "full_name": "追加学生"},
            ],
        },
    )
    assert r_man.status_code == 200
    assert [(s["student_number"], s["full_name"]) for s in r_man.get_json()["roster"]["students"]] == [
        ("24FI070", "山田 太郎"),
        ("24FI099", "追加学生"),
    ]


def test_timestamp_and_camera_filenames_rejected_from_auto_mapping(app_ctx):
    """Camera/timestamp filenames like 20261004_224059.jpg must stay unmatched while real student files still match."""
    from PIL import Image

    _, client, headers, _ = app_ctx
    _put_json(
        client,
        headers,
        "/api/rosters",
        {"subject_name": "線形代数", "text": "24FI070\t山田太郎\n20240105\t田中花子\n"},
    )
    pid = _post_json(
        client, headers, "/api/projects", {"subject_name": "線形代数", "name": "日時誤検出対策"}
    ).get_json()["project"]["id"]

    def _jpg(color: tuple[int, int, int]) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (160, 120), color).save(buf, format="JPEG")
        return buf.getvalue()

    flat_zip = io.BytesIO()
    with zipfile.ZipFile(flat_zip, "w") as zf:
        # Legitimate student files (including 8-digit numeric student ID + name, and ID_1 roster file)
        zf.writestr("submissions/20240105_田中花子.jpg", _jpg((250, 240, 240)))
        zf.writestr("submissions/24FI070_1.jpg", _jpg((240, 250, 240)))
        # Camera/timestamp files directly under container folder -> must NOT create fake students!
        zf.writestr("submissions/20261004_224059.jpg", _jpg((240, 240, 250)))
        zf.writestr("submissions/20261004_224059_HDR.jpg", _jpg((245, 245, 230)))
        zf.writestr("submissions/2026-10-04_22-40-59.jpg", _jpg((230, 245, 245)))
        zf.writestr("submissions/Screenshot_20261004_224059.jpg", _jpg((245, 230, 245)))
        zf.writestr("submissions/DSCN0001_01.jpg", _jpg((235, 235, 235)))
    flat_zip.seek(0)

    box_zip = io.BytesIO()
    with zipfile.ZipFile(box_zip, "w") as zf:
        # Timestamp photo INSIDE a valid student folder must STILL map to that student!
        zf.writestr("01/24FI070_山田太郎/20261004_224059.jpg", _jpg((220, 235, 250)))
        # Stray timestamp photo inside root folder "01/" -> unmatched
        zf.writestr("01/20261004_224059.jpg", _jpg((250, 220, 220)))
    box_zip.seek(0)

    r_imp = client.post(
        f"/api/projects/{pid}/import",
        data={
            "files": [
                (io.BytesIO(_jpg((210, 220, 230))), "20261004_224059.jpg"),
                (flat_zip, "flat.zip"),
                (box_zip, "box.zip"),
            ]
        },
        headers=headers,
        content_type="multipart/form-data",
    )
    assert r_imp.status_code == 200
    assert r_imp.get_json()["report"]["imported_count"] == 10

    pv = client.get(f"/api/projects/{pid}/assignments/auto-preview").get_json()["preview"]
    assert pv["group_count"] == 2
    assert [(g["student_number"], g["full_name"], g["image_count"]) for g in pv["groups"]] == [
        ("24FI070", "山田太郎", 2),   # 24FI070_1.jpg (roster) + 01/24FI070_山田太郎/20261004_224059.jpg
        ("20240105", "田中花子", 1),  # numeric 8-digit student ID + real name still works!
    ]
    assert pv["unmatched_count"] == 7
    unmatched_names = sorted(u["original_filename"] for u in pv["unmatched"])
    assert unmatched_names == [
        "2026-10-04_22-40-59.jpg",
        "20261004_224059.jpg",
        "20261004_224059.jpg",
        "20261004_224059.jpg",
        "20261004_224059_HDR.jpg",
        "DSCN0001_01.jpg",
        "Screenshot_20261004_224059.jpg",
    ]
