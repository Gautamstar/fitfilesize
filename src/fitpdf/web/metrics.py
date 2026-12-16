"""Prometheus metrics for the FitFileSize API and RQ workers.

Metrics are served from a small dedicated HTTP server on port 9100
(configured via FITPDF_METRICS_PORT), never from the FastAPI app on port 8000.
The Cloudflare Tunnel reaches only the api Service on port 8000, and that
Service never lists port 9100, so /metrics stays unreachable from the internet.

Each API app and worker builds its own CollectorRegistry (the container
prometheus_client scrapes from) instead of mutating the global default
registry. create_app() is called dozens of times in the test suite; a
dedicated registry avoids "Duplicated timeseries in CollectorRegistry" errors,
keeps tests isolated from one another, and avoids exporting unused default
process/GC series that would eat into Grafana Cloud's active-series budget.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence

from prometheus_client import CollectorRegistry, Counter, Histogram, start_http_server
from prometheus_client.core import GaugeMetricFamily
from starlette.routing import Match

# Latency buckets in seconds for HTTP requests. The top bucket (120 s) covers
# /api/fit, which waits up to FIT_WAIT_SECONDS (80 s) for a compression run.
HTTP_DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)

# Latency buckets in seconds for worker compression jobs. The top bucket
# (1200 s) covers the queue's per-job timeout (FITPDF_GS_TIMEOUT * 8 + 120).
JOB_DURATION_BUCKETS = (0.5, 1, 2.5, 5, 10, 30, 60, 120, 300, 600, 1200)

# Server-Sent Events (SSE, long-lived streaming HTTP responses) stay open for
# the whole compression run and would swamp normal HTTP latency percentiles,
# so they are counted in fitpdf_http_requests_total but excluded from the
# duration histogram.
EXCLUDED_DURATION_ROUTES = frozenset({"/api/jobs/{job_id}/events"})

# Cap the HTTP method label to standard verbs so probes sending random method
# strings cannot create unbounded label combinations (cardinality explosion).
KNOWN_HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})

JOB_OUTCOMES = ("success", "failure", "killed")

_server_lock = threading.Lock()
_server_started = threading.Event()


def start_metrics_server(port: int | None, registry: CollectorRegistry) -> bool:
    """Start the Prometheus HTTP server on `port`, at most once per process.

    Returns True when this call starts the server, or False when metrics are
    disabled (`port` is None) or a server is already running in this process.
    """
    if port is None:
        return False
    with _server_lock:
        if _server_started.is_set():
            return False
        start_http_server(port, registry=registry)
        _server_started.set()
        return True


class QueueCollector:
    """Custom Prometheus collector that reads RQ queue depths from Redis at scrape time.

    Reading live from Redis on each scrape (instead of trying to track
    enqueues and dequeues inside the API process) stays accurate across worker
    restarts and multiple workers. Each scrape runs four O(1) Redis commands:
    LLEN (list length) on rq:queue:<queue> for waiting jobs, and ZCARD
    (sorted-set size) on rq:wip:<queue> (RQ 3.1's StartedJobRegistry key) for
    running jobs. If Redis raises any error, the collector skips queue samples
    so the /metrics scrape still succeeds with the remaining API metrics.
    """

    def __init__(self, redis_conn, queue_names: Sequence[str]):
        self._redis = redis_conn
        self._queue_names = tuple(queue_names)

    def describe(self):
        # Declaring the metric family here keeps CollectorRegistry.register()
        # from calling collect() (and therefore hitting Redis) during startup.
        yield GaugeMetricFamily(
            "fitpdf_queue_jobs",
            "Jobs currently queued or running in Redis",
            labels=["queue", "state"],
        )

    def collect(self):
        family = GaugeMetricFamily(
            "fitpdf_queue_jobs",
            "Jobs currently queued or running in Redis",
            labels=["queue", "state"],
        )
        try:
            for name in self._queue_names:
                queued = self._redis.llen(f"rq:queue:{name}")
                running = self._redis.zcard(f"rq:wip:{name}")
                family.add_metric([name, "queued"], queued)
                family.add_metric([name, "running"], running)
        except Exception:
            # Redis is down or timed out: skip the queue samples instead of
            # failing the entire scrape.
            return
        yield family


class ApiMetrics:
    """Prometheus metrics owned by one FastAPI app instance."""

    def __init__(self, redis_conn, queue_names: Sequence[str]):
        self.registry = CollectorRegistry()
        self.http_requests = Counter(
            "fitpdf_http_requests_total",
            "HTTP requests handled by the FitFileSize API",
            ["method", "route", "status"],
            registry=self.registry,
        )
        self.http_duration = Histogram(
            "fitpdf_http_request_duration_seconds",
            "HTTP request duration in seconds, excluding SSE streams",
            ["method", "route"],
            buckets=HTTP_DURATION_BUCKETS,
            registry=self.registry,
        )
        self.registry.register(QueueCollector(redis_conn, queue_names))

    def record_http(self, method: str, route: str, status: str, duration: float) -> None:
        self.http_requests.labels(method=method, route=route, status=status).inc()
        if route not in EXCLUDED_DURATION_ROUTES:
            self.http_duration.labels(method=method, route=route).observe(duration)


def _normalize_method(method: str) -> str:
    upper = method.upper()
    return upper if upper in KNOWN_HTTP_METHODS else "OTHER"


def _route_template(scope: dict, routes) -> str:
    """Return the matched Starlette route template, or 'other' when unmatched.

    After normal routing, Starlette stores the matched Route in scope['route']
    so its .path is the template (e.g. '/api/jobs/{job_id}/download'), never
    the raw URL containing an unbounded job id. Requests short-circuited
    before routing (rate-limit 429s from limit_uploads or CORS preflights) do
    not populate scope['route'], so we fall back to matching against the app's
    registered routes before returning 'other'.
    """
    route = scope.get("route")
    path = getattr(route, "path", None)
    if path is not None:
        return path

    partial_path: str | None = None
    for candidate in routes:
        match, _ = candidate.matches(scope)
        candidate_path = getattr(candidate, "path", None)
        if match == Match.FULL and candidate_path is not None:
            return candidate_path
        if match == Match.PARTIAL and partial_path is None and candidate_path is not None:
            partial_path = candidate_path
    return partial_path if partial_path is not None else "other"


class HttpMetricsMiddleware:
    """Pure ASGI (Asynchronous Server Gateway Interface) middleware for HTTP metrics.

    Implemented at the raw ASGI layer rather than Starlette's BaseHTTPMiddleware
    so streaming responses (SSE progress streams and FileResponse downloads)
    pass through without extra body buffering or wrapper tasks, and unhandled
    exceptions are still counted as HTTP 500 responses.
    """

    def __init__(self, app, metrics: ApiMetrics, routes):
        self.app = app
        self.metrics = metrics
        self.routes = routes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        started = time.monotonic()
        status_code: int | None = None

        async def send_wrapper(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            if status_code is None:
                status_code = 500
            raise
        finally:
            if status_code is not None:
                duration = max(0.0, time.monotonic() - started)
                route = _route_template(scope, self.routes)
                method = _normalize_method(scope["method"])
                self.metrics.record_http(method, route, str(status_code), duration)


class WorkerMetrics:
    """Prometheus metrics owned by one RQ worker parent process."""

    def __init__(self, queue_names: Sequence[str] = ()):
        self.registry = CollectorRegistry()
        self.jobs_total = Counter(
            "fitpdf_jobs_total",
            "RQ compression jobs finished by this worker",
            ["queue", "outcome"],
            registry=self.registry,
        )
        self.job_duration = Histogram(
            "fitpdf_job_duration_seconds",
            "RQ compression job duration in seconds",
            ["queue", "outcome"],
            buckets=JOB_DURATION_BUCKETS,
            registry=self.registry,
        )
        # Pre-initialize the six (queue, outcome) counter series to 0 so an
        # idle worker exports fitpdf_jobs_total immediately and Prometheus
        # rate()/increase() queries do not miss the very first failure or kill.
        for queue in queue_names:
            for outcome in JOB_OUTCOMES:
                self.jobs_total.labels(queue=queue, outcome=outcome)

    def record_job(self, queue: str, outcome: str, duration: float) -> None:
        self.jobs_total.labels(queue=queue, outcome=outcome).inc()
        self.job_duration.labels(queue=queue, outcome=outcome).observe(max(0.0, duration))
