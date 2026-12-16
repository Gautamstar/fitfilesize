"""Worker entry point: python -m fitpdf.web.worker

Uses the standard forking Worker on Linux (Docker). On Windows, where fork is
unavailable, falls back to SimpleWorker with timer-based job timeouts.
"""

import sys
import tempfile
import time
from pathlib import Path

from rq import Queue, SimpleWorker, Worker
from rq.job import JobStatus
from rq.timeouts import TimerDeathPenalty

from . import metrics as metrics_mod
from . import store
from .config import Settings

# How long the worker's registration lives without a heartbeat. RQ refreshes
# it at least every WORKER_TTL - 15 seconds while idle, and while a job runs,
# and it expires WORKER_TTL + 60 seconds after the last one. /health reads
# it: a worker that hangs drops out within about two minutes, and Render
# restarts the container. RQ's default (420 s) would take nine.
WORKER_TTL = 60

# Touched on every heartbeat that reaches Redis. Kubernetes' liveness probe
# for the workers (deploy/k8s/base/worker.yaml) restarts a worker whose file
# goes stale: the job deploy/watchdog.sh did when /health said "worker":
# false. A file instead of a Redis lookup keeps the probe to a shell one-liner,
# with no Python process started every 30 seconds. In the container this is
# /tmp, which starts empty with each new container, so an old file never
# vouches for a new process.
HEARTBEAT_FILE = Path(tempfile.gettempdir()) / "fitpdf-worker-heartbeat"


def touch_heartbeat() -> None:
    try:
        HEARTBEAT_FILE.touch()
    except OSError as e:  # a full or read-only /tmp must not stop the work
        print(f"could not touch heartbeat file {HEARTBEAT_FILE}: {e}")


class HeartbeatFile:
    """Mark the file at birth and after each heartbeat.

    RQ heartbeats every WORKER_TTL - 15 seconds while idle and every 30
    seconds while a job runs, but not at startup, so birth counts too.
    """

    def register_birth(self, *args, **kwargs):
        super().register_birth(*args, **kwargs)
        touch_heartbeat()

    def heartbeat(self, timeout=None, pipeline=None):
        super().heartbeat(timeout, pipeline)
        touch_heartbeat()


class Rejoin:
    """Register again when a heartbeat finds the registration gone.

    A worker frozen for longer than its TTL (the box swapping hard, or a
    paused container) loses its registration. When it wakes, RQ's heartbeat
    writes only last_heartbeat into a fresh hash, so the worker goes on taking
    jobs while /health, which looks for the queues it serves, reports it dead
    for good. Registering afresh puts it back in view.
    """

    def heartbeat(self, timeout=None, pipeline=None):
        if not self.connection.exists(self.key):
            self.log.warning("Worker %s: registration had expired; registering again", self.name)
            self.register_birth()
        super().heartbeat(timeout, pipeline)


class JobMetrics:
    """Record per-job outcome and duration in the RQ parent process.

    RQ's forking Worker runs each job in a short-lived child process ("work
    horse"), so Prometheus counters updated inside run_compress() would vanish
    when the child exits. Wrapping execute_job() keeps the metrics inside the
    parent process (the same process serving port 9100), and works the same
    way on WindowsWorker's non-forking SimpleWorker.

    handle_work_horse_killed() runs in the parent before RQ's
    handle_job_failure() marks the job FAILED in Redis, so remembering the
    killed job id lets us tell signal kills (outcome="killed", e.g. OOM)
    apart from normal Python exceptions (outcome="failure").
    """

    def __init__(self, *args, metrics: metrics_mod.WorkerMetrics | None = None, **kwargs):
        self._metrics = metrics
        self._killed_job_id: str | None = None
        super().__init__(*args, **kwargs)

    def handle_work_horse_killed(self, job, retpid, ret_val, rusage):
        self._killed_job_id = job.id
        return super().handle_work_horse_killed(job, retpid, ret_val, rusage)

    def execute_job(self, job, queue):
        self._killed_job_id = None
        started = time.monotonic()
        try:
            return super().execute_job(job, queue)
        finally:
            if self._metrics is not None:
                self._record_job_metrics(job, queue, time.monotonic() - started)

    def _record_job_metrics(self, job, queue, wall_seconds: float) -> None:
        try:
            if self._killed_job_id == job.id:
                outcome = "killed"
            else:
                try:
                    job.refresh()
                except Exception:
                    pass
                status = job.get_status(refresh=False)
                outcome = "success" if status == JobStatus.FINISHED else "failure"

            if job.started_at is not None and job.ended_at is not None:
                duration = max(0.0, (job.ended_at - job.started_at).total_seconds())
            else:
                duration = max(0.0, wall_seconds)

            self._metrics.record_job(queue.name, outcome, duration)
        except Exception as e:  # never take the worker down over a metric write
            print(f"could not record metrics for job {getattr(job, 'id', '?')}: {e}")


class FitWorker(JobMetrics, HeartbeatFile, Rejoin, Worker):
    pass


class WindowsWorker(JobMetrics, HeartbeatFile, Rejoin, SimpleWorker):
    death_penalty_class = TimerDeathPenalty


def queues(settings: Settings, conn) -> list[Queue]:
    """The queues to work, highest priority first.

    RQ checks them in this order for every job it takes, so a run a visitor
    asked for always starts before a waiting head-start run. A head-start
    already running is not interrupted; it stops at its next step only if
    its own visitor picks another size.
    """
    return [
        Queue(settings.queue_name, connection=conn),
        Queue(settings.prepare_queue_name, connection=conn),
    ]


def killed_handler(settings: Settings, conn):
    """Report a run whose process was killed, at once.

    A run killed by a signal (the operating system ending it for using too
    much memory, in practice) never gets to write its own error, and the page
    would wait until the sweeper noticed the silence, five minutes or more.
    RQ calls this in the worker as soon as the run's process dies. The write
    goes through store.run_write, so it only lands if that run is still the
    job's current one.
    """

    def handle(job, retpid, ret_val, rusage) -> None:
        if not job.func_name.endswith("run_compress") or not job.args:
            return
        job_id, run_id = job.args[0], job.kwargs.get("run_id", "")
        message = store.KILLED_MESSAGE
        try:
            store.run_write(
                conn, job_id, run_id,
                {"status": "error", "error": message},
                {"stage": "error", "message": message},
                pending_ttl=settings.pending_ttl_seconds,
                complete_ttl=settings.ttl_seconds,
            )
        except store.Superseded:
            pass
        except Exception as e:  # never take the worker down over a report
            print(f"could not report killed run for job {job_id}: {e}")

    return handle


def main() -> int:
    settings = Settings.from_env()
    conn = store.connect(settings.redis_url)
    worker_cls = WindowsWorker if sys.platform == "win32" else FitWorker
    work = queues(settings, conn)
    worker_metrics = metrics_mod.WorkerMetrics(queue_names=[q.name for q in work])
    metrics_mod.start_metrics_server(settings.metrics_port, worker_metrics.registry)
    names = ", ".join(q.name for q in work)
    print(f"fitpdf worker listening on queues {names} ({settings.redis_url})")
    worker_cls(
        work,
        connection=conn,
        worker_ttl=WORKER_TTL,
        work_horse_killed_handler=killed_handler(settings, conn),
        metrics=worker_metrics,
    ).work()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
