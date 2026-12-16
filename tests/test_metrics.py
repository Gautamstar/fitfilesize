"""Tests for Prometheus metrics on the API and RQ worker."""

import threading
from datetime import timedelta

import fakeredis
from fastapi.testclient import TestClient
from prometheus_client import generate_latest
from rq import Queue
from rq.job import JobStatus
from rq.registry import StartedJobRegistry
from rq.utils import now as rq_now

from fitpdf.web import metrics as metrics_mod
from fitpdf.web import store
from fitpdf.web.app import create_app
from fitpdf.web.config import Settings
from fitpdf.web.worker import FitWorker, WindowsWorker, killed_handler


def _make_app(tmp_path, **settings_overrides):
    settings = Settings(data_dir=tmp_path / "data", **settings_overrides)
    r = fakeredis.FakeRedis()
    q = Queue(settings.queue_name, connection=r, is_async=False)
    pq = Queue(settings.prepare_queue_name, connection=r, is_async=False)
    app = create_app(
        settings=settings,
        redis_conn=r,
        queue=q,
        prepare_queue=pq,
        background_sweep=False,
    )
    return app, r, q, pq, settings


def _upload_jpg(client, photo_jpg, name="photo.jpg"):
    with open(photo_jpg, "rb") as f:
        return client.post("/api/upload", files={"file": (name, f.read(), "image/jpeg")})


def test_http_counters_and_route_templates(tmp_path, photo_jpg):
    app, _, _, _, _ = _make_app(tmp_path)
    reg = app.state.metrics_registry

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/health").status_code == 200
        assert client.get("/api/jobs/missing-id-12345").status_code == 404
        assert client.get("/does-not-exist/abc").status_code == 404
        # /metrics must not be exposed on the FastAPI app (port 8000).
        assert client.get("/metrics").status_code == 404

        job_id = _upload_jpg(client, photo_jpg).json()["job_id"]
        assert client.get(f"/api/jobs/{job_id}").status_code == 200
        target = int(photo_jpg.stat().st_size * 0.5)
        assert (
            client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target}).status_code
            == 202
        )
        assert client.get(f"/api/jobs/{job_id}/download").status_code == 200

    assert (
        reg.get_sample_value(
            "fitpdf_http_requests_total",
            {"method": "GET", "route": "/health", "status": "200"},
        )
        == 2.0
    )
    assert (
        reg.get_sample_value(
            "fitpdf_http_requests_total",
            {"method": "GET", "route": "/api/jobs/{job_id}", "status": "404"},
        )
        == 1.0
    )
    assert (
        reg.get_sample_value(
            "fitpdf_http_requests_total",
            {"method": "GET", "route": "/api/jobs/{job_id}", "status": "200"},
        )
        == 1.0
    )
    assert (
        reg.get_sample_value(
            "fitpdf_http_requests_total",
            {"method": "GET", "route": "/api/jobs/{job_id}/download", "status": "200"},
        )
        == 1.0
    )
    # Both unmatched paths map to route="other" (bounded cardinality).
    assert (
        reg.get_sample_value(
            "fitpdf_http_requests_total",
            {"method": "GET", "route": "other", "status": "404"},
        )
        == 2.0
    )

    # Raw job ids must never appear anywhere in the exported Prometheus text.
    body = generate_latest(reg).decode()
    assert job_id not in body
    assert "missing-id-12345" not in body
    assert "/does-not-exist" not in body

    # Verify the HTTP latency histogram uses the shared contract's buckets.
    assert (
        reg.get_sample_value(
            "fitpdf_http_request_duration_seconds_count",
            {"method": "GET", "route": "/health"},
        )
        == 2.0
    )
    for bucket in metrics_mod.HTTP_DURATION_BUCKETS:
        val = reg.get_sample_value(
            "fitpdf_http_request_duration_seconds_bucket",
            {"method": "GET", "route": "/health", "le": str(float(bucket))},
        )
        assert val is not None


def test_rate_limited_upload_uses_route_template_not_other(tmp_path, photo_jpg):
    app, _, _, _, _ = _make_app(tmp_path, uploads_per_hour=1)
    reg = app.state.metrics_registry

    with TestClient(app) as client:
        assert _upload_jpg(client, photo_jpg).status_code == 200
        assert _upload_jpg(client, photo_jpg).status_code == 429

    assert (
        reg.get_sample_value(
            "fitpdf_http_requests_total",
            {"method": "POST", "route": "/api/upload", "status": "429"},
        )
        == 1.0
    )
    assert (
        reg.get_sample_value(
            "fitpdf_http_requests_total",
            {"method": "POST", "route": "other", "status": "429"},
        )
        is None
    )


def test_503_and_unhandled_500_are_counted_with_route_template(tmp_path, monkeypatch):
    import redis as redis_mod

    app, _, _, _, _ = _make_app(tmp_path)
    reg = app.state.metrics_registry

    def redis_down(*args, **kwargs):
        raise redis_mod.ConnectionError("Connection refused")

    monkeypatch.setattr(store, "get_job", redis_down)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/api/jobs/abc").status_code == 503

    def explode(*args, **kwargs):
        raise RuntimeError("unexpected crash")

    monkeypatch.setattr(store, "get_job", explode)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/api/jobs/abc").status_code == 500

    assert (
        reg.get_sample_value(
            "fitpdf_http_requests_total",
            {"method": "GET", "route": "/api/jobs/{job_id}", "status": "503"},
        )
        == 1.0
    )
    assert (
        reg.get_sample_value(
            "fitpdf_http_requests_total",
            {"method": "GET", "route": "/api/jobs/{job_id}", "status": "500"},
        )
        == 1.0
    )


def test_sse_route_counted_but_excluded_from_duration_histogram(tmp_path, photo_jpg):
    app, _, _, _, _ = _make_app(tmp_path)
    reg = app.state.metrics_registry

    with TestClient(app) as client:
        job_id = _upload_jpg(client, photo_jpg).json()["job_id"]
        target = int(photo_jpg.stat().st_size * 0.5)
        client.post(f"/api/jobs/{job_id}/compress", json={"target_bytes": target})
        with client.stream("GET", f"/api/jobs/{job_id}/events") as res:
            assert res.status_code == 200
            for _ in res.iter_lines():
                pass

    assert (
        reg.get_sample_value(
            "fitpdf_http_requests_total",
            {"method": "GET", "route": "/api/jobs/{job_id}/events", "status": "200"},
        )
        == 1.0
    )
    assert (
        reg.get_sample_value(
            "fitpdf_http_request_duration_seconds_count",
            {"method": "GET", "route": "/api/jobs/{job_id}/events"},
        )
        is None
    )


def test_queue_gauge_reads_queued_and_running_from_redis(tmp_path):
    app, r, _, _, _ = _make_app(tmp_path)
    reg = app.state.metrics_registry

    # Empty queues report 0 across all four series.
    assert reg.get_sample_value("fitpdf_queue_jobs", {"queue": "fitpdf", "state": "queued"}) == 0.0
    assert reg.get_sample_value("fitpdf_queue_jobs", {"queue": "fitpdf", "state": "running"}) == 0.0
    assert (
        reg.get_sample_value("fitpdf_queue_jobs", {"queue": "fitpdf-prepare", "state": "queued"})
        == 0.0
    )
    assert (
        reg.get_sample_value("fitpdf_queue_jobs", {"queue": "fitpdf-prepare", "state": "running"})
        == 0.0
    )

    # Populate RQ 3.1's exact queue list (rq:queue:<q>) and wip sorted set (rq:wip:<q>).
    r.rpush("rq:queue:fitpdf", "job-1", "job-2", "job-3")
    r.zadd(StartedJobRegistry("fitpdf", connection=r).key, {"job-4": 100.0})
    r.rpush("rq:queue:fitpdf-prepare", "job-5")
    r.zadd(StartedJobRegistry("fitpdf-prepare", connection=r).key, {"job-6": 100.0, "job-7": 101.0})

    assert reg.get_sample_value("fitpdf_queue_jobs", {"queue": "fitpdf", "state": "queued"}) == 3.0
    assert reg.get_sample_value("fitpdf_queue_jobs", {"queue": "fitpdf", "state": "running"}) == 1.0
    assert (
        reg.get_sample_value("fitpdf_queue_jobs", {"queue": "fitpdf-prepare", "state": "queued"})
        == 1.0
    )
    assert (
        reg.get_sample_value("fitpdf_queue_jobs", {"queue": "fitpdf-prepare", "state": "running"})
        == 2.0
    )


def test_queue_gauge_skips_samples_on_redis_error(tmp_path, monkeypatch):
    app, r, _, _, _ = _make_app(tmp_path)
    reg = app.state.metrics_registry

    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

    def broken_llen(_key):
        raise ConnectionError("redis down")

    monkeypatch.setattr(r, "llen", broken_llen)

    # Scraping must still succeed and include the HTTP metrics, just without queue samples.
    output = generate_latest(reg).decode()
    assert 'fitpdf_http_requests_total{method="GET",route="/health",status="200"} 1.0' in output
    assert "fitpdf_queue_jobs{" not in output


def test_repeated_create_app_calls_never_raise_duplicate_timeseries(tmp_path):
    apps = []
    for i in range(15):
        app, _, _, _, _ = _make_app(tmp_path / f"app-{i}")
        apps.append(app)

    # Each app's registry is isolated: traffic on one does not bleed into another.
    with TestClient(apps[0]) as client:
        assert client.get("/health").status_code == 200

    assert (
        apps[0].state.metrics_registry.get_sample_value(
            "fitpdf_http_requests_total",
            {"method": "GET", "route": "/health", "status": "200"},
        )
        == 1.0
    )
    assert (
        apps[1].state.metrics_registry.get_sample_value(
            "fitpdf_http_requests_total",
            {"method": "GET", "route": "/health", "status": "200"},
        )
        is None
    )


def test_metrics_server_starts_only_when_env_port_set_and_once_per_process(tmp_path, monkeypatch):
    started_calls = []

    def fake_start(port, registry=None):
        started_calls.append((port, registry))

    monkeypatch.setattr(metrics_mod, "start_http_server", fake_start)
    monkeypatch.setattr(metrics_mod, "_server_started", threading.Event())

    # Unset FITPDF_METRICS_PORT -> server is never started.
    monkeypatch.delenv("FITPDF_METRICS_PORT", raising=False)
    assert Settings.from_env().metrics_port is None
    _make_app(tmp_path / "no-port")
    assert started_calls == []

    # Empty FITPDF_METRICS_PORT -> also treated as disabled.
    monkeypatch.setenv("FITPDF_METRICS_PORT", "")
    assert Settings.from_env().metrics_port is None

    # Set FITPDF_METRICS_PORT=9100 -> parsed and started once even across repeated create_app calls.
    monkeypatch.setenv("FITPDF_METRICS_PORT", "9100")
    assert Settings.from_env().metrics_port == 9100
    _make_app(tmp_path / "first", metrics_port=9100)
    _make_app(tmp_path / "second", metrics_port=9100)
    assert len(started_calls) == 1
    assert started_calls[0][0] == 9100


def _noop():
    return "ok"


def _boom():
    raise RuntimeError("boom")


def test_worker_parent_hook_records_success_failure_and_killed(tmp_path, monkeypatch):
    r = fakeredis.FakeRedis()
    q = Queue("fitpdf", connection=r)
    pq = Queue("fitpdf-prepare", connection=r)
    worker_metrics = metrics_mod.WorkerMetrics(queue_names=("fitpdf", "fitpdf-prepare"))

    # Also verify killed_handler still runs when a work horse is killed.
    settings = Settings(data_dir=tmp_path / "data")
    store.create_job(r, "j-killed", {"status": "compressing", "run_id": "r1"}, 600)

    worker = FitWorker(
        [q, pq],
        connection=r,
        work_horse_killed_handler=killed_handler(settings, r),
        metrics=worker_metrics,
    )
    worker.register_birth()

    # 1. Success in the parent path (simulate child writing FINISHED + timestamps to Redis).
    ok_job = q.enqueue(_noop)
    ok_start = rq_now() - timedelta(seconds=3.5)
    ok_end = ok_start + timedelta(seconds=3.5)

    def simulate_success(job, queue):
        job.started_at = ok_start
        job.ended_at = ok_end
        job.set_status(JobStatus.FINISHED)
        job.save()

    monkeypatch.setattr(worker, "fork_work_horse", simulate_success)
    monkeypatch.setattr(worker, "wait_for_horse", lambda: (1001, 0, None))
    worker.execute_job(ok_job, q)

    # 2. Failure in the parent path (child catches exception, writes FAILED, exits 0).
    fail_job = pq.enqueue(_boom)
    fail_start = rq_now() - timedelta(seconds=12.0)
    fail_end = fail_start + timedelta(seconds=12.0)

    def simulate_failure(job, queue):
        job.started_at = fail_start
        job.ended_at = fail_end
        job.set_status(JobStatus.FAILED)
        job.save()

    monkeypatch.setattr(worker, "fork_work_horse", simulate_failure)
    monkeypatch.setattr(worker, "wait_for_horse", lambda: (1002, 0, None))
    worker.execute_job(fail_job, pq)

    # 3. Killed in the parent path (horse terminated by SIGKILL, waitpid status 9).
    killed_job = q.enqueue(
        "fitpdf.web.jobs.run_compress",
        "j-killed",
        "/tmp/in.pdf",
        "/tmp/out",
        1000,
        600,
        1800,
        120,
        run_id="r1",
    )

    def simulate_killed(job, queue):
        # Child died before writing FINISHED or FAILED.
        job.set_status(JobStatus.STARTED)
        job.save()

    monkeypatch.setattr(worker, "fork_work_horse", simulate_killed)
    monkeypatch.setattr(worker, "wait_for_horse", lambda: (1003, 9, None))
    worker.execute_job(killed_job, q)

    reg = worker_metrics.registry
    assert (
        reg.get_sample_value("fitpdf_jobs_total", {"queue": "fitpdf", "outcome": "success"}) == 1.0
    )
    assert (
        reg.get_sample_value("fitpdf_jobs_total", {"queue": "fitpdf", "outcome": "failure"}) == 0.0
    )
    assert (
        reg.get_sample_value("fitpdf_jobs_total", {"queue": "fitpdf", "outcome": "killed"}) == 1.0
    )
    assert (
        reg.get_sample_value("fitpdf_jobs_total", {"queue": "fitpdf-prepare", "outcome": "failure"})
        == 1.0
    )

    # Verify histogram recorded durations and uses the shared contract's buckets.
    assert (
        reg.get_sample_value(
            "fitpdf_job_duration_seconds_sum", {"queue": "fitpdf", "outcome": "success"}
        )
        == 3.5
    )
    assert (
        reg.get_sample_value(
            "fitpdf_job_duration_seconds_sum", {"queue": "fitpdf-prepare", "outcome": "failure"}
        )
        == 12.0
    )
    assert (
        reg.get_sample_value(
            "fitpdf_job_duration_seconds_count", {"queue": "fitpdf", "outcome": "killed"}
        )
        == 1.0
    )
    for bucket in metrics_mod.JOB_DURATION_BUCKETS:
        val = reg.get_sample_value(
            "fitpdf_job_duration_seconds_bucket",
            {"queue": "fitpdf", "outcome": "success", "le": str(float(bucket))},
        )
        assert val is not None

    # The existing killed_handler still reported the killed run to Redis.
    assert store.get_job(r, "j-killed")["status"] == "error"
    assert store.get_job(r, "j-killed")["error"] == store.KILLED_MESSAGE


def test_windows_worker_records_metrics_and_keeps_heartbeat_and_rejoin(tmp_path, monkeypatch):
    from fitpdf.web import worker as worker_mod

    beat = tmp_path / "heartbeat"
    monkeypatch.setattr(worker_mod, "HEARTBEAT_FILE", beat)

    r = fakeredis.FakeRedis()
    q = Queue("fitpdf", connection=r)
    q.enqueue(_noop)
    q.enqueue(_boom)

    worker_metrics = metrics_mod.WorkerMetrics(queue_names=("fitpdf", "fitpdf-prepare"))
    worker = WindowsWorker([q], connection=r, metrics=worker_metrics)
    worker.work(burst=True)

    # HeartbeatFile touched the file during register_birth / heartbeat.
    assert beat.exists()
    # Rejoin re-registers when the worker key expires.
    r.delete(worker.key)
    worker.heartbeat()
    assert r.exists(worker.key)

    reg = worker_metrics.registry
    assert (
        reg.get_sample_value("fitpdf_jobs_total", {"queue": "fitpdf", "outcome": "success"}) == 1.0
    )
    assert (
        reg.get_sample_value("fitpdf_jobs_total", {"queue": "fitpdf", "outcome": "failure"}) == 1.0
    )
    assert (
        reg.get_sample_value(
            "fitpdf_job_duration_seconds_count", {"queue": "fitpdf", "outcome": "success"}
        )
        == 1.0
    )
    assert (
        reg.get_sample_value(
            "fitpdf_job_duration_seconds_count", {"queue": "fitpdf", "outcome": "failure"}
        )
        == 1.0
    )
