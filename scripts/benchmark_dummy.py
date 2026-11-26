"""Measure realistic dummy import, image retrieval, and grading save timings (Section 12)."""

from __future__ import annotations

import io
from pathlib import Path
import platform
import statistics
import sys
import tempfile
import time
import zipfile

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app import create_app
from scripts.generate_dummy_data import make_dummy_png_bytes


def run_benchmark(num_students: int = 20, num_questions: int = 2, width: int = 1600, height: int = 1200) -> dict:
    total_images = num_students * num_questions
    with tempfile.TemporaryDirectory(prefix="lg_bench_") as tmp:
        tmp_path = Path(tmp)
        app = create_app({"data_dir": tmp_path / "data", "testing": True})
        client = app.test_client()
        headers = {"X-CSRF-Token": app.config["CSRF_TOKEN"]}

        pid = client.post("/api/projects", json={"name": "Bench"}, headers=headers).get_json()["project"]["id"]

        # Prepare ZIP with realistic PNGs
        zbuf = io.BytesIO()
        png_sizes = []
        with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for s in range(num_students):
                for q in range(num_questions):
                    raw = make_dummy_png_bytes(
                        f"Bench S{s+1:02d} Q{q+1}",
                        [f"Student {s+1}", f"Question {q+1}", "Benchmark sample line"],
                        width=width,
                        height=height,
                    )
                    png_sizes.append(len(raw))
                    zf.writestr(f"s{s+1:02d}/q{q+1}.png", raw)
        zip_bytes = zbuf.getvalue()

        # 1. Measure ZIP import (including PNG validation + SHA-256 + thumbnail generation + SQLite insert)
        t0 = time.perf_counter()
        imp_res = client.post(
            f"/api/projects/{pid}/import",
            data={"files": (io.BytesIO(zip_bytes), "bench_40.zip")},
            headers=headers,
            content_type="multipart/form-data",
        )
        t_import_ms = (time.perf_counter() - t0) * 1000.0
        assert imp_res.status_code == 200
        imported = imp_res.get_json()["report"]["imported"]
        assert len(imported) == total_images

        # Create students & questions & assign
        q_ids = [
            client.post(
                f"/api/projects/{pid}/questions",
                json={"name": f"問{i+1}", "max_score": "10"},
                headers=headers,
            ).get_json()["question"]["id"]
            for i in range(num_questions)
        ]
        s_ids = [
            client.post(
                f"/api/projects/{pid}/students",
                json={"label": f"S{i+1:02d}"},
                headers=headers,
            ).get_json()["student"]["id"]
            for i in range(num_students)
        ]

        answer_ids = []
        idx = 0
        for s_id in s_ids:
            for q_id in q_ids:
                ans = client.post(
                    f"/api/projects/{pid}/assignments",
                    json={"student_id": s_id, "question_id": q_id, "image_ids": [imported[idx]["id"]]},
                    headers=headers,
                ).get_json()["answer"]
                answer_ids.append((ans["id"], imported[idx]["id"]))
                idx += 1

        # 2. Measure image fetch latency (simulating switching answers)
        img_times = []
        for _, img_id in answer_ids:
            ts = time.perf_counter()
            r = client.get(f"/api/projects/{pid}/images/{img_id}/file")
            assert r.status_code == 200
            _ = len(r.data)
            img_times.append((time.perf_counter() - ts) * 1000.0)

        # 3. Measure grading save latency (SQLite transaction commit)
        save_times = []
        for i, (aid, _) in enumerate(answer_ids):
            ts = time.perf_counter()
            r = client.put(
                f"/api/projects/{pid}/answers/{aid}",
                json={"score": str((i % 10) + 0.5), "status": "graded", "comment": "ベンチマーク確認"},
                headers=headers,
            )
            assert r.status_code == 200
            save_times.append((time.perf_counter() - ts) * 1000.0)

        return {
            "python": platform.python_version(),
            "os": f"{platform.system()} {platform.release()}",
            "image_count": total_images,
            "resolution": f"{width}x{height}",
            "avg_png_kb": round(statistics.mean(png_sizes) / 1024.0, 1),
            "zip_kb": round(len(zip_bytes) / 1024.0, 1),
            "import_total_ms": round(t_import_ms, 1),
            "import_per_img_ms": round(t_import_ms / total_images, 1),
            "image_fetch_median_ms": round(statistics.median(img_times), 2),
            "image_fetch_p95_ms": round(sorted(img_times)[int(len(img_times) * 0.95) - 1], 2),
            "save_median_ms": round(statistics.median(save_times), 2),
            "save_p95_ms": round(sorted(save_times)[int(len(save_times) * 0.95) - 1], 2),
        }


if __name__ == "__main__":
    res = run_benchmark()
    for k, v in res.items():
        print(f"{k}: {v}")
