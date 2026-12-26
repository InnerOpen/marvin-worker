"""The runner: a standing worker that registers what it can do and takes the jobs it can do, itself.

Point a container at Marvin with a token and it announces itself (its machine, the kinds it has with each kind's contract, what it
needs, whether it is idle or busy), then claims queued jobs of those kinds and runs them. No dispatcher is needed, and nothing has to
reach in: it only calls out. Add another container for another capability. What it can do comes from the modules the image loads
(WORKER_JOB_MODULES), or a subset of them (WORKER_KINDS).

Environment: MARVIN_API_URL, MARVIN_USER_TOKEN, WORKER_JOB_MODULES, WORKER_NAME (default: the machine's name), WORKER_KINDS
(optional: only advertise and take these), WORKER_POLL_SECONDS (5), plus WORKER_BACKEND / WORKER_SINKS (see backend.py).

WORKER_NAME must be unique among the workers of one workspace, and must stay the same across restarts. A job is claimed under that name, so
at start-up a runner puts back in the queue every job still `claimed` under its own name (left by a crash or a restart before the job began)
and takes it, or another worker takes it, again. Two runners that share a name would put back each other's fresh claims, and a job could run
twice. The default is the machine's name, which a recreated container does not keep: set WORKER_NAME where restarts should recover.
"""

import os
import socket
import threading
import time
import traceback
from collections.abc import Callable
from datetime import UTC, datetime

from . import jobs, log, machine
from .backend import Backend, load_backend
from .serve import run_job

HEARTBEAT_SECONDS = 60


class Runner:
    def __init__(
        self, backend: Backend, creds: tuple[str, str], *, name: str, only: list[str] | None = None, run: Callable = run_job, now: Callable = lambda: datetime.now(UTC)
    ):
        self.backend, self.creds, self.name, self.run, self.now = backend, creds, name, run, now
        self.contracts = jobs.describe_kinds(only)
        self.kinds = [c["kind"] for c in self.contracts]
        self.tags = sorted({need for c in self.contracts for need in c["needs"]})
        self.started_at, self.jobs_done, self._beat = now().isoformat(), 0, None
        self._wake = threading.Event()  # wakes the heartbeat before its minute is up: a job entered or left a `jobs.phase`, or ended

    def worker(self, status: str, current: str | None = None) -> dict:
        if status == "busy" and (doing := jobs.current_phase()):
            status = f"busy: {doing}"  # "busy: downloading model": Settings -> Workers prints the status as it is
        return {
            "role": "runner", "host": self.name, "status": status, "current_job": current or "", "kinds": self.contracts,
            "tags": ", ".join(self.tags), "last_seen": self.now().isoformat(), "started_at": self.started_at, "jobs_done": self.jobs_done,
            "machine": machine.snapshot(), **jobs.identity(),
        }  # fmt: skip

    def announce(self, status: str = "idle", current: str | None = None, *, force: bool = False) -> None:
        """Say so, at most once a minute (or at once when `force`, as when a job starts or ends). Never fatal."""
        now = self.now()
        if not force and self._beat is not None and (now - self._beat).total_seconds() < HEARTBEAT_SECONDS:
            return
        self._beat = now
        try:
            self.backend.announce(self.worker(status, current))
        except Exception:  # noqa: BLE001 — Marvin unreachable for a moment must not stop the worker
            traceback.print_exc()

    def _beat_while_busy(self, job: str, done: threading.Event) -> None:
        """Say "busy" every HEARTBEAT_SECONDS until the job is over (never fatal: `announce` swallows a Marvin that is unreachable for a moment),
        and at once when the job says it is in a new `jobs.phase` ("downloading model"). This runs in its own thread, so a job stuck in a
        long download on the main thread does not stop it."""
        while True:
            self._wake.wait(HEARTBEAT_SECONDS)
            if done.is_set():
                return
            self._wake.clear()
            self.announce("busy", job, force=True)

    def step(self) -> bool:
        """One pass: announce if due, take a job if there is one and run it. True if a job ran."""
        self.announce()
        try:
            job = self.backend.next_job(self.kinds, self.name)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            return False
        if job is None:
            return False
        log.say(f"{job['job']}: claimed ({job['kind']}) by {self.name}")
        self.announce("busy", job["job"], force=True)
        done = threading.Event()
        self._wake.clear()
        jobs.on_phase = self._wake.set
        beat = threading.Thread(target=self._beat_while_busy, args=(job["job"], done), name="heartbeat", daemon=True)
        beat.start()  # a job can run for many minutes: Marvin shows a worker that is silent for three minutes as offline, so it keeps saying "busy"
        put_back = False
        try:
            self.run(job, self.creds, report=lambda changes: self.backend.report(job, changes))
        except Exception as e:
            # `run` writes every outcome itself, so one that raises did not manage to (Marvin was out of reach). Had the job not yet
            # started, it is still `claimed` and nothing else would ever pick it up: put it back and carry on. One that started is as before.
            if not self.backend.release(job, self.name, f"{self.name} could not start it ({type(e).__name__}: {e})"):
                raise
            traceback.print_exc()
            put_back = True
        finally:
            jobs.on_phase = None
            done.set()
            self._wake.set()
            beat.join(timeout=5)
        if put_back:
            self.announce("idle", force=True)
            return False
        self.jobs_done += 1
        self.announce("idle", force=True)
        return True

    def requeue_own(self) -> bool:
        """At start-up, before polling: put back in the queue every job still `claimed` under this runner's name (a crash or a restart
        between the claim and the start leaves one: nothing else would ever look at it), and say each one's id. A job that had started
        (`running`) is not touched. Never fatal: False if Marvin could not be asked, so the caller can ask again."""
        try:
            for slug in self.backend.release_all(self.name):
                log.say(f"{slug}: was still claimed by {self.name} from before this start; put back in the queue")
        except Exception as e:  # noqa: BLE001 — Marvin unreachable at start-up must not stop the runner
            log.say(f"could not look for jobs left claimed by {self.name} ({type(e).__name__}: {e}); will look again")
            return False
        return True


def main() -> int:
    try:
        creds = (os.environ["MARVIN_API_URL"].rstrip("/"), os.environ.get("MARVIN_USER_TOKEN") or os.environ["MARVIN_TOKEN"])
    except KeyError as e:
        print(f"error: {e.args[0]} is not set", flush=True)
        return 2
    try:
        kinds = jobs.load_kinds()
    except jobs.KindsError as e:
        print(f"error: {e}", flush=True)
        return 2
    only = [k.strip() for k in os.environ.get("WORKER_KINDS", "").split(",") if k.strip()] or None
    if not jobs.describe_kinds(only):
        print(f"error: {jobs.NO_KINDS}", flush=True)
        if kinds and only:
            print(f"note: {len(kinds)} kind(s) are loaded ({', '.join(kinds)}) but WORKER_KINDS names none of them.", flush=True)
        return 2
    runner = Runner(load_backend(creds), creds, name=os.environ.get("WORKER_NAME") or socket.gethostname(), only=only)
    poll = float(os.environ.get("WORKER_POLL_SECONDS", "5"))
    print(f"runner {runner.name} offers {', '.join(runner.kinds)} ({len(kinds)} loaded); polling Marvin every {poll:g} s", flush=True)
    swept = runner.requeue_own()  # a restarted container must not strand its own work
    while True:
        swept = swept or runner.requeue_own()
        if not runner.step():
            time.sleep(poll)
