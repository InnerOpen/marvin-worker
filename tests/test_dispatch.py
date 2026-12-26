"""The dispatcher: which queued jobs it starts, how each mode starts a worker, and what it tells that worker."""

import json
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from marvin_worker import backend as backends
from marvin_worker import dispatch, jobs, marvin_api, runner, serve

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)


class FakeMarvin(BaseHTTPRequestHandler):
    """Records in memory; /entries/query filters on entry_type and data like Marvin's; PATCH merges."""

    rows: list = []
    refuse = None  # a test's own rule: (method, path, payload) -> an HTTP status to answer with instead, or None to answer as usual

    def _json(self, status, body):
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_GET(self):  # noqa: N802
        if self.path == "/api/platform/entry-types":
            return self._json(200, [{"slug": "worker", "id": "type-worker"}])
        self._json(200, FakeMarvin.rows)

    def do_POST(self):  # noqa: N802
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if FakeMarvin.refuse and (status := FakeMarvin.refuse("POST", self.path, payload)):
            return self._json(status, {"error": "refused"})
        if self.path == "/api/platform/entries":  # create
            row = {"id": f"id-{payload['slug']}", "slug": payload["slug"], "entryType": "worker", "dataJson": payload["dataJson"]}
            FakeMarvin.rows.append(row)
            return self._json(201, row)
        spec = payload["spec"]
        if "entries" in spec:  # one record by slug
            hits = [r for r in FakeMarvin.rows if r["slug"] == spec["entries"]]
            return self._json(200, {"entries": hits, "total": len(hits)})
        hits = [
            r for r in FakeMarvin.rows
            if r["entryType"] == spec["entry_type"] and all((r["dataJson"] or {}).get(k) == v for k, v in (spec.get("data") or {}).items())
        ]  # fmt: skip
        self._json(200, {"entries": hits, "total": len(hits)})

    def do_PATCH(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if FakeMarvin.refuse and (status := FakeMarvin.refuse("PATCH", self.path, body)):
            return self._json(status, {"error": "refused"})
        row = next(r for r in FakeMarvin.rows if f"/{r['id']}" in self.path)
        row["dataJson"] = body["dataJson"]
        self._json(200, row)

    def log_message(self, *args):
        pass


def _job(slug, status="queued", kind="audio-cut", **data):
    return {"id": f"id-{slug}", "slug": slug, "entryType": "job", "dataJson": {"kind": kind, "args": {"story": "s"}, "status": status, **data}}


def _kind(kind="audio-cut", **data):
    return {"id": f"id-kind-{kind}", "slug": f"kind-{kind}", "entryType": "job-kind", "dataJson": {"kind": kind, "mode": "local", **data}}


@pytest.fixture
def marvin():
    FakeMarvin.rows, FakeMarvin.refuse = [], None
    server = HTTPServer(("127.0.0.1", 0), FakeMarvin)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield (f"http://127.0.0.1:{server.server_port}", "pinned-token")
    server.shutdown()


def _data(slug):
    return next(r for r in FakeMarvin.rows if r["slug"] == slug)["dataJson"]


def _dispatcher(creds, started, **kw):
    return dispatch.Dispatcher(creds, launchers={"local": lambda job, kind, c: started.append((job, kind, c))}, reapers={}, now=lambda: NOW, claim_settle=0, **kw)


def test_a_queued_job_is_claimed_and_started_with_marvins_address_and_the_token(marvin):
    FakeMarvin.rows = [_kind(), _job("job-1")]
    started = []

    assert _dispatcher(marvin, started).tick() == 1

    (job, kind, creds), = started
    assert job == {"kind": "audio-cut", "job": "job-1", "args": {"story": "s"}} and creds == marvin  # the worker is told where Marvin is, and how to sign in
    assert _data("job-1")["status"] == "claimed" and _data("job-1")["attempts"] == 1 and _data("job-1")["claimed_at"] == NOW.isoformat()


def test_a_job_whose_kind_nobody_registered_fails_with_the_reason(marvin):
    FakeMarvin.rows = [_job("job-1", kind="mystery")]
    started = []

    _dispatcher(marvin, started).tick()

    assert started == [] and _data("job-1")["status"] == "failed" and "mystery" in _data("job-1")["log"]


def test_only_as_many_jobs_start_as_there_are_free_places(marvin):
    FakeMarvin.rows = [_kind(), _job("a", status="running", claimed_at=NOW.isoformat()), _job("b"), _job("c")]
    started = []

    assert _dispatcher(marvin, started, max_parallel=2).tick() == 1  # one running, so one more

    assert [j["job"] for j, _, _ in started] == ["b"] and _data("c")["status"] == "queued"  # c waits its turn


def test_a_job_with_no_outcome_past_its_time_is_failed_so_a_dead_worker_does_not_hold_a_place(marvin):
    long_ago = (NOW - timedelta(seconds=30 + dispatch.GRACE_SECONDS + 1)).isoformat()
    FakeMarvin.rows = [_kind(timeout_seconds=30), _job("stale", status="running", claimed_at=long_ago), _job("fresh", status="running", claimed_at=NOW.isoformat())]

    _dispatcher(marvin, []).tick()

    assert _data("stale")["status"] == "failed" and "No outcome" in _data("stale")["log"] and _data("fresh")["status"] == "running"


def test_a_worker_that_will_not_start_fails_the_job_instead_of_leaving_it_claimed(marvin):
    FakeMarvin.rows = [_kind(), _job("job-1")]

    def refuse(job, kind, creds):
        raise dispatch.LaunchError("no image")

    dispatch.Dispatcher(marvin, launchers={"local": refuse}, reapers={}, now=lambda: NOW, claim_settle=0).tick()

    assert _data("job-1")["status"] == "failed" and _data("job-1")["log"] == "no image"


def test_docker_gets_the_address_and_the_token_by_name_not_in_the_command(monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen["cmd"], seen["env"] = cmd, kw["env"]
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(dispatch.subprocess, "run", run)

    dispatch.start_docker({"kind": "audio-cut", "job": "Job 1", "args": {"story": "s"}}, {"image": "reg/media:1", "resources": {"cpu": "2", "memory": "1g"}}, ("https://marvin.example", "secret-token"))

    cmd = seen["cmd"]
    assert cmd[:3] == ["docker", "run", "-d"] and "--rm" not in cmd and "marvin-job=Job 1" in cmd and "reg/media:1" in cmd and "--cpus" in cmd and "--memory" in cmd
    assert "MARVIN_API_URL=https://marvin.example" in cmd and "MARVIN_USER_TOKEN" in cmd
    assert "secret-token" not in " ".join(cmd) and seen["env"]["MARVIN_USER_TOKEN"] == "secret-token"  # not in any process listing
    assert cmd[cmd.index("reg/media:1") + 1 :][:4] == ["python", "-m", "marvin_worker", "run"] and "mw-job-1" in cmd


def test_the_kubernetes_job_runs_once_with_a_deadline_and_the_token_from_a_secret():
    job = {"kind": "audio-cut", "job": "job-1", "args": {"story": "s"}}

    manifest = dispatch.job_manifest(job, {"image": "reg/media:1", "timeout_seconds": 900, "resources": {"cpu": "1", "memory": "1Gi"}}, ("https://marvin.example", "tok"), secret="marvin-worker")

    spec = manifest["spec"]
    assert (spec["backoffLimit"], spec["activeDeadlineSeconds"], spec["template"]["spec"]["restartPolicy"]) == (0, 900, "Never")
    (container,) = spec["template"]["spec"]["containers"]
    assert container["command"] == ["python", "-m", "marvin_worker", "run", "--kind", "audio-cut", "--job", "job-1", "--args", '{"story": "s"}'] and "args" not in container
    env = {e["name"]: e for e in container["env"]}
    assert env["MARVIN_API_URL"]["value"] == "https://marvin.example"
    assert "value" not in env["MARVIN_USER_TOKEN"] and env["MARVIN_USER_TOKEN"]["valueFrom"]["secretKeyRef"] == {"name": "marvin-worker", "key": "MARVIN_USER_TOKEN"}
    assert "tok" not in json.dumps(manifest)  # the token is never written into the Job


def test_kubernetes_posts_the_job_to_the_namespace_and_reports_a_refusal(monkeypatch):
    seen = {}

    class Kube(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            seen["path"], seen["auth"] = self.path, self.headers["Authorization"]
            seen["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(403 if seen["path"].startswith("/apis/batch/v1/namespaces/locked/") else 201)
            self.end_headers()
            self.wfile.write(b'{"message": "forbidden"}')

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Kube)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    api = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("DISPATCH_KUBE_TOKEN", "sa-token")
    monkeypatch.setenv("DISPATCH_NAMESPACE", "media")
    job = {"kind": "audio-cut", "job": "job-1", "args": {}}
    try:
        dispatch.start_kubernetes(job, {"image": "reg/media:1"}, ("https://marvin.example", "t"), api=api)
        assert seen["path"] == "/apis/batch/v1/namespaces/media/jobs" and seen["auth"] == "Bearer sa-token" and seen["body"]["kind"] == "Job"

        monkeypatch.setenv("DISPATCH_NAMESPACE", "locked")
        with pytest.raises(dispatch.LaunchError, match="403"):
            dispatch.start_kubernetes(job, {"image": "reg/media:1"}, ("https://marvin.example", "t"), api=api)
    finally:
        server.shutdown()


def test_http_mode_posts_the_job_to_the_standing_worker(monkeypatch):
    seen = {}

    class Worker(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            seen["path"], seen["auth"] = self.path, self.headers["Authorization"]
            seen["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(202)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Worker)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("DISPATCH_WORKER_TOKEN", "w-secret")
    try:
        dispatch.start_http({"kind": "audio-cut", "job": "job-1", "args": {"a": 1}}, {"url": f"http://127.0.0.1:{server.server_port}/"}, ("u", "t"))
        assert seen == {"path": "/jobs", "auth": "Bearer w-secret", "body": {"kind": "audio-cut", "job": "job-1", "args": {"a": 1}}}
        with pytest.raises(dispatch.LaunchError, match="no worker URL"):
            dispatch.start_http({"kind": "k", "job": "j", "args": {}}, {}, ("u", "t"))
    finally:
        server.shutdown()


class _Docker:
    """Stands in for the docker CLI: `ps` lists exited worker containers, `inspect` gives an exit code, `logs` some output."""

    def __init__(self, containers, code="2", logs="error: WORKER_TOKEN is not set"):
        self.containers, self.code, self.logs, self.calls = containers, code, logs, []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd[1])
        if cmd[1] == "inspect":  # the exit code, or a container's job label, by which field is asked for
            name = cmd[-1]
            out = (self.code if "ExitCode" in cmd[3] else dict(self.containers).get(name, "")) + "\n"
        else:
            out = {"ps": "".join(f"{n}\n" for n, _ in self.containers), "logs": self.logs}.get(cmd[1], "")
        return subprocess.CompletedProcess(cmd, 0, out, "")


def test_a_worker_container_that_died_before_reporting_fails_its_job_with_what_it_said_and_is_cleaned_up(marvin, monkeypatch):
    FakeMarvin.rows = [_job("job-1", status="claimed")]
    docker = _Docker([("mw-job-1", "job-1")])
    monkeypatch.setattr(dispatch.subprocess, "run", docker)

    assert dispatch.reap_docker(marvin) == 1

    assert _data("job-1")["status"] == "failed" and "code 2" in _data("job-1")["log"] and "WORKER_TOKEN is not set" in _data("job-1")["log"]
    assert docker.calls[-1] == "rm"  # the container is removed once read


def test_a_container_that_finished_after_reporting_is_only_cleaned_up_not_failed(marvin, monkeypatch):
    FakeMarvin.rows = [_job("job-1", status="done")]
    docker = _Docker([("mw-job-1", "job-1")], code="0")
    monkeypatch.setattr(dispatch.subprocess, "run", docker)

    assert dispatch.reap_docker(marvin) == 1

    assert _data("job-1")["status"] == "done" and docker.calls[-1] == "rm"


def test_what_a_finished_container_printed_is_kept_on_its_job_after_the_jobs_own_log(marvin, monkeypatch):
    FakeMarvin.rows = [_job("job-1", status="failed", log="JobError: story has no lines")]
    monkeypatch.setattr(dispatch.subprocess, "run", _Docker([("mw-job-1", "job-1")], code="0", logs="pulling beats\ncutting 27 lines"))

    dispatch.reap_docker(marvin)

    kept = _data("job-1")["log"]
    assert kept.startswith("JobError: story has no lines") and dispatch.OUTPUT_MARK in kept and kept.endswith("cutting 27 lines")


def test_a_job_whose_container_output_is_already_kept_or_empty_is_left_alone(marvin, monkeypatch):
    FakeMarvin.rows = [_job("job-1", status="done", log=f"ok\n\n{dispatch.OUTPUT_MARK}\nearlier"), _job("job-2", status="done", log="ok")]
    monkeypatch.setattr(dispatch.subprocess, "run", _Docker([("mw-job-1", "job-1"), ("mw-job-2", "job-2")], code="0", logs=""))

    dispatch.reap_docker(marvin)

    assert _data("job-1")["log"].endswith("earlier") and _data("job-2")["log"] == "ok"


def test_the_dispatcher_reaps_for_the_modes_in_use_before_it_starts_anything(marvin):
    FakeMarvin.rows = [_kind(mode="docker")]
    reaped = []

    dispatch.Dispatcher(marvin, launchers={}, reapers={"docker": lambda creds: reaped.append(creds)}, now=lambda: NOW, claim_settle=0).tick()

    assert reaped == [marvin]


def test_a_kind_this_dispatcher_cannot_start_is_left_queued_for_another_one(marvin):
    """A dispatcher in a pod has no Docker: a docker-mode job is not its to fail or claim, and a kubernetes-mode job in the same pass still starts."""
    FakeMarvin.rows = [_kind(kind="a", mode="docker"), _kind(kind="b", mode="kubernetes"), _job("job-a", kind="a"), _job("job-b", kind="b")]
    started = []
    launchers = {"docker": lambda job, kind, c: started.append(job["job"]), "kubernetes": lambda job, kind, c: started.append(job["job"])}

    dispatcher = dispatch.Dispatcher(marvin, launchers=launchers, reapers={}, now=lambda: NOW, claim_settle=0, modes={"kubernetes"})

    assert dispatcher.tick() == 1
    assert started == ["job-b"]
    assert _data("job-a")["status"] == "queued"  # untouched: not claimed, not failed


def test_a_cleanup_that_cannot_run_does_not_stop_jobs_from_starting(marvin, capsys):
    FakeMarvin.rows = [_kind(mode="docker"), _job("job-1")]
    started = []

    def reaper(creds):
        raise FileNotFoundError("docker")

    dispatcher = dispatch.Dispatcher(marvin, launchers={"docker": lambda job, kind, c: started.append(job["job"])}, reapers={"docker": reaper}, now=lambda: NOW, claim_settle=0)

    assert dispatcher.tick() == 1 and started == ["job-1"]
    dispatcher.tick()
    assert capsys.readouterr().out.count("cleaning up docker workers failed") == 1  # said once, not every pass


def test_the_modes_a_machine_can_start_follow_what_it_has(monkeypatch, tmp_path):
    monkeypatch.delenv("DISPATCH_KUBE_TOKEN", raising=False)
    monkeypatch.setattr(dispatch, "KUBE_DIR", tmp_path)  # no service-account token here
    monkeypatch.setattr(dispatch.shutil, "which", lambda name: None)
    assert dispatch.available_modes() == {"local", "http"}

    monkeypatch.setattr(dispatch.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert dispatch.available_modes() == {"local", "http", "docker"}

    (tmp_path / "token").write_text("t")  # in a pod
    assert dispatch.available_modes() == {"local", "http", "docker", "kubernetes"}


def test_the_heartbeat_offers_only_the_kinds_this_dispatcher_can_start(marvin):
    FakeMarvin.rows = [_kind(kind="a", mode="docker"), _kind(kind="b", mode="kubernetes")]
    dispatch.Dispatcher(marvin, launchers={"docker": lambda *a: None, "kubernetes": lambda *a: None}, reapers={}, now=lambda: NOW, claim_settle=0, modes={"kubernetes"}).tick()
    beat = next(r for r in FakeMarvin.rows if r["slug"].startswith("worker-dispatcher-"))["dataJson"]
    assert beat["modes"] == "kubernetes" and [k["kind"] for k in beat["kinds"]] == ["b"]


def test_the_dispatcher_reports_in_once_a_minute_with_what_it_has_done(marvin):
    FakeMarvin.rows = [_kind(), _job("job-1")]
    clock = [NOW]
    dispatcher = dispatch.Dispatcher(marvin, launchers={"local": lambda job, kind, c: None}, reapers={}, now=lambda: clock[0], claim_settle=0)

    dispatcher.tick()
    beat = next(r for r in FakeMarvin.rows if r["slug"].startswith("worker-dispatcher-"))
    assert beat["dataJson"]["last_seen"] == NOW.isoformat() and beat["dataJson"]["modes"] == "local" and beat["dataJson"]["role"] == "dispatcher"

    clock[0] = NOW + timedelta(seconds=20)
    FakeMarvin.rows.append(_job("job-2"))
    dispatcher.tick()
    assert beat["dataJson"]["last_seen"] == NOW.isoformat()  # not yet a minute: no second write

    clock[0] = NOW + timedelta(seconds=75)
    dispatcher.tick()
    assert beat["dataJson"]["last_seen"] == clock[0].isoformat() and beat["dataJson"]["jobs_started"] == 2  # both jobs counted
    assert len([r for r in FakeMarvin.rows if r["slug"].startswith("worker-dispatcher-")]) == 1  # one record, updated in place


# ── runner, contracts and the backend seam ────────────────────────────────────


@pytest.fixture
def audio_cut():
    @jobs.job_kind("audio-cut-t", description="Stitch a story's lines", inputs={"story": "string", "source": {"type": "asset", "accepts": ["audio/*"], "required": False}, "size": "integer?"}, produces=["audio/mpeg"], needs=["ffmpeg"])
    def audio_cut(job, ctx):
        return {"log": f"cut {job['args']['story']}", "result": {"seconds": 3}}

    yield audio_cut
    jobs.HANDLERS.pop("audio-cut-t", None)
    jobs.META.pop("audio-cut-t", None)


def test_a_kind_declares_what_it_takes_gives_and_needs_and_the_worker_can_describe_it(audio_cut):
    (contract,) = jobs.describe_kinds(["audio-cut-t"])

    assert contract["description"] == "Stitch a story's lines" and contract["produces"] == ["audio/mpeg"] and contract["needs"] == ["ffmpeg"]
    assert contract["inputs"]["story"] == {"type": "string", "required": True}
    assert contract["inputs"]["size"]["required"] is False and contract["inputs"]["source"]["accepts"] == ["audio/*"]
    assert jobs.describe_kinds(["nothing-like-it"]) == []


def test_arguments_that_do_not_fit_the_contract_are_refused_with_every_problem_in_plain_words(audio_cut):
    with pytest.raises(jobs.JobError) as e:
        jobs.check_args("audio-cut-t", {"size": "big"})
    assert "“story” is needed" in str(e.value) and "“size” should be a integer" in str(e.value)
    jobs.check_args("audio-cut-t", {"story": "the-last-onion", "extra": "kept for the kind"})  # extras are the kind's own business
    jobs.check_args("not-registered", {})  # a kind with no contract takes anything


def test_a_file_of_the_wrong_kind_is_refused_before_anything_runs(audio_cut, marvin, monkeypatch):
    monkeypatch.setattr(marvin_api, "asset", lambda creds, ref: {"mimeType": "application/pdf" if ref == "report" else "audio/mpeg"})

    jobs.check_args("audio-cut-t", {"story": "s", "source": "take-1"}, marvin)  # audio: fine
    with pytest.raises(jobs.JobError, match="“source” is application/pdf, but audio-cut-t takes audio/\\*"):
        jobs.check_args("audio-cut-t", {"story": "s", "source": "report"}, marvin)


def test_a_job_that_fails_its_contract_fails_on_its_record_and_runs_nothing(audio_cut, marvin):
    FakeMarvin.rows = [_job("job-1", status="claimed", kind="audio-cut-t")]
    FakeMarvin.rows[0]["dataJson"]["args"] = {}

    assert serve.run_job({"kind": "audio-cut-t", "job": "job-1", "args": {}}, marvin) is False

    assert _data("job-1")["status"] == "failed" and "“story” is needed" in _data("job-1")["log"]


def test_a_runner_announces_what_it_can_do_then_takes_a_queued_job_of_that_kind_and_reports_the_outcome(audio_cut, marvin):
    FakeMarvin.rows = [_job("other", kind="something-else"), _job("job-1", kind="audio-cut-t")]
    FakeMarvin.rows[1]["dataJson"]["args"] = {"story": "the-last-onion"}
    clock = [NOW]
    r = runner.Runner(backends.MarvinBackend(marvin, settle=0), marvin, name="box-1", only=["audio-cut-t"], now=lambda: clock[0])

    assert r.step() is True  # took job-1, left the one it can't do

    beat = next(x for x in FakeMarvin.rows if x["slug"] == "worker-runner-box-1")["dataJson"]
    assert beat["role"] == "runner" and beat["status"] == "idle" and beat["jobs_done"] == 1 and beat["tags"] == "ffmpeg"
    assert [k["kind"] for k in beat["kinds"]] == ["audio-cut-t"] and beat["kinds"][0]["inputs"]["story"]["required"] is True  # the contract is advertised
    assert _data("job-1")["status"] == "done" and _data("job-1")["claimed_by"] == "box-1" and _data("job-1")["result"] == {"seconds": 3}
    assert _data("other")["status"] == "queued"  # not its kind: left for a worker that has it
    assert r.step() is False  # nothing left it can do


def test_only_one_of_two_workers_reaching_for_a_job_keeps_it(marvin):
    FakeMarvin.rows = [_job("job-1", kind="k")]

    first = marvin_api.claim(marvin, "job-1", "box-1", NOW.isoformat(), settle=0)
    second = marvin_api.claim(marvin, "job-1", "box-2", NOW.isoformat(), settle=0)  # it is not queued any more

    assert (first, second) == (True, False) and _data("job-1")["claimed_by"] == "box-1" and _data("job-1")["attempts"] == 1


def test_a_worker_that_lost_the_race_to_a_later_write_backs_off(marvin, monkeypatch):
    FakeMarvin.rows = [_job("job-1", kind="k")]
    real = marvin_api.update_entry

    def rival_writes_after_us(creds, slug, changes):
        real(creds, slug, changes)
        real(creds, slug, {"claimed_by": "box-2"})  # the other worker's write lands right after ours

    monkeypatch.setattr(marvin_api, "update_entry", rival_writes_after_us)

    assert marvin_api.claim(marvin, "job-1", "box-1", NOW.isoformat(), settle=0) is False


def test_a_runner_can_offer_just_some_of_its_kinds(audio_cut):
    @jobs.job_kind("second-t")
    def second(job, ctx):
        return {}

    try:
        r = runner.Runner(backends.MarvinBackend(("u", "t")), ("u", "t"), name="b", only=["second-t"])
        assert r.kinds == ["second-t"] and r.tags == []
    finally:
        jobs.HANDLERS.pop("second-t", None)
        jobs.META.pop("second-t", None)


def test_the_heartbeat_goes_to_the_sinks_too_and_a_dead_sink_stops_nothing(marvin):
    received = []

    class Sink(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))) | {"auth": self.headers["Authorization"]})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Sink)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        fan = backends.Fanout(backends.MarvinBackend(marvin, settle=0), [backends.HttpSink([f"http://127.0.0.1:{server.server_port}", "http://127.0.0.1:9"], "Bearer s")])
        fan.announce({"role": "runner", "host": "box-1", "status": "idle", "kinds": []})
    finally:
        server.shutdown()

    assert received[0]["event"] == "announce" and received[0]["worker"]["host"] == "box-1" and received[0]["auth"] == "Bearer s"
    assert any(x["slug"] == "worker-runner-box-1" for x in FakeMarvin.rows)  # and Marvin's own record, the primary


def test_a_queue_backend_is_named_by_module_and_loaded_the_same_way_as_a_job_kind(tmp_path, monkeypatch):
    (tmp_path / "fake_queue.py").write_text("from marvin_worker.backend import Backend\n\nclass Q(Backend):\n    def __init__(self, creds):\n        self.creds = creds\n\ndef make_backend(creds):\n    return Q(creds)\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("WORKER_BACKEND", "fake_queue")
    monkeypatch.delenv("WORKER_SINKS", raising=False)

    assert type(backends.load_backend(("u", "t"))).__name__ == "Q"


def test_the_container_command_is_docker_unless_podman_is_asked_for(monkeypatch):
    monkeypatch.delenv("WORKER_CONTAINER_CLI", raising=False)
    assert dispatch.container_cli() == "docker"
    monkeypatch.setenv("WORKER_CONTAINER_CLI", "podman")
    assert dispatch.container_cli() == "podman"


def test_a_worker_names_the_image_it_runs_in_its_heartbeat(monkeypatch, audio_cut, marvin):
    from marvin_worker import jobs as jobs_module

    for env, value in (("WORKER_IMAGE", "studio-worker"), ("WORKER_VERSION", "v35"), ("WORKER_REVISION", "abc1234")):
        monkeypatch.setenv(env, value)
    assert jobs_module.identity() == {"image": "studio-worker", "version": "v35", "revision": "abc1234"}
    FakeMarvin.rows = []
    r = runner.Runner(backends.MarvinBackend(marvin, settle=0), marvin, name="box-2", only=["audio-cut-t"], now=lambda: NOW)
    r.announce(force=True)
    beat = next(x for x in FakeMarvin.rows if x["slug"] == "worker-runner-box-2")["dataJson"]
    assert (beat["image"], beat["version"], beat["revision"]) == ("studio-worker", "v35", "abc1234")


def test_a_runner_and_a_dispatcher_each_say_what_machine_they_run_on(monkeypatch, audio_cut, marvin):
    monkeypatch.setenv("WORKER_MACHINE", "gpu-box")
    FakeMarvin.rows = []
    r = runner.Runner(backends.MarvinBackend(marvin, settle=0), marvin, name="box-3", only=["audio-cut-t"], now=lambda: NOW)
    r.announce(force=True)
    _dispatcher(marvin, []).heartbeat({})
    for slug in ("worker-runner-box-3", next(x["slug"] for x in FakeMarvin.rows if x["slug"].startswith("worker-dispatcher-"))):
        beat = _data(slug)
        assert beat["machine"]["hostname"] == "gpu-box" and beat["machine"]["python"] and "cpus" in beat["machine"], slug


def test_a_runner_whose_record_is_moved_to_the_trash_gets_it_back_on_its_next_beat(audio_cut, trash_marvin):
    creds = ("https://marvin.example", "tok")
    clock = [NOW]
    r = runner.Runner(backends.MarvinBackend(creds, settle=0), creds, name="box-4", only=["audio-cut-t"], now=lambda: clock[0])
    r.announce()
    trash_marvin.trash()  # Remove, on Settings -> Workers
    for minute in (1, 2, 3):
        clock[0] = NOW + timedelta(minutes=minute)
        r.announce()
    assert trash_marvin.slugs() == ["worker-runner-box-4"] and trash_marvin.live()[0]["dataJson"]["last_seen"] == clock[0].isoformat()


def test_a_dispatcher_whose_record_is_moved_to_the_trash_makes_at_most_one_more_whatever_happens(trash_marvin):
    creds = ("https://marvin.example", "tok")
    trash_marvin.refuse = lambda method, path, body: 500 if path.endswith("/restore") else None  # the worst case: it cannot be restored
    clock = [NOW]
    d = dispatch.Dispatcher(creds, launchers={}, reapers={}, now=lambda: clock[0], claim_settle=0, modes=set())
    d.heartbeat({})
    trash_marvin.trash()
    for minute in (1, 2, 3, 4):
        clock[0] = NOW + timedelta(minutes=minute)
        d.heartbeat({})
    assert len(trash_marvin.rows) == 2 and trash_marvin.live()[0]["dataJson"]["last_seen"] == clock[0].isoformat()  # never one for every beat


def test_a_worker_that_was_told_nothing_says_nothing_about_its_image(monkeypatch):
    from marvin_worker import jobs as jobs_module

    for env in ("WORKER_IMAGE", "WORKER_VERSION", "WORKER_REVISION"):
        monkeypatch.delenv(env, raising=False)
    assert jobs_module.identity() == {}
    monkeypatch.setenv("WORKER_VERSION", "  ")
    assert jobs_module.identity() == {}  # blank is nothing


def test_the_dispatcher_names_its_image_too(monkeypatch, marvin):
    monkeypatch.setenv("WORKER_IMAGE", "studio-worker")
    monkeypatch.setenv("WORKER_VERSION", "v35")
    FakeMarvin.rows = [_kind()]
    dispatch.Dispatcher(marvin, launchers={"local": lambda *a: None}, reapers={}, now=lambda: NOW, claim_settle=0).tick()
    beat = next(r for r in FakeMarvin.rows if r["slug"].startswith("worker-dispatcher-"))["dataJson"]
    assert beat["image"] == "studio-worker" and beat["version"] == "v35"


def test_a_runner_keeps_saying_busy_while_a_long_job_runs_so_marvin_does_not_show_it_offline(monkeypatch):
    import threading
    import time

    said: list[tuple[str, str]] = []

    class Backend:
        def __init__(self):
            self.queue = [{"job": "long-1", "kind": "k"}]

        def announce(self, worker):
            said.append((worker["status"], worker["current_job"]))

        def next_job(self, kinds, name):
            return self.queue.pop() if self.queue else None

        def report(self, job, changes):
            pass

    monkeypatch.setattr(jobs, "describe_kinds", lambda only=None: [{"kind": "k", "needs": []}])
    monkeypatch.setattr(runner, "HEARTBEAT_SECONDS", 0.05)
    r = runner.Runner(Backend(), None, name="box-1", run=lambda job, creds, report: time.sleep(0.4))

    assert r.step() is True

    busy = [s for s in said if s == ("busy", "long-1")]
    assert len(busy) >= 4, said  # once when it started, then again and again while the job ran
    assert said[-1][0] == "idle"  # and it says idle once, after the job
    assert not [t for t in threading.enumerate() if t.name == "heartbeat"]  # the beat stops with the job


def test_a_job_that_says_it_is_downloading_a_model_is_announced_as_such_at_once_and_back_to_busy_after(monkeypatch):
    """The model's first download happens inside a job, for minutes, on the main thread: the heartbeat thread keeps announcing meanwhile, says
    what the job is waiting on as soon as it says so (not a minute later), and says plain busy again afterwards."""
    import threading
    import time

    said: list[tuple[str, str]] = []
    waiting, may_go = threading.Event(), threading.Event()

    class Backend:
        def __init__(self):
            self.queue = [{"job": "long-1", "kind": "k"}]

        def announce(self, worker):
            said.append((worker["status"], worker["current_job"]))

        def next_job(self, kinds, name):
            return self.queue.pop() if self.queue else None

        def report(self, job, changes):
            pass

    def job(job, creds, report):
        with jobs.phase("downloading model"):
            waiting.set()
            may_go.wait(5)  # the download: the job's own thread is stuck here
        time.sleep(0.15)  # a beat or two of plain busy after it

    monkeypatch.setattr(jobs, "describe_kinds", lambda only=None: [{"kind": "k", "needs": []}])
    monkeypatch.setattr(runner, "HEARTBEAT_SECONDS", 0.05)
    r = runner.Runner(Backend(), None, name="box-1", run=job)
    stepper = threading.Thread(target=r.step)
    stepper.start()
    assert waiting.wait(5)
    time.sleep(0.3)  # several beats while it "downloads"
    may_go.set()
    stepper.join(5)

    assert ("busy: downloading model", "long-1") in said
    assert said.count(("busy: downloading model", "long-1")) >= 3, said  # the heartbeat kept saying so for as long as it lasted
    assert said[-1][0] == "idle" and ("busy", "long-1") in said[said.index(("busy: downloading model", "long-1")) :]
    assert jobs.current_phase() == "" and jobs.on_phase is None  # nothing is left behind


def test_the_change_of_phase_is_announced_at_once_not_at_the_next_minute(monkeypatch):
    import threading

    said: list[str] = []

    class Backend:
        def __init__(self):
            self.queue = [{"job": "long-1", "kind": "k"}]

        def announce(self, worker):
            said.append(worker["status"])

        def next_job(self, kinds, name):
            return self.queue.pop() if self.queue else None

        def report(self, job, changes):
            pass

    seen: list[list[str]] = []

    def job(job, creds, report):
        import time

        time.sleep(0.2)  # the first announce (job started) is long done
        before = len(said)
        with jobs.phase("loading model"):
            time.sleep(0.3)
            seen.append(said[before:])
        time.sleep(0.2)  # long enough for leaving the phase to be announced before the job ends

    monkeypatch.setattr(jobs, "describe_kinds", lambda only=None: [{"kind": "k", "needs": []}])
    assert runner.HEARTBEAT_SECONDS == 60  # the minute: nothing but the phase change can have made the announce below
    r = runner.Runner(Backend(), None, name="box-1", run=job)
    assert r.step() is True
    assert seen == [["busy: loading model"]]
    assert said[-2:] == ["busy", "idle"]  # leaving the phase is announced at once too, then the job's end


# ── a claim that goes wrong must not strand the job ───────────────────────────


def _refuse_reads_after_claim(slug, times, status=401, then=None):
    """Marvin's pool is saturated: once the claim has landed, the next `times` reads of that record are turned away (the token is fine).
    Triggered by what the record says, not by counting calls. `then` runs when a read is turned away (a rival's write landing, say)."""
    left = [times]

    def refuse(method, path, payload):
        if method == "POST" and path.endswith("/entries/query") and payload["spec"].get("entries") == slug and _data(slug).get("status") == "claimed" and left[0]:
            left[0] -= 1
            if then:
                then()
            return status

    FakeMarvin.refuse = refuse


def _also_refuse(method, status, when):
    """Add a rule to the one in force: answer `status` to this method's writes when `when(dataJson)` holds."""
    before = FakeMarvin.refuse
    FakeMarvin.refuse = lambda m, p, body: (before and before(m, p, body)) or (status if m == method and when(body["dataJson"]) else None)


def _runner(creds, name="box-1", **kw):
    return runner.Runner(backends.MarvinBackend(creds, settle=0), creds, name=name, only=["audio-cut-t"], now=lambda: NOW, **kw)


@pytest.mark.parametrize("status", [401, 500])
def test_a_claim_whose_reread_fails_puts_the_job_back_in_the_queue_and_says_why(marvin, status):
    FakeMarvin.rows = [_job("job-1", kind="k")]
    _refuse_reads_after_claim("job-1", 1, status)

    with pytest.raises(marvin_api.MarvinError, match=str(status)):  # the failure is still raised: the caller waits a poll before trying again
        marvin_api.claim(marvin, "job-1", "box-1", NOW.isoformat(), settle=0)

    assert _data("job-1")["status"] == "queued" and _data("job-1")["attempts"] == 0  # not claimed, and the claim that never ran is not counted
    assert "could not be confirmed" in _data("job-1")["log"] and str(status) in _data("job-1")["log"]  # the record says why it is back
    assert marvin_api.claim(marvin, "job-1", "box-2", NOW.isoformat(), settle=0) is True  # so anyone can take it


def test_a_claim_whose_reread_always_fails_leaves_it_claimed_and_says_so_plainly(marvin, capsys):
    FakeMarvin.rows = [_job("job-1", kind="k")]
    _refuse_reads_after_claim("job-1", 99)  # the release cannot read the record either

    with pytest.raises(marvin_api.MarvinError, match="401"):  # the claim's own failure, not the release's
        marvin_api.claim(marvin, "job-1", "box-1", NOW.isoformat(), settle=0)

    said = capsys.readouterr().out
    assert _data("job-1")["status"] == "claimed"
    assert "job-1: could not put it back in the queue" in said and "may still be claimed by box-1" in said and "401" in said


def test_a_release_whose_write_is_refused_says_so_plainly_too(marvin, capsys):
    FakeMarvin.rows = [_job("job-1", kind="k")]
    _refuse_reads_after_claim("job-1", 1)
    _also_refuse("PATCH", 500, lambda data: data["status"] == "queued")

    with pytest.raises(marvin_api.MarvinError, match="401"):
        marvin_api.claim(marvin, "job-1", "box-1", NOW.isoformat(), settle=0)

    assert _data("job-1")["status"] == "claimed" and "job-1: could not put it back in the queue" in capsys.readouterr().out


def test_a_release_leaves_alone_a_job_another_worker_has_taken(marvin):
    FakeMarvin.rows = [_job("job-1", kind="k")]
    _refuse_reads_after_claim("job-1", 1, then=lambda: _data("job-1").update(claimed_by="box-2"))  # a rival's write lands as ours is read back

    with pytest.raises(marvin_api.MarvinError):
        marvin_api.claim(marvin, "job-1", "box-1", NOW.isoformat(), settle=0)

    assert _data("job-1")["status"] == "claimed" and _data("job-1")["claimed_by"] == "box-2" and _data("job-1")["attempts"] == 1


def test_a_release_never_touches_a_job_that_moved_on(marvin):
    FakeMarvin.rows = [_job("a", status="running", claimed_by="box-1"), _job("b", status="queued"), _job("c", status="done", claimed_by="box-1")]

    assert [marvin_api.release(marvin, s, "box-1", "x") for s in "abc"] == [False, False, False]
    assert [_data(s)["status"] for s in "abc"] == ["running", "queued", "done"]


def test_a_runner_whose_claim_cannot_be_confirmed_carries_on_and_takes_the_job_next_pass(audio_cut, marvin):
    FakeMarvin.rows = [_job("job-1", kind="audio-cut-t")]
    _refuse_reads_after_claim("job-1", 1)
    r = _runner(marvin)

    assert r.step() is False  # no crash: the pass is lost, and nothing is left claimed
    assert _data("job-1")["status"] == "queued"
    assert r.step() is True and _data("job-1")["status"] == "done" and _data("job-1")["attempts"] == 1


def test_a_runner_that_cannot_reach_marvin_at_all_after_claiming_does_not_crash(audio_cut, marvin, capsys):
    FakeMarvin.rows = [_job("job-1", kind="audio-cut-t")]
    _refuse_reads_after_claim("job-1", 99)

    assert _runner(marvin).step() is False

    assert _data("job-1")["status"] == "claimed" and "could not put it back in the queue" in capsys.readouterr().out  # the restart below is what recovers it


def test_a_job_that_could_not_be_started_is_put_back_and_the_runner_carries_on(audio_cut, marvin):
    FakeMarvin.rows = [_job("job-1", kind="audio-cut-t")]
    refused = []

    def refuse(method, path, body):  # the first write of `running` only
        if method == "PATCH" and body["dataJson"]["status"] == "running" and not refused:
            refused.append(1)
            return 401

    FakeMarvin.refuse = refuse
    r = _runner(marvin)

    assert r.step() is False and _data("job-1")["status"] == "queued"  # run_job never got to start it
    assert r.step() is True and _data("job-1")["status"] == "done"


def test_a_run_that_raises_after_the_job_started_is_not_put_back(audio_cut, marvin):
    FakeMarvin.rows = [_job("job-1", kind="audio-cut-t")]

    def run(job, creds, report):
        report({"status": "running", "log": ""})
        raise RuntimeError("Marvin went away while the outcome was written")

    with pytest.raises(RuntimeError):  # as before: not hidden
        _runner(marvin, run=run).step()

    assert _data("job-1")["status"] == "running"  # it did start: not a job to run again unasked


def test_a_dispatcher_whose_claim_cannot_be_confirmed_puts_the_job_back_and_starts_it_next_tick(marvin):
    FakeMarvin.rows = [_kind(), _job("job-1")]
    _refuse_reads_after_claim("job-1", 1)
    started = []
    dispatcher = _dispatcher(marvin, started)

    with pytest.raises(marvin_api.MarvinError):  # main() prints it and waits a poll
        dispatcher.tick()

    assert started == [] and _data("job-1")["status"] == "queued"
    assert dispatcher.tick() == 1 and len(started) == 1 and _data("job-1")["status"] == "claimed"


def test_a_restarted_runner_puts_back_the_jobs_it_left_claimed_and_only_those(audio_cut, marvin, capsys):
    FakeMarvin.rows = [
        _job("ours-1", kind="audio-cut-t", status="claimed", claimed_by="box-1", attempts=1),
        _job("theirs", kind="audio-cut-t", status="claimed", claimed_by="box-2", attempts=1),
        _job("ours-2", kind="audio-cut-t", status="claimed", claimed_by="box-1", attempts=3),
        _job("ours-running", kind="audio-cut-t", status="running", claimed_by="box-1"),
        _job("waiting", kind="audio-cut-t"),
    ]
    r = _runner(marvin)

    assert r.requeue_own() is True

    said = capsys.readouterr().out
    assert [_data(s)["status"] for s in ("ours-1", "ours-2", "ours-running", "waiting", "theirs")] == ["queued", "queued", "running", "queued", "claimed"]
    assert _data("theirs")["claimed_by"] == "box-2"  # another worker's name: left alone
    assert _data("ours-1")["attempts"] == 0 and _data("ours-2")["attempts"] == 2  # a claim that never ran is not a try
    assert "ours-1: " in said and "ours-2: " in said and "ours-running" not in said and "theirs" not in said  # each put-back is a line of the log
    assert r.step() is True and _data("ours-1")["status"] == "done"  # and it is the first thing the runner takes


def test_a_restart_that_cannot_put_one_job_back_still_does_the_others_and_says_which(audio_cut, marvin, capsys):
    FakeMarvin.rows = [_job(s, kind="audio-cut-t", status="claimed", claimed_by="box-1") for s in ("ours-1", "ours-2")]
    FakeMarvin.refuse = lambda m, p, body: 500 if m == "PATCH" and p.endswith("/id-ours-1") else None

    assert _runner(marvin).requeue_own() is True

    said = capsys.readouterr().out
    assert _data("ours-1")["status"] == "claimed" and _data("ours-2")["status"] == "queued"
    assert "ours-1: could not put it back in the queue" in said


def test_a_restart_while_marvin_is_out_of_reach_does_not_stop_the_runner_and_looks_again_later(audio_cut, marvin, capsys):
    FakeMarvin.rows = [_job("ours-1", kind="audio-cut-t", status="claimed", claimed_by="box-1")]
    FakeMarvin.refuse = lambda m, p, body: 401
    r = _runner(marvin)

    assert r.requeue_own() is False and _data("ours-1")["status"] == "claimed"
    assert "box-1" in capsys.readouterr().out  # said, in plain words

    FakeMarvin.refuse = None
    assert r.requeue_own() is True and _data("ours-1")["status"] == "queued"


def test_a_backend_that_only_has_the_three_calls_has_nothing_to_put_back_and_a_fanout_asks_its_primary(marvin):
    class Plain(backends.Backend):
        pass

    assert Plain().release({"job": "j", "kind": "k"}, "box-1", "why") is False and Plain().release_all("box-1") == []

    FakeMarvin.rows = [_job("ours-1", status="claimed", claimed_by="box-1")]
    assert backends.Fanout(backends.MarvinBackend(marvin), []).release_all("box-1") == ["ours-1"] and _data("ours-1")["status"] == "queued"


def test_runner_main_puts_back_its_own_claimed_jobs_before_it_polls_and_then_takes_them(audio_cut, marvin, monkeypatch, capsys):
    class Stop(Exception):
        pass

    def idle(seconds):  # the poll pause is the only sleep of this length: the pass found nothing, so the test is over
        if seconds == 123:
            raise Stop

    FakeMarvin.rows = [_job("ours-1", kind="audio-cut-t", status="claimed", claimed_by="box-1"), _job("theirs", kind="audio-cut-t", status="claimed", claimed_by="box-2")]
    for key, value in {"MARVIN_API_URL": marvin[0], "MARVIN_USER_TOKEN": marvin[1], "WORKER_NAME": "box-1", "WORKER_KINDS": "audio-cut-t", "WORKER_POLL_SECONDS": "123"}.items():
        monkeypatch.setenv(key, value)
    for key in ("WORKER_BACKEND", "WORKER_SINKS", "WORKER_JOB_MODULES"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(runner.time, "sleep", idle)

    with pytest.raises(Stop):
        runner.main()

    assert _data("ours-1")["status"] == "done" and _data("ours-1")["attempts"] == 1 and _data("theirs")["status"] == "claimed"
    assert "ours-1: was still claimed by box-1" in capsys.readouterr().out
