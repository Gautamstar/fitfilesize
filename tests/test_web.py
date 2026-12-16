import io
import json
import os
import shutil
import time
from pathlib import Path

import fakeredis
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from rq import Queue

from fitpdf.gs import gs_available
from fitpdf.web import app as web_app
from fitpdf.web import store
from fitpdf.web.app import create_app, sweep_expired
from fitpdf.web.config import Settings
from fitpdf.web.jobs import run_compress

requires_gs = pytest.mark.skipif(not gs_available(), reason="ghostscript not installed")


@pytest.fixture()
def web(tmp_path):
    settings = Settings(
        data_dir=tmp_path / "data",
        ttl_seconds=600,
        pending_ttl_seconds=1800,
        input_grace_seconds=300,
        gs_timeout=120,
    )
    r = fakeredis.FakeRedis()
    q = Queue(settings.queue_name, connection=r, is_async=False)
    app = create_app(settings=settings, redis_conn=r, queue=q, background_sweep=False)
    with TestClient(app) as client:
        yield client, r, settings


def _upload(client, pdf_path, name="test.pdf"):
    with open(pdf_path, "rb") as f:
        return client.post(
            "/api/upload", files={"file": (name, f.read(), "application/pdf")}
        )


def test_upload_returns_job(web, image_pdf):
    client, _, _ = web
    res = _upload(client, image_pdf)
    assert res.status_code == 200
    body = res.json()
    assert body["pages"] == 3
    assert body["size_bytes"] == image_pdf.stat().st_size
    assert body["expires_in"] == 1800
    assert body["job_id"]


def test_upload_rejects_non_pdf(web, tmp_path):
    client, _, settings = web
    junk = tmp_path / "junk.pdf"
    junk.write_bytes(b"this is not a pdf at all" * 100)
    res = _upload(client, junk)
    assert res.status_code == 422
    # nothing left on disk
    assert not any(settings.data_dir.iterdir())


def test_upload_rejects_oversize(tmp_path, image_pdf):
    settings = Settings(data_dir=tmp_path / "data", max_upload_bytes=1024)
    r = fakeredis.FakeRedis()
    q = Queue(settings.queue_name, connection=r, is_async=False)
    app = create_app(settings=settings, redis_conn=r, queue=q, background_sweep=False)
    with TestClient(app) as client:
        res = _upload(client, image_pdf)
    assert res.status_code == 413
    assert not any(settings.data_dir.iterdir())


def test_job_state_and_404(web, image_pdf):
    client, _, _ = web
    job_id = _upload(client, image_pdf).json()["job_id"]
    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == "uploaded"
    assert 0 < state["expires_in"] <= 1800
    assert client.get("/api/jobs/nope").status_code == 404


@requires_gs
def test_analyze_returns_floor(web, image_pdf):
    client, _, _ = web
    job_id = _upload(client, image_pdf).json()["job_id"]
    res = client.post(f"/api/jobs/{job_id}/analyze")
    assert res.status_code == 200
    body = res.json()
    assert 0 < body["floor_estimate"] < body["original_bytes"]


@requires_gs
def test_compress_hits_target_and_downloads(web, image_pdf):
    client, r, _ = web
    job_id = _upload(client, image_pdf).json()["job_id"]
    target = int(image_pdf.stat().st_size * 0.5)

    res = client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target})
    assert res.status_code == 202

    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == "done"
    assert state["hit_target"] is True
    assert state["final_bytes"] <= target

    events = store.get_events(r, job_id)
    stages = [e["stage"] for e in events]
    assert stages[0] == "start"
    assert stages[-1] == "done"
    assert "rung_start" in stages

    dl = client.get(f"/api/jobs/{job_id}/download")
    assert dl.status_code == 200
    assert dl.headers["content-type"] == "application/pdf"
    assert len(dl.content) == state["final_bytes"]
    assert "test.fit.pdf" in dl.headers["content-disposition"]


@requires_gs
def test_compress_impossible_target_reports_floor(web, image_pdf):
    client, _, _ = web
    job_id = _upload(client, image_pdf).json()["job_id"]
    client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": 2000})
    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == "done"
    assert state["hit_target"] is False
    assert state["method"] == "floor"
    assert state["final_bytes"] > 2000


@requires_gs
def test_sse_replays_events_to_done(web, image_pdf):
    client, _, _ = web
    job_id = _upload(client, image_pdf).json()["job_id"]
    target = int(image_pdf.stat().st_size * 0.5)
    client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target})

    with client.stream("GET", f"/api/jobs/{job_id}/events") as res:
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("text/event-stream")
        data_events = []
        saw_state = False
        for line in res.iter_lines():
            if line.startswith("event: state"):
                saw_state = True
            if line.startswith("data: "):
                payload = json.loads(line[len("data: "):])
                if "stage" in payload:
                    data_events.append(payload)
        assert saw_state
        assert data_events[-1]["stage"] == "done"


def test_upload_image_reports_dimensions(web, photo_jpg):
    client, _, _ = web
    body = _upload(client, photo_jpg, name="photo.jpg").json()
    assert body["kind"] == "image"
    assert (body["width"], body["height"]) == (3000, 2000)
    assert body["pages"] == 1


def test_upload_rejects_unsupported_type(web, tmp_path):
    client, _, settings = web
    doc = tmp_path / "notes.docx"
    doc.write_bytes(b"PK\x03\x04 not really a docx")
    assert _upload(client, doc, name="notes.docx").status_code == 415
    assert not any(settings.data_dir.iterdir())


def test_image_round_trip_downloads_jpeg(web, photo_jpg):
    """Images need no Ghostscript, so this runs everywhere the suite does."""
    client, _, _ = web
    job_id = _upload(client, photo_jpg, name="photo.jpg").json()["job_id"]

    floor = client.post(f"/api/jobs/{job_id}/analyze").json()["floor_estimate"]
    assert 0 < floor < photo_jpg.stat().st_size

    target = int(photo_jpg.stat().st_size * 0.25)
    assert client.post(
        f"/api/jobs/{job_id}/compress", json={"target_bytes": target}
    ).status_code == 202

    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == "done"
    assert state["kind"] == "image"
    assert state["hit_target"] is True
    assert state["final_bytes"] <= target

    dl = client.get(f"/api/jobs/{job_id}/download")
    assert dl.status_code == 200
    assert dl.headers["content-type"] == "image/jpeg"
    assert "photo.fit.jpg" in dl.headers["content-disposition"]


def test_a_preview_fetch_is_not_counted_as_a_download(web, photo_jpg):
    """The result page shows the image with ?preview=1; only Download counts."""
    client, r, _ = web
    job_id = _upload(client, photo_jpg, name="photo.jpg").json()["job_id"]
    target = int(photo_jpg.stat().st_size * 0.25)
    client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target})

    shown = client.get(f"/api/jobs/{job_id}/download?preview=1")
    assert shown.status_code == 200
    assert shown.headers["content-type"] == "image/jpeg"
    assert not r.hexists(store.job_key(job_id), "downloaded")

    assert client.get(f"/api/jobs/{job_id}/download").status_code == 200
    assert r.hexists(store.job_key(job_id), "downloaded")


def test_keep_format_returns_a_png_at_an_exact_size(web, transparent_png):
    """The Discord emoji page asks to keep the format; the API default stays JPEG."""
    client, _, _ = web
    for keep, mime in ((True, "image/png"), (False, "image/jpeg")):
        job_id = _upload(client, transparent_png, name="logo.png").json()["job_id"]
        body = {"target_bytes": 256_000, "width": 128, "height": 128, "keep_format": keep}
        assert client.post(f"/api/jobs/{job_id}/compress", json=body).status_code == 202
        assert client.get(f"/api/jobs/{job_id}/download").headers["content-type"] == mime


def test_png_upload_downloads_as_jpeg_when_the_caller_allows_it(web, photo_png):
    """A PNG that can only fit as a JPEG, and the download name has to follow."""
    client, _, _ = web
    job_id = _upload(client, photo_png, name="photo.png").json()["job_id"]
    client.post(f"/api/jobs/{job_id}/analyze")
    client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": 40_000, "allow_jpeg": True})

    dl = client.get(f"/api/jobs/{job_id}/download")
    assert dl.status_code == 200
    assert dl.headers["content-type"] == "image/jpeg"
    assert "photo.fit.jpg" in dl.headers["content-disposition"]


def test_a_png_stays_a_png_unless_the_caller_allows_jpeg(web, photo_png):
    # By default the run stops on the smallest PNG and says a JPEG could go
    # smaller. Allowed on a second run, the same upload fits as a JPEG.
    client, _, _ = web
    job_id = _upload(client, photo_png, name="photo.png").json()["job_id"]
    client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": 40_000})
    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["needs_jpeg"] is True and state["hit_target"] is False
    assert client.get(f"/api/jobs/{job_id}/download").headers["content-type"] == "image/png"

    client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": 40_000, "allow_jpeg": True})
    state = client.get(f"/api/jobs/{job_id}").json()
    assert "needs_jpeg" not in state and state["hit_target"] is True
    assert client.get(f"/api/jobs/{job_id}/download").headers["content-type"] == "image/jpeg"


@pytest.mark.parametrize(
    ("fmt", "ext", "mime"),
    [("WEBP", "webp", "image/webp"), ("TIFF", "tif", "image/tiff"), ("BMP", "bmp", "image/bmp")],
)
def test_a_webp_tiff_or_bmp_downloads_as_itself(web, photo_jpg, tmp_path, fmt, ext, mime):
    client, _, _ = web
    src = tmp_path / f"scan.{ext}"
    Image.open(photo_jpg).save(src, fmt)
    job_id = _upload(client, src, name=f"scan.{ext}").json()["job_id"]
    client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": src.stat().st_size // 4})
    assert client.get(f"/api/jobs/{job_id}").json()["hit_target"] is True
    dl = client.get(f"/api/jobs/{job_id}/download")
    assert dl.headers["content-type"] == mime
    assert f"scan.fit.{ext}" in dl.headers["content-disposition"]


def test_an_iphone_heic_uploads_and_downloads_as_a_jpeg(web, iphone_heic):
    client, _, _ = web
    res = _upload(client, iphone_heic, name="IMG_0001.HEIC")
    assert res.status_code == 200 and res.json()["kind"] == "image"
    job_id = res.json()["job_id"]
    client.post(f"/api/jobs/{job_id}/analyze")
    client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": 200_000})
    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["hit_target"] is True
    assert any(w == "converted from HEIC to JPEG" for w in state["warnings"])
    dl = client.get(f"/api/jobs/{job_id}/download")
    assert dl.headers["content-type"] == "image/jpeg"
    assert "IMG_0001.fit.jpg" in dl.headers["content-disposition"]


def test_a_graphic_png_comes_back_as_a_png(web, photo_jpg, tmp_path):
    client, _, _ = web
    png = tmp_path / "sheet.png"
    Image.open(photo_jpg).save(png, "PNG")
    job_id = _upload(client, png, name="sheet.png").json()["job_id"]
    client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": png.stat().st_size // 2, "allow_jpeg": False})
    assert client.get(f"/api/jobs/{job_id}").json()["hit_target"] is True
    dl = client.get(f"/api/jobs/{job_id}/download")
    assert dl.headers["content-type"] == "image/png"
    assert "sheet.fit.png" in dl.headers["content-disposition"]


def test_compress_missing_job_404(web):
    client, _, _ = web
    res = client.post("/api/jobs/nope/compress", json={"target_bytes": 1000})
    assert res.status_code == 404


def test_download_before_compress_404(web, image_pdf):
    client, _, _ = web
    job_id = _upload(client, image_pdf).json()["job_id"]
    assert client.get(f"/api/jobs/{job_id}/download").status_code == 404


def test_delete_removes_everything(web, image_pdf):
    client, r, settings = web
    job_id = _upload(client, image_pdf).json()["job_id"]
    res = client.delete(f"/api/jobs/{job_id}")
    assert res.status_code == 200
    assert client.get(f"/api/jobs/{job_id}").status_code == 404
    assert not (settings.data_dir / job_id).exists()
    assert store.get_job(r, job_id) is None


def test_sweeper_holds_unfinished_job_until_pending_ttl(web, image_pdf):
    client, r, settings = web
    job_id = _upload(client, image_pdf).json()["job_id"]
    job_path = settings.data_dir / job_id
    assert job_path.exists()

    # fresh upload survives a sweep
    assert sweep_expired(settings.data_dir, settings, r) == 0
    assert job_path.exists()

    # an unfinished job is still held well past the (short) completion TTL,
    # because a long compression can legitimately still be running
    store.update_job(r, job_id, created_at=int(time.time()) - settings.ttl_seconds - 60)
    assert sweep_expired(settings.data_dir, settings, r) == 0
    assert job_path.exists()

    # only the pending ceiling removes it
    store.update_job(r, job_id, created_at=int(time.time()) - settings.pending_ttl_seconds - 60)
    assert sweep_expired(settings.data_dir, settings, r) == 1
    assert not job_path.exists()
    assert store.get_job(r, job_id) is None


def test_sweeper_measures_finished_jobs_from_completion(web, image_pdf):
    client, r, settings = web
    job_id = _upload(client, image_pdf).json()["job_id"]
    job_path = settings.data_dir / job_id

    # A slow job: uploaded long ago, finished just now. The download window
    # starts at completion, so it must survive.
    store.update_job(r, job_id, created_at=int(time.time()) - settings.pending_ttl_seconds - 60)
    store.mark_completed(r, job_id, settings.ttl_seconds)
    assert sweep_expired(settings.data_dir, settings, r) == 0
    assert job_path.exists()

    # and it goes once the completion window elapses
    store.update_job(r, job_id, completed_at=int(time.time()) - settings.ttl_seconds - 60)
    assert sweep_expired(settings.data_dir, settings, r) == 1
    assert not job_path.exists()
    assert store.get_job(r, job_id) is None


def test_sweeper_deletes_input_before_output(web, image_pdf):
    client, r, settings = web
    job_id = _upload(client, image_pdf).json()["job_id"]
    job_path = settings.data_dir / job_id
    (job_path / "output.pdf").write_bytes(b"%PDF-1.4 pretend output")

    store.mark_completed(r, job_id, settings.ttl_seconds)

    # inside the grace window both halves survive, so "try another size" works
    assert sweep_expired(settings.data_dir, settings, r) == 0
    assert (job_path / "input.pdf").exists()

    # past the grace window the original upload is unlinked, but the compressed
    # output stays downloadable for the rest of the completion TTL
    store.update_job(
        r, job_id, completed_at=int(time.time()) - settings.input_grace_seconds - 60
    )
    assert sweep_expired(settings.data_dir, settings, r) == 0
    assert not (job_path / "input.pdf").exists()
    assert (job_path / "output.pdf").exists()


def test_sweeper_removes_orphan_dirs(web, tmp_path):
    _, r, settings = web
    orphan = settings.data_dir / "deadbeef"
    orphan.mkdir(parents=True)
    (orphan / "input.pdf").write_bytes(b"%PDF-1.4 orphan")

    # no Redis record, so the filesystem clock applies
    assert sweep_expired(settings.data_dir, settings, r) == 0
    assert orphan.exists()

    old = time.time() - settings.pending_ttl_seconds - 60
    os.utime(orphan / "input.pdf", (old, old))
    assert sweep_expired(settings.data_dir, settings, r) == 1
    assert not orphan.exists()


def test_orphan_of_a_finished_run_keeps_the_deletion_promises(web):
    # Redis restarted after the run finished: the record is gone, the files are not.
    _, r, settings = web
    orphan = settings.data_dir / "cafef00d"
    orphan.mkdir(parents=True)
    (orphan / "input.jpg").write_bytes(b"original")
    (orphan / "output-1.jpg").write_bytes(b"result")

    def finished(seconds_ago):
        t = time.time() - seconds_ago
        for f in orphan.iterdir():
            os.utime(f, (t, t))

    finished(settings.input_grace_seconds - 30)
    sweep_expired(settings.data_dir, settings, r)
    assert (orphan / "input.jpg").exists()  # still inside the grace window

    finished(settings.input_grace_seconds + 30)
    assert sweep_expired(settings.data_dir, settings, r) == 0
    assert not (orphan / "input.jpg").exists()  # the original goes on time
    assert (orphan / "output-1.jpg").exists()  # the result stays downloadable

    finished(settings.ttl_seconds + 30)
    assert sweep_expired(settings.data_dir, settings, r) == 1
    assert not orphan.exists()


def test_expires_in_restarts_at_completion(web, image_pdf):
    client, r, settings = web
    job_id = _upload(client, image_pdf).json()["job_id"]

    # an old, unfinished job is near the end of its pending window
    store.update_job(r, job_id, created_at=int(time.time()) - settings.pending_ttl_seconds + 30)
    assert client.get(f"/api/jobs/{job_id}").json()["expires_in"] <= 30

    # finishing it resets the clock to the full completion TTL
    store.mark_completed(r, job_id, settings.ttl_seconds)
    expires_in = client.get(f"/api/jobs/{job_id}").json()["expires_in"]
    assert settings.ttl_seconds - 5 <= expires_in <= settings.ttl_seconds


def test_sse_pings_a_quiet_stream(tmp_path, image_pdf, monkeypatch):
    # Shrink the clock so the test runs in about a second. ttl_seconds=1 bounds
    # the stream, so it ends on its own instead of needing a disconnect.
    monkeypatch.setattr(web_app, "EVENT_POLL_INTERVAL", 0.02)
    monkeypatch.setattr(web_app, "PING_INTERVAL", 0.2)
    settings = Settings(data_dir=tmp_path / "data", ttl_seconds=1)
    r = fakeredis.FakeRedis()
    q = Queue(settings.queue_name, connection=r, is_async=False)
    app = create_app(settings=settings, redis_conn=r, queue=q, background_sweep=False)
    with TestClient(app) as client:
        # Uploaded but never compressed: no events, so the stream is idle.
        job_id = _upload(client, image_pdf).json()["job_id"]
        with client.stream("GET", f"/api/jobs/{job_id}/events") as res:
            pings = sum(1 for line in res.iter_lines() if line == ": ping")
    # About 1s of silence at a 0.2s interval: several pings, not zero.
    assert pings >= 3


def test_health(web):
    client, _, _ = web
    # No worker yet, but within the start-up grace period: still healthy.
    assert client.get("/health").json() == {"ok": True, "redis": True, "worker": False}
    # Uptime monitors probe with HEAD; a 405 would page as an outage.
    assert client.head("/health").status_code == 200


def _app_without_grace(tmp_path, r):
    settings = Settings(data_dir=tmp_path / "data")
    q = Queue(settings.queue_name, connection=r, is_async=False)
    return create_app(
        settings=settings, redis_conn=r, queue=q, background_sweep=False, worker_grace=0
    ), settings


def test_health_fails_without_a_worker_and_passes_with_one(tmp_path):
    from rq import Worker

    r = fakeredis.FakeRedis()
    app, settings = _app_without_grace(tmp_path, r)
    with TestClient(app) as client:
        res = client.get("/health")
        assert res.status_code == 503
        assert res.json() == {"ok": False, "redis": True, "worker": False}
        assert client.head("/health").status_code == 503  # what UptimeRobot sees

        Worker([Queue(settings.queue_name, connection=r)], connection=r).register_birth()
        assert client.get("/health").json() == {"ok": True, "redis": True, "worker": True}


def test_a_worker_that_outlived_its_registration_shows_up_again(tmp_path):
    from fitpdf.web.worker import FitWorker

    r = fakeredis.FakeRedis()
    app, settings = _app_without_grace(tmp_path, r)
    worker = FitWorker([Queue(settings.queue_name, connection=r)], connection=r)
    worker.register_birth()
    with TestClient(app) as client:
        assert client.get("/health").json()["worker"] is True
        r.delete(worker.key)  # frozen past its TTL: the registration expires
        assert client.get("/health").json()["worker"] is False
        worker.heartbeat()  # it wakes up
        assert client.get("/health").json() == {"ok": True, "redis": True, "worker": True}


def test_a_worker_marks_its_heartbeat_file_at_birth_and_on_each_heartbeat(tmp_path, monkeypatch):
    import os

    from fitpdf.web import worker as worker_mod

    beat = tmp_path / "heartbeat"
    monkeypatch.setattr(worker_mod, "HEARTBEAT_FILE", beat)
    r = fakeredis.FakeRedis()
    worker = worker_mod.FitWorker([Queue("fitpdf", connection=r)], connection=r)
    worker.register_birth()
    assert beat.exists()  # the liveness probe passes before the first heartbeat
    os.utime(beat, (0, 0))  # pretend it went stale
    worker.heartbeat()
    assert beat.stat().st_mtime > 0


def test_a_heartbeat_file_that_cannot_be_written_does_not_stop_the_worker(tmp_path, monkeypatch):
    from fitpdf.web import worker as worker_mod

    monkeypatch.setattr(worker_mod, "HEARTBEAT_FILE", tmp_path / "missing-dir" / "heartbeat")
    r = fakeredis.FakeRedis()
    worker = worker_mod.FitWorker([Queue("fitpdf", connection=r)], connection=r)
    worker.register_birth()
    worker.heartbeat()  # no exception


def test_health_fails_when_redis_is_away(tmp_path, monkeypatch):
    r = fakeredis.FakeRedis()
    app, _ = _app_without_grace(tmp_path, r)

    def down():
        raise ConnectionError("gone")

    monkeypatch.setattr(r, "ping", down)
    with TestClient(app) as client:
        res = client.get("/health")
    assert res.status_code == 503
    assert res.json()["redis"] is False


def test_cors_for_separate_frontend(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://fitfilesize.com, http://localhost:5173")
    settings = Settings.from_env()
    assert settings.allowed_origins == ("https://fitfilesize.com", "http://localhost:5173")

    settings = Settings(
        data_dir=tmp_path / "data", allowed_origins=("https://fitfilesize.com",)
    )
    r = fakeredis.FakeRedis()
    q = Queue(settings.queue_name, connection=r, is_async=False)
    app = create_app(settings=settings, redis_conn=r, queue=q, background_sweep=False)
    with TestClient(app) as client:
        res = client.get("/health", headers={"Origin": "https://fitfilesize.com"})
        assert res.headers["access-control-allow-origin"] == "https://fitfilesize.com"


def _limited_app(tmp_path, **overrides):
    settings = Settings(data_dir=tmp_path / "data", **overrides)
    r = fakeredis.FakeRedis()
    q = Queue(settings.queue_name, connection=r, is_async=False)
    return create_app(settings=settings, redis_conn=r, queue=q, background_sweep=False), settings


def test_upload_limit_refuses_before_storing_anything(tmp_path, photo_jpg):
    app, settings = _limited_app(tmp_path, uploads_per_hour=2)
    with TestClient(app) as client:
        ok = [_upload(client, photo_jpg, "a.jpg") for _ in range(2)]
        assert [res.status_code for res in ok] == [200, 200]
        assert ok[-1].headers["X-RateLimit-Remaining"] == "0"

        refused = _upload(client, photo_jpg, "a.jpg")
        assert refused.status_code == 429
        assert "limit of 2 files an hour" in refused.json()["detail"]
        assert int(refused.headers["Retry-After"]) > 0
        # Only the two accepted uploads made job directories.
        assert len(list(settings.data_dir.iterdir())) == 2


def test_limits_are_per_visitor(tmp_path, photo_jpg):
    app, _ = _limited_app(tmp_path, uploads_per_hour=1)
    with TestClient(app) as client:

        def upload_as(headers):
            with open(photo_jpg, "rb") as f:
                return client.post(
                    "/api/upload",
                    files={"file": ("a.jpg", f.read(), "image/jpeg")},
                    headers=headers,
                ).status_code

        assert upload_as({"CF-Connecting-IP": "203.0.113.1"}) == 200
        assert upload_as({"CF-Connecting-IP": "203.0.113.1"}) == 429
        assert upload_as({"CF-Connecting-IP": "203.0.113.2"}) == 200
        # X-Forwarded-For puts the original client first.
        assert upload_as({"X-Forwarded-For": "198.51.100.7, 10.0.0.1"}) == 200
        assert upload_as({"X-Forwarded-For": "198.51.100.7, 10.0.0.2"}) == 429
        # One IPv6 /64 is one visitor, however many addresses it rotates through.
        assert upload_as({"CF-Connecting-IP": "2001:db8:1:2::1"}) == 200
        assert upload_as({"CF-Connecting-IP": "2001:db8:1:2:ffff::9"}) == 429


def test_untrusted_headers_are_ignored(tmp_path, photo_jpg):
    # With no trusted headers every request is keyed by the socket peer, so
    # a forged header cannot buy a fresh budget.
    app, _ = _limited_app(tmp_path, uploads_per_hour=1, client_ip_headers=())
    with TestClient(app) as client:
        assert _upload(client, photo_jpg, "a.jpg").status_code == 200
        with open(photo_jpg, "rb") as f:
            res = client.post(
                "/api/upload",
                files={"file": ("a.jpg", f.read(), "image/jpeg")},
                headers={"CF-Connecting-IP": "203.0.113.99"},
            )
        assert res.status_code == 429


def test_runs_limit_covers_analyze_and_compress(tmp_path, photo_jpg):
    app, _ = _limited_app(tmp_path, runs_per_hour=2)
    with TestClient(app) as client:
        job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
        assert client.post(f"/api/jobs/{job_id}/analyze").status_code == 200
        target = int(photo_jpg.stat().st_size * 0.5)
        assert (
            client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target}).status_code
            == 202
        )
        res = client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target})
        assert res.status_code == 429
        assert "compressions an hour" in res.json()["detail"]


def test_limits_endpoint_reports_without_spending(tmp_path, photo_jpg):
    app, _ = _limited_app(tmp_path, uploads_per_hour=5)
    with TestClient(app) as client:
        assert client.get("/api/limits").json()["uploads"]["remaining"] == 5
        _upload(client, photo_jpg, "a.jpg")
        for _ in range(3):
            assert client.get("/api/limits").json()["uploads"]["remaining"] == 4


def test_limit_refusal_is_readable_cross_origin(tmp_path, photo_jpg):
    # Without CORS headers the browser hides the 429 body and the visitor sees
    # a generic network error instead of "try again in N minutes".
    app, _ = _limited_app(
        tmp_path, uploads_per_hour=1, allowed_origins=("https://fitfilesize.com",)
    )
    with TestClient(app) as client:
        origin = {"Origin": "https://fitfilesize.com"}
        with open(photo_jpg, "rb") as f:
            body = f.read()
        for expected in (200, 429):
            res = client.post(
                "/api/upload", files={"file": ("a.jpg", body, "image/jpeg")}, headers=origin
            )
            assert res.status_code == expected
            assert res.headers["access-control-allow-origin"] == "https://fitfilesize.com"


def test_zero_disables_limits(tmp_path, photo_jpg):
    app, _ = _limited_app(tmp_path, uploads_per_hour=0)
    with TestClient(app) as client:
        assert all(_upload(client, photo_jpg, "a.jpg").status_code == 200 for _ in range(3))
        assert "uploads" not in client.get("/api/limits").json()


def _simulate_restart_with_empty_disk(settings):
    """What a Render deploy does: Redis survives, the data directory does not."""
    for d in settings.data_dir.iterdir():
        web_app.remove_tree(d)


def test_restart_fails_waiting_jobs_whose_upload_vanished(web, photo_jpg):
    client, r, settings = web
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    _simulate_restart_with_empty_disk(settings)

    assert web_app.recover_interrupted(settings.data_dir, settings, r) == 1

    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == "error"
    assert state["error"] == store.RESTARTED_MESSAGE
    # The watching page is told through the same channel as any failure.
    assert store.get_events(r, job_id)[-1] == {
        "stage": "error",
        "message": store.RESTARTED_MESSAGE,
    }
    # A retry from the size picker explains itself instead of "deleted after the run".
    res = client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": 1000})
    assert res.status_code == 410
    assert res.json()["detail"] == store.RESTARTED_MESSAGE


def test_restart_fails_dead_runs_but_not_slow_ones(web, photo_jpg):
    client, r, settings = web
    dead = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    slow = _upload(client, photo_jpg, "b.jpg").json()["job_id"]
    now = int(time.time())
    quiet_too_long = now - web_app.stale_after(settings) - 5
    store.update_job(r, dead, status="compressing", progress_at=quiet_too_long)
    store.update_job(r, slow, status="compressing", progress_at=now - 30)

    assert web_app.recover_interrupted(settings.data_dir, settings, r) == 1
    assert store.get_job(r, dead)["status"] == "error"
    assert store.get_job(r, slow)["status"] == "compressing"


def test_recovery_leaves_healthy_and_finished_jobs_alone(web, photo_jpg):
    client, r, settings = web
    waiting = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    finished = _upload(client, photo_jpg, "b.jpg").json()["job_id"]
    target = int(photo_jpg.stat().st_size * 0.5)
    client.post(f"/api/jobs/{finished}/compress", json={"target_bytes": target})
    assert store.get_job(r, finished)["status"] == "done"
    # A finished job's original is deleted on schedule; that is not a restart.
    for src in (settings.data_dir / finished).glob("input.*"):
        src.unlink()

    assert web_app.recover_interrupted(settings.data_dir, settings, r) == 0
    assert store.get_job(r, waiting)["status"] == "uploaded"
    assert store.get_job(r, finished)["status"] == "done"


def test_worker_explains_a_queued_job_that_lost_its_upload(web, photo_jpg):
    # Queued before a restart, picked up after it: the job is in Redis, the
    # file is not on this server's disk.
    client, r, settings = web
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    src = next((settings.data_dir / job_id).glob("input.*"))
    src.unlink()
    store.update_job(r, job_id, run_id="run1", status="queued")
    q = Queue(settings.queue_name, connection=r, is_async=False)
    q.enqueue(
        run_compress,
        job_id,
        str(src),
        str(settings.data_dir / job_id / "output-run1"),
        1000,
        settings.ttl_seconds,
        settings.pending_ttl_seconds,
        settings.gs_timeout,
        run_id="run1",
    )
    state = store.get_job(r, job_id)
    assert state["status"] == "error"
    assert state["error"] == store.RESTARTED_MESSAGE


def test_progress_is_stamped_while_a_run_is_alive(web, photo_jpg):
    client, r, _ = web
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    target = int(photo_jpg.stat().st_size * 0.5)
    client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target})
    assert int(store.get_job(r, job_id)["progress_at"]) >= int(time.time()) - 60


def test_sweep_survives_a_directory_vanishing_mid_pass(web, monkeypatch):
    # A Delete now (or a second sweep) can remove a directory between the
    # listing and the stat. The rest of the pass must still run.
    _, r, settings = web
    old = time.time() - settings.pending_ttl_seconds - 60
    first, second = settings.data_dir / "aaaa", settings.data_dir / "bbbb"
    for d in (first, second):
        d.mkdir(parents=True)
        (d / "input.pdf").write_bytes(b"%PDF")
        os.utime(d / "input.pdf", (old, old))
        os.utime(d, (old, old))

    real = web_app._oldest_mtime

    def vanishing(d):
        if d.name == "aaaa":
            web_app.remove_tree(d)  # gone before we get to look
        return real(d)

    monkeypatch.setattr(web_app, "_oldest_mtime", vanishing)
    assert web_app.sweep_expired(settings.data_dir, settings, r) == 1
    assert not second.exists()


def test_rerun_clears_a_previous_failure(web, photo_jpg):
    client, r, settings = web
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    store.fail_job(r, job_id, "earlier failure", settings.ttl_seconds, settings.pending_ttl_seconds)

    target = int(photo_jpg.stat().st_size * 0.5)
    assert client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target}).status_code == 202
    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == "done"
    assert "error" not in state


def _fit(client, path, target, name="a.jpg", headers=None):
    with open(path, "rb") as f:
        return client.post(
            "/api/fit",
            files={"file": (name, f.read(), "image/jpeg")},
            data={"target": target},
            headers=headers or {},
        )


def test_fit_compresses_in_one_call_and_links_the_result(web, photo_jpg):
    client, _, _ = web
    target_kb = photo_jpg.stat().st_size // 2000  # about half, in 1000-byte KB
    res = _fit(client, photo_jpg, f"{target_kb}KB", headers={"X-Forwarded-Proto": "https"})
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "done"
    assert body["fits"] is True
    assert body["target_bytes"] == target_kb * 1000
    assert body["final_bytes"] <= body["target_bytes"]
    # An absolute link an agent can fetch as is, honouring the proxy's scheme.
    assert body["download_url"].startswith("https://testserver/api/jobs/")
    path = body["download_url"].split("testserver", 1)[1]
    download = client.get(path)
    assert download.status_code == 200
    assert len(download.content) == body["final_bytes"]


def test_fit_keeps_a_png_a_png_unless_jpeg_is_allowed(web, photo_png):
    # The photo_png fixture has no 256-colour PNG under 40 KB; a JPEG gets there.
    client, _, _ = web
    with open(photo_png, "rb") as f:
        data = f.read()
    kept = client.post("/api/fit", files={"file": ("p.png", data, "image/png")}, data={"target": "40KB"})
    assert kept.status_code == 200
    body = kept.json()
    assert body["fits"] is False and body["needs_jpeg"] is True
    assert client.get(body["download_url"].split("testserver", 1)[1]).content[:4] == b"\x89PNG"

    allowed = client.post(
        "/api/fit", files={"file": ("p.png", data, "image/png")},
        data={"target": "40KB", "allow_jpeg": "true"},
    )
    body = allowed.json()
    assert body["fits"] is True and body["needs_jpeg"] is False
    assert client.get(body["download_url"].split("testserver", 1)[1]).content[:2] == b"\xff\xd8"


@pytest.mark.skipif(shutil.which("gifsicle") is None, reason="gifsicle not installed")
def test_fit_returns_an_animated_gif_for_a_gif(web, tmp_path):
    client, _, _ = web
    frames = [Image.effect_noise((160, 90), 40 + 5 * i).convert("RGB") for i in range(8)]
    gif = tmp_path / "clip.gif"
    frames[0].save(gif, save_all=True, append_images=frames[1:], duration=60, loop=0)
    res = client.post(
        "/api/fit", files={"file": ("clip.gif", gif.read_bytes(), "image/gif")},
        data={"target": str(gif.stat().st_size // 3)},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["fits"] is True
    got = client.get(body["download_url"].split("testserver", 1)[1])
    assert got.headers["content-type"] == "image/gif"
    with Image.open(io.BytesIO(got.content)) as im:
        assert im.format == "GIF" and im.n_frames == 8


def test_fit_logs_only_the_callers_product_name(web, photo_jpg, caplog):
    client, _, _ = web
    with caplog.at_level("INFO", logger="uvicorn.error"):
        _fit(client, photo_jpg, "1MB", headers={"User-Agent": "fitfilesize-mcp/0.2.0 (client: claude-ai 1.0)"})
    assert "api/fit from fitfilesize-mcp/0.2.0" in caplog.text
    assert "claude-ai" not in caplog.text


def test_fit_rejects_a_target_it_cannot_read(web, photo_jpg):
    client, _, settings = web
    res = _fit(client, photo_jpg, "about two hundred")
    assert res.status_code == 422
    assert "200KB" in res.json()["detail"]
    # Refused before anything was stored.
    assert not settings.data_dir.exists() or not any(settings.data_dir.iterdir())


def test_fit_answers_202_with_links_when_the_run_is_slow(tmp_path, photo_jpg, monkeypatch):
    # An async queue with no worker: the job never leaves "queued".
    monkeypatch.setattr(web_app, "FIT_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(web_app, "FIT_POLL_INTERVAL", 0.05)
    settings = Settings(data_dir=tmp_path / "data")
    r = fakeredis.FakeRedis()
    q = Queue(settings.queue_name, connection=r, is_async=True)
    app = create_app(settings=settings, redis_conn=r, queue=q, background_sweep=False)
    with TestClient(app) as client:
        res = _fit(client, photo_jpg, "100KB")
    assert res.status_code == 202
    body = res.json()
    assert body["status"] == "queued"
    assert body["status_url"].endswith(f"/api/jobs/{body['job_id']}")
    assert body["download_url"].endswith(f"/api/jobs/{body['job_id']}/download")


def test_fit_counts_against_both_hourly_budgets(tmp_path, photo_jpg):
    app, _ = _limited_app(tmp_path, uploads_per_hour=1, runs_per_hour=5)
    with TestClient(app) as client:
        assert _fit(client, photo_jpg, "100KB").status_code == 200
        refused = _fit(client, photo_jpg, "100KB")
        assert refused.status_code == 429
        assert "files an hour" in refused.json()["detail"]
        assert client.get("/api/limits").json()["runs"]["remaining"] == 4


def test_parse_limit_uses_decimal_units():
    from fitpdf.units import parse_limit

    assert parse_limit("200KB") == 200_000
    assert parse_limit("1.5 mb") == 1_500_000
    assert parse_limit("200000") == 200_000
    for bad in ("", "abc", "0KB", "-5KB"):
        with pytest.raises(ValueError):
            parse_limit(bad)


def test_openapi_describes_the_one_call_route(web):
    client, _, _ = web
    spec = client.get("/openapi.json").json()
    assert spec["info"]["title"] == "FitFileSize API"
    assert "/api/fit" in spec["paths"]
    assert "POST /api/fit" in spec["info"]["description"]
    # Generated clients refuse a spec with repeated operation ids.
    ids = [op["operationId"] for ops in spec["paths"].values() for op in ops.values()]
    assert len(ids) == len(set(ids))


def test_terminal_status_and_completion_time_land_together(web, photo_jpg, monkeypatch):
    # Seen on production: /api/fit read a job between the worker's "done" write
    # and its completion stamp, and reported the 30-minute pending window as
    # expires_in instead of the 10 minutes the file actually lives.
    client, r, settings = web
    monkeypatch.setattr(store, "mark_completed", lambda *a, **k: None)  # freeze in the gap
    done = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    target = int(photo_jpg.stat().st_size * 0.5)
    client.post(f"/api/jobs/{done}/compress", json={"target_bytes": target})
    failed = _upload(client, photo_jpg, "b.jpg").json()["job_id"]
    store.fail_job(r, failed, "boom", settings.ttl_seconds, settings.pending_ttl_seconds)

    for job_id in (done, failed):
        state = client.get(f"/api/jobs/{job_id}").json()
        assert state["status"] in ("done", "error")
        assert state["expires_in"] <= settings.ttl_seconds


def test_compress_to_exact_pixels(web, photo_jpg):
    client, _, _ = web
    job_id = _upload(client, photo_jpg, name="photo.jpg").json()["job_id"]
    res = client.post(
        f"/api/jobs/{job_id}/compress",
        json={"target_bytes": 50_000, "width": 200, "height": 230},
    )
    assert res.status_code == 202
    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == "done"
    assert state["hit_target"] is True
    # photo_jpg is landscape, so a portrait frame trims its sides.
    assert any("trimmed" in w for w in state["warnings"])
    download = client.get(f"/api/jobs/{job_id}/download")
    out = download.content
    assert len(out) <= 50_000
    with Image.open(io.BytesIO(out)) as im:
        assert im.size == (200, 230)


def test_compress_refuses_half_a_size_and_pdf_resizes(web, photo_jpg, image_pdf):
    client, _, _ = web
    job_id = _upload(client, photo_jpg, name="photo.jpg").json()["job_id"]
    res = client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": 50_000, "width": 200})
    assert res.status_code == 422
    assert "both width and height" in res.json()["detail"]

    pdf_id = _upload(client, image_pdf).json()["job_id"]
    res = client.post(
        f"/api/jobs/{pdf_id}/compress",
        json={"target_bytes": 50_000, "width": 200, "height": 230},
    )
    assert res.status_code == 422
    assert "images only" in res.json()["detail"]

    res = client.post(
        f"/api/jobs/{job_id}/compress",
        json={"target_bytes": 50_000, "width": 200, "height": 230, "fit": "stretch"},
    )
    assert res.status_code == 422


def test_compress_crops_where_the_visitor_placed_the_box(web, tmp_path):
    client, _, _ = web
    src = tmp_path / "halves.png"
    im = Image.new("RGB", (400, 200), (220, 0, 0))
    im.paste((0, 0, 220), (200, 0, 400, 200))
    im.save(src)
    job_id = _upload(client, src, name="halves.png").json()["job_id"]
    res = client.post(
        f"/api/jobs/{job_id}/compress",
        json={"target_bytes": 50_000, "width": 100, "height": 100, "crop_x": 1, "crop_y": 0.5},
    )
    assert res.status_code == 202
    out = client.get(f"/api/jobs/{job_id}/download").content
    with Image.open(io.BytesIO(out)) as res_im:
        assert res_im.getpixel((50, 50))[2] > 200  # the blue right half


def test_compress_refuses_a_crop_position_it_cannot_use(web, photo_jpg):
    client, _, _ = web
    job_id = _upload(client, photo_jpg, name="photo.jpg").json()["job_id"]
    url = f"/api/jobs/{job_id}/compress"
    size = {"target_bytes": 50_000, "width": 200, "height": 230}
    res = client.post(url, json={**size, "crop_x": 0.2})
    assert res.status_code == 422
    assert "both crop_x and crop_y" in res.json()["detail"]
    res = client.post(url, json={**size, "fit": "pad", "crop_x": 0.2, "crop_y": 0.5})
    assert "exact-size crop" in res.json()["detail"]
    res = client.post(url, json={"target_bytes": 50_000, "crop_x": 0.2, "crop_y": 0.5})
    assert "exact-size crop" in res.json()["detail"]
    res = client.post(url, json={**size, "crop_x": 2, "crop_y": 0.5})
    assert res.status_code == 422


def test_fit_takes_exact_pixels_in_one_call(web, photo_jpg):
    client, _, _ = web
    with open(photo_jpg, "rb") as f:
        res = client.post(
            "/api/fit",
            files={"file": ("a.jpg", f.read(), "image/jpeg")},
            data={"target": "30KB", "width": "150", "height": "150", "fit": "pad"},
        )
    assert res.status_code == 200
    body = res.json()
    assert body["fits"] is True
    assert any("white border" in w for w in body["warnings"])


def test_fit_keeps_a_png_at_exact_pixels_when_asked(web, photo_png):
    client, _, _ = web
    with open(photo_png, "rb") as f:
        data = f.read()

    def first_bytes(**extra):
        res = client.post(
            "/api/fit", files={"file": ("p.png", data, "image/png")},
            data={"target": "200KB", "width": "120", "height": "120", **extra},
        )
        assert res.status_code == 200
        return client.get(res.json()["download_url"].split("testserver", 1)[1]).content[:4]

    assert first_bytes()[:2] == b"\xff\xd8"
    assert first_bytes(keep_format="true") == b"\x89PNG"


def test_fit_drops_the_upload_when_the_size_is_refused(web, image_pdf):
    client, _, settings = web
    with open(image_pdf, "rb") as f:
        res = client.post(
            "/api/fit",
            files={"file": ("a.pdf", f.read(), "application/pdf")},
            data={"target": "200KB", "width": "200", "height": "200"},
        )
    assert res.status_code == 422
    assert not any(settings.data_dir.iterdir())


def test_compression_reuses_the_floor_render_from_analyze(web, photo_jpg):
    client, r, settings = web
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    client.post(f"/api/jobs/{job_id}/analyze")
    floors = list((settings.data_dir / job_id).glob("floor.*"))
    assert len(floors) == 1

    # A target below the floor: nothing fits, and the answer is the floor
    # render itself, so the run needs no render at all.
    floor_bytes = floors[0].stat().st_size
    client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": floor_bytes - 1})
    events = store.get_events(r, job_id)
    assert [e for e in events if e["stage"] == "rung_start"] == []
    state = client.get(f"/api/jobs/{job_id}").json()
    assert state["status"] == "done"
    assert state["hit_target"] is False
    assert state["final_bytes"] == floor_bytes
    # The floor file is never offered as the download.
    assert client.get(f"/api/jobs/{job_id}/download").status_code == 200
    assert not any(p.name.startswith("floor") for p in (settings.data_dir / job_id).glob("output.*"))


def test_done_event_carries_the_completion_deletion_window(web, photo_jpg):
    # The page reads expires_in on connect, while the job is still pending
    # (30 minutes); the done event must carry the real post-completion window.
    client, r, settings = web
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": photo_jpg.stat().st_size // 2})
    done = next(e for e in store.get_events(r, job_id) if e["stage"] == "done")
    assert done["expires_in"] == settings.ttl_seconds


# --------------------------------------------------------------------------- #
# Head-start runs: `prepare` starts the run while the visitor looks at the
# size picker; their Compress adopts it or replaces it. The test queue runs
# jobs synchronously, so a prepared run has finished by the time its request
# returns, the case where the visitor takes longer than the run.
# --------------------------------------------------------------------------- #


def _events(client, job_id):
    body = client.get(f"/api/jobs/{job_id}/events").text
    data = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    return [d for d in data if "stage" in d]  # progress events, not the state snapshots


def test_a_head_start_holds_back_the_deletion_clock_until_adopted(web, photo_jpg):
    client, r, settings = web
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    target = photo_jpg.stat().st_size // 5
    res = client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target, "prepare": True})
    assert res.status_code == 202
    job = store.get_job(r, job_id)
    assert job["status"] == "done"
    # Nobody has seen this run yet: no completion stamp, still the pending clock.
    assert "completed_at" not in job
    assert client.get(f"/api/jobs/{job_id}").json()["expires_in"] > settings.ttl_seconds


def test_compress_with_the_same_settings_adopts_the_head_start(web, photo_jpg):
    client, r, settings = web
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    target = photo_jpg.stat().st_size // 5
    client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target, "prepare": True})
    run_id = store.get_job(r, job_id)["run_id"]
    runs_left = client.get("/api/limits").json()["runs"]["remaining"]

    res = client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target})
    assert res.status_code == 202
    job = store.get_job(r, job_id)
    assert job["run_id"] == run_id  # the same run, not a second one
    assert job["prepared"] == "0"
    assert "completed_at" in job  # the download window starts now
    assert 0 < client.get(f"/api/jobs/{job_id}").json()["expires_in"] <= settings.ttl_seconds
    assert client.get("/api/limits").json()["runs"]["remaining"] == runs_left
    # The page's stream replays the whole run and its result.
    assert [e["stage"] for e in _events(client, job_id)][-1] == "done"
    assert client.get(f"/api/jobs/{job_id}/download").status_code == 200


def test_compress_with_other_settings_replaces_the_head_start(web, photo_jpg):
    client, r, _ = web
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    size = photo_jpg.stat().st_size
    client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": size // 5, "prepare": True})
    old = store.get_job(r, job_id)["run_id"]

    res = client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": size // 20})
    assert res.status_code == 202
    job = store.get_job(r, job_id)
    assert job["run_id"] != old
    assert int(job["target_bytes"]) == size // 20
    starts = [e for e in _events(client, job_id) if e["stage"] == "start"]
    assert [e["target_bytes"] for e in starts] == [size // 20]  # none of the old run's events
    out = client.get(f"/api/jobs/{job_id}/download")
    assert out.status_code == 200
    assert len(out.content) <= size // 20
    # The old run's file is gone, not left to be served.
    files = [p.name for p in (web[2].data_dir / job_id).glob("output*")]
    assert all(job["run_id"] in name for name in files)


def test_a_head_start_never_replaces_a_run_the_visitor_asked_for(web, photo_jpg):
    client, r, _ = web
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    target = photo_jpg.stat().st_size // 5
    client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target})
    run_id = store.get_job(r, job_id)["run_id"]
    res = client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target // 2, "prepare": True})
    assert res.status_code == 409
    assert store.get_job(r, job_id)["run_id"] == run_id


def test_a_replaced_run_stops_and_writes_nothing(web, photo_jpg, monkeypatch):
    # The visitor picks another size while the head-start is mid-run: the old
    # run must stop at its next step and leave the new run's state alone.
    client, r, settings = web
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    src = next((settings.data_dir / job_id).glob("input.*"))
    store.update_job(r, job_id, run_id="old", status="queued")

    def replaced_mid_run(*args, on_progress, **kwargs):
        store.update_job(r, job_id, run_id="new", status="queued")
        store.clear_events(r, job_id)
        on_progress({"stage": "lossless", "size": 1})
        raise AssertionError("the run should have stopped")

    monkeypatch.setattr("fitpdf.web.jobs.compress_to_target", replaced_mid_run)
    q = Queue(settings.queue_name, connection=r, is_async=False)
    q.enqueue(
        run_compress, job_id, str(src), str(settings.data_dir / job_id / "output-old"),
        1000, settings.ttl_seconds, settings.pending_ttl_seconds, settings.gs_timeout,
        run_id="old",
    )
    job = store.get_job(r, job_id)
    assert job["status"] == "queued"  # the new run's, untouched
    assert store.get_events(r, job_id) == []


def test_deleting_the_file_stops_its_run(web, photo_jpg, monkeypatch):
    client, r, settings = web
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    src = next((settings.data_dir / job_id).glob("input.*"))
    store.update_job(r, job_id, run_id="r1", status="queued")

    def deleted_mid_run(*args, on_progress, **kwargs):
        client.delete(f"/api/jobs/{job_id}")
        on_progress({"stage": "lossless", "size": 1})
        raise AssertionError("the run should have stopped")

    monkeypatch.setattr("fitpdf.web.jobs.compress_to_target", deleted_mid_run)
    q = Queue(settings.queue_name, connection=r, is_async=False)
    q.enqueue(
        run_compress, job_id, str(src), str(settings.data_dir / job_id / "output-r1"),
        1000, settings.ttl_seconds, settings.pending_ttl_seconds, settings.gs_timeout,
        run_id="r1",
    )
    assert store.get_job(r, job_id) is None  # nothing written back after the delete


# --------------------------------------------------------------------------- #
# Queue priority: head-starts wait on their own queue, below real runs.
# --------------------------------------------------------------------------- #


@pytest.fixture()
def queued(tmp_path):
    """The API with queues that hold jobs instead of running them."""
    settings = Settings(data_dir=tmp_path / "data", gs_timeout=120)
    r = fakeredis.FakeRedis()
    q = Queue(settings.queue_name, connection=r)
    pq = Queue(settings.prepare_queue_name, connection=r)
    app = create_app(settings=settings, redis_conn=r, queue=q, prepare_queue=pq, background_sweep=False)
    with TestClient(app) as client:
        yield client, r, q, pq


def test_head_starts_and_real_runs_go_on_separate_queues(queued, photo_jpg):
    client, _, q, pq = queued
    target = photo_jpg.stat().st_size // 5
    a = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    b = _upload(client, photo_jpg, "b.jpg").json()["job_id"]
    client.post(f"/api/jobs/{a}/compress", json={"target_bytes": target, "prepare": True})
    client.post(f"/api/jobs/{b}/compress", json={"target_bytes": target})
    assert [j.args[0] for j in pq.jobs] == [a]
    assert [j.args[0] for j in q.jobs] == [b]


def test_adopting_a_waiting_head_start_moves_it_up_without_spending_again(queued, photo_jpg):
    client, r, q, _ = queued
    target = photo_jpg.stat().st_size // 5
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target, "prepare": True})
    old_run = store.get_job(r, job_id)["run_id"]
    runs_left = client.get("/api/limits").json()["runs"]["remaining"]

    assert client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target}).status_code == 202
    job = store.get_job(r, job_id)
    assert job["prepared"] == "0" and job["run_id"] != old_run
    assert [j.args[0] for j in q.jobs] == [job_id]  # now with the real runs
    assert client.get("/api/limits").json()["runs"]["remaining"] == runs_left
    # The copy left on the low queue belongs to the old run: when the worker
    # gets to it, its first write finds a newer run and it does nothing.


def test_the_worker_takes_real_runs_before_waiting_head_starts(tmp_path):
    from rq import SimpleWorker
    from rq.job import Job

    from fitpdf.web.worker import queues

    settings = Settings(data_dir=tmp_path / "data")
    r = fakeredis.FakeRedis()
    work = queues(settings, r)
    real = next(q for q in work if q.name == settings.queue_name)
    prepare = next(q for q in work if q.name == settings.prepare_queue_name)
    first = prepare.enqueue(time.sleep, 0.01)  # queued first...
    second = real.enqueue(time.sleep, 0.01)
    SimpleWorker(work, connection=r).work(burst=True)
    done = {j: Job.fetch(j.id, connection=r).ended_at for j in (first, second)}
    assert done[second] < done[first]  # ...but the real run went first


# --------------------------------------------------------------------------- #
# Self-healing: failures that used to hang or 500 now report or recover.
# --------------------------------------------------------------------------- #


def _queued_run(client, q, job_id, target):
    """The RQ job the API really enqueues for a run, not a stand-in."""
    assert client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target}).status_code == 202
    return q.jobs[-1]


def test_a_killed_run_is_reported_at_once(queued, photo_jpg):
    from fitpdf.web.worker import killed_handler

    client, r, q, _ = queued
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    rq_job = _queued_run(client, q, job_id, photo_jpg.stat().st_size // 5)
    settings = Settings(data_dir=Path("unused"))
    killed_handler(settings, r)(rq_job, 123, 9, None)
    job = store.get_job(r, job_id)
    assert job["status"] == "error"
    assert job["error"] == store.KILLED_MESSAGE
    assert "completed_at" in job
    assert store.get_events(r, job_id)[-1] == {"stage": "error", "message": store.KILLED_MESSAGE}


def test_a_killed_run_that_was_already_replaced_reports_nothing(queued, photo_jpg):
    from fitpdf.web.worker import killed_handler

    client, r, q, _ = queued
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    size = photo_jpg.stat().st_size
    old = _queued_run(client, q, job_id, size // 5)
    store.update_job(r, job_id, status="done")  # let a second run be queued
    _queued_run(client, q, job_id, size // 10)
    killed_handler(Settings(data_dir=Path("unused")), r)(old, 123, 9, None)
    assert store.get_job(r, job_id)["status"] == "queued"
    assert store.get_events(r, job_id) == []


def test_redis_being_away_is_a_503_not_a_500(web, monkeypatch):
    import redis

    client, _, _ = web

    def away(*args, **kwargs):
        raise redis.ConnectionError("Connection refused")

    monkeypatch.setattr(store, "get_job", away)
    res = client.get("/api/jobs/abc")
    assert res.status_code == 503
    assert "try again" in res.json()["detail"]


def test_the_rate_limit_lets_requests_through_when_redis_is_away():
    from fitpdf.web import limits

    class Down:
        def pipeline(self):
            raise ConnectionError("gone")

    quota = limits.hit(Down(), "uploads", "1.2.3.4", 30)
    assert not quota.exceeded


def test_low_disk_sweeps_first_then_refuses_before_reading_the_upload(web, photo_jpg, monkeypatch):
    client, _, settings = web
    swept = []
    monkeypatch.setattr(web_app, "sweep_expired", lambda *a: swept.append(1) or 0)
    Usage = type("Usage", (), {})
    low = Usage()
    low.free = 1
    monkeypatch.setattr(web_app.shutil, "disk_usage", lambda path: low)
    res = _upload(client, photo_jpg, "a.jpg")
    assert res.status_code == 503
    assert "space" in res.json()["detail"]
    assert swept == [1]
    assert not any(settings.data_dir.iterdir())  # nothing was written


def test_an_image_too_big_to_process_is_refused_with_the_reason(web, tmp_path):
    client, _, settings = web
    png = tmp_path / "huge.png"
    Image.new("RGB", (8000, 7000)).save(png)  # 56 MP, a few KB: flat
    res = _upload(client, png, "huge.png")
    assert res.status_code == 422
    assert "56 megapixels" in res.json()["detail"]
    assert "JPEG" in res.json()["detail"]
    assert not any(settings.data_dir.iterdir())


def test_the_api_renders_one_floor_estimate_at_a_time(web, photo_jpg, monkeypatch):
    # Each decodes a whole upload in the API, up to 700 MiB for a 50 MP PNG;
    # two at once got the API OOMKilled at 1 GiB, so the rest wait.
    import threading
    from concurrent.futures import ThreadPoolExecutor

    client, _, _ = web
    lock, running, most = threading.Lock(), [0], [0]

    def slow_floor(*args, **kwargs):
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])
        time.sleep(0.3)
        with lock:
            running[0] -= 1
        return 1000

    monkeypatch.setattr(web_app, "estimate_floor", slow_floor)
    jobs = [_upload(client, photo_jpg, "a.jpg").json()["job_id"] for _ in range(4)]
    seen_waiting = set()

    def watch():
        # What the page polls: a job whose analysis waits says so.
        deadline = time.time() + 2
        while time.time() < deadline:
            for j in jobs:
                if client.get(f"/api/jobs/{j}").json().get("waiting") == "analysis":
                    seen_waiting.add(j)
            time.sleep(0.05)

    with ThreadPoolExecutor(5) as ex:
        watcher = ex.submit(watch)
        codes = list(ex.map(lambda j: client.post(f"/api/jobs/{j}/analyze").status_code, jobs))
        watcher.result()
    assert codes == [200] * 4
    assert most[0] == 1
    assert 1 <= len(seen_waiting) <= 3  # only ones behind the first wait
    assert all("waiting" not in client.get(f"/api/jobs/{j}").json() for j in jobs)


def test_a_webp_has_its_own_lower_pixel_cap(web, tmp_path):
    # WebP decodes at about 15 bytes a pixel, so 20 MP is refused although
    # a PNG that size is taken.
    client, _, _ = web
    webp = tmp_path / "big.webp"
    Image.new("RGB", (5000, 4000)).save(webp, "WEBP")
    res = _upload(client, webp, "big.webp")
    assert res.status_code == 422
    assert "20 megapixels" in res.json()["detail"]
    assert "for a WEBP is 16" in res.json()["detail"]
    png = tmp_path / "big.png"
    Image.new("RGB", (5000, 4000)).save(png)
    assert _upload(client, png, "big.png").status_code == 200


def test_a_large_phone_photo_is_still_taken(web, tmp_path):
    client, _, _ = web
    jpg = tmp_path / "48mp.jpg"
    Image.new("RGB", (8000, 6000)).save(jpg, quality=50)
    assert _upload(client, jpg, "48mp.jpg").status_code == 200


def test_limits_say_which_files_the_server_takes(web):
    # The page reads these to refuse a file before uploading it.
    from fitpdf.strategies import MAX_IMAGE_PIXELS, MAX_OTHER_IMAGE_PIXELS

    client, _, settings = web
    files = client.get("/api/limits").json()["files"]
    assert files == {
        "max_bytes": settings.max_upload_bytes,
        "max_pixels": {
            "jpeg": MAX_IMAGE_PIXELS["JPEG"],
            "webp": MAX_IMAGE_PIXELS["WEBP"],
            "other": MAX_OTHER_IMAGE_PIXELS,
        },
    }


def test_an_image_too_big_for_pillow_to_open_gets_the_pixel_message(web, tmp_path):
    # Over Pillow's own bomb limit (about 179 MP) it refuses to open the
    # file at all; the visitor should still hear why, not "not readable".
    import struct
    import zlib

    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    png = tmp_path / "200mp.png"
    png.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 20000, 10000, 8, 2, 0, 0, 0))
        + chunk(b"IEND", b"")
    )
    client, _, _ = web
    res = _upload(client, png, "200mp.png")
    assert res.status_code == 422
    assert "too many pixels" in res.json()["detail"]


def test_a_run_with_a_minimum_pads_up_to_it(web, photo_jpg):
    client, _, _ = web
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    res = client.post(
        f"/api/jobs/{job_id}/compress",
        json={"target_bytes": 20_000, "width": 140, "height": 60, "min_bytes": 10_240},
    )
    assert res.status_code == 202
    out = client.get(f"/api/jobs/{job_id}/download")
    assert 10_240 <= len(out.content) <= 20_000


def test_a_minimum_at_or_above_the_limit_is_refused(web, photo_jpg):
    client, _, _ = web
    job_id = _upload(client, photo_jpg, "a.jpg").json()["job_id"]
    res = client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": 20_000, "min_bytes": 20_000})
    assert res.status_code == 422


def test_fit_takes_a_minimum(web, photo_jpg):
    client, _, _ = web
    with open(photo_jpg, "rb") as f:
        res = client.post(
            "/api/fit",
            files={"file": ("a.jpg", f, "image/jpeg")},
            data={"target": "20KB", "minimum": "10KB", "width": "140", "height": "60"},
        )
    assert res.status_code == 200, res.text
    size = len(client.get(res.json()["download_url"].split("testserver")[-1]).content)
    assert 10_000 <= size <= 20_000
