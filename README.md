# marvin-worker

A generic job worker for Marvin. Marvin keeps the state, the approvals and the records; this takes the **heavy jobs** (anything that
needs a binary tool, a long run, or more memory than the API pod should spend) over HTTP, does them, and writes the outcome back
onto a record in Marvin. It keeps nothing of its own.

```
POST /jobs   Authorization: Bearer $WORKER_TOKEN
             {"kind": "audio-cut", "job": "<record slug>", "args": {"story": "the-last-onion"}}      → 202 at once
GET  /health
```

`kind` is a function registered with `@job_kind("name")` (`(job, ctx) -> fields for the record`); `job` is the slug of the Marvin
record that gets `status` (`rendering` → `done` / `failed`), a `log`, and whatever the job returns; `args` is the job's own input.
A standing worker runs jobs one at a time, in the order asked. A job that fails says why on its record.

How to run it on Docker, Podman or Kubernetes: **[docs/deploy.md](docs/deploy.md)**.

**A worker does nothing until it has a kind of job** (the base image ships none): **[docs/adding-kinds.md](docs/adding-kinds.md)** walks through writing one, loading it, running it in a process or a container, sending it a job, and what to check when it does not appear. A working example is in [`examples/hello`](examples/hello); `python -m marvin_worker kinds` shows what a worker has loaded.

## The queue: jobs are records in Marvin

A task is a `job` record in Marvin (`kind`, `args`, `status`: queued → claimed → running → done / failed, plus `result` and `log`). A
workflow creates one with an ordinary entry step. A **dispatcher** (`python -m marvin_worker dispatch`) watches for queued jobs, claims
each, and starts a worker for it in the mode its **`job-kind`** record says (image, mode, time allowed, resources). The worker writes the
outcome back onto the record, and a workflow triggered by "job done" can carry on. The dispatcher only calls *out* to Marvin, so
nothing has to reach in and Marvin never holds keys to the cluster. A started worker is handed Marvin's address and the token.

| mode | starts | needs |
|---|---|---|
| `kubernetes` | a Job per run (one attempt, a deadline, the token from a Secret) | a service account that may create Jobs in one namespace (below) |
| `docker` | `docker run` per run (`podman` too: `WORKER_CONTAINER_CLI=podman`); the container is kept until read, then removed | the Docker CLI and an engine: run the dispatcher on the host, or mount the socket (that is root on the host) |
| `http` | POST to a standing worker's `/jobs` (`python -m marvin_worker`) | the worker's URL, and `DISPATCH_WORKER_TOKEN` |
| `local` | a process on the dispatcher's own machine | the kind's module installed there |

A job past its kind's time allowed, with no outcome, is failed so a dead worker doesn't hold a place. In docker mode a worker container that dies before reporting fails its job at once, with its last output. Run one dispatcher. It also keeps a `worker` record (its machine, the modes it starts, `last_seen` rewritten about once a minute) that Marvin's **Settings → Workers** page reads to say whether anything is watching the queue.

The record types a workspace needs for this: `job` (kind, args, status, result, log, attempts, claimed_at, claimed_by), `job-kind` (kind, mode, image, url, timeout_seconds, resources, notes) and `worker` (role, host, modes, kinds, status, current_job, tags, last_seen, started_at, jobs_started, jobs_done, machine: an object, [what is in it](docs/deploy.md#what-the-heartbeat-says)).
Environment: `MARVIN_API_URL`, `MARVIN_USER_TOKEN`, `DISPATCH_POLL_SECONDS` (10), `DISPATCH_MAX_PARALLEL` (2), and for Kubernetes
`DISPATCH_NAMESPACE` (default: its own) and `DISPATCH_SECRET` (a Secret holding `MARVIN_USER_TOKEN`).

```yaml
# the only cluster access the dispatcher needs
kind: Role
metadata: {name: marvin-job-launcher}
rules:
  - {apiGroups: [batch], resources: [jobs], verbs: [create, get, list]}
```

`python -m marvin_worker run --kind K --job <record> --args '{...}'` does one job and exits (what a Job or `docker run` executes).

## Runners: workers that register what they can do

`python -m marvin_worker work` is a **runner**: a standing worker you can add anywhere (a container on any Docker host, a machine under a desk).
Give it `MARVIN_API_URL` and a token pinned to the workspace and it **announces itself** (its machine, whether it is idle or busy, and every
kind it has with that kind's contract), then **claims queued jobs of those kinds and runs them**. No dispatcher is needed and nothing has to
reach in. Add another container for another capability: an ffmpeg runner, a documents runner. What it offers comes from the modules its image
loads (`WORKER_JOB_MODULES`), or a subset (`WORKER_KINDS`).

A kind declares its **contract** next to the function, and the worker advertises it in its heartbeat (the `kinds` field of its `worker` record):

```python
@job_kind("audio-cut", description="Stitch a story's recorded lines",
          inputs={"story": "string", "source": {"type": "asset", "accepts": ["audio/*"], "required": False}, "size": "integer?"},
          produces=["audio/mpeg"], needs=["ffmpeg"])
```

`inputs` are the arguments (`"string"`, `"integer?"` for optional, or `{type, required, description, enum, accepts}`; types: string, number,
integer, boolean, object, array, asset), `accepts` the media types of files it takes, `produces` what it gives back, `needs` what the machine must
have. **A job is checked against its kind's contract before anything runs**: missing or wrongly typed arguments, and a file of the wrong media
type (a PDF sent to an audio cutter), fail the job at once with a plain message on its record.

Two workers reaching for one job: the claim writes `claimed_by`, waits a moment, reads it back and keeps it only if it is still theirs.
If anything fails after a claim is written and before the job starts (the read-back, a dropped connection), the worker puts the job back to `queued`
and carries on; it acts only if the record is still `claimed` by that worker. And when a runner starts, it first puts back every job still `claimed`
under its own name (a crash or a restart between the claim and the start leaves one), and logs each id. A job that had already started (`running`) is
left alone, since running it again may not be safe. **Worker names must be unique**: this rests on `WORKER_NAME`, so two runners that share one would
put back each other's fresh claims. Keep a runner's name the same across restarts too (the default is the machine's name, which a recreated container
does not keep).

### Where it announces and finds jobs: a backend

Announce (heartbeat and capabilities), intake (claim the next job) and report (status, log, results) sit behind one seam (`backend.py`).
The default keeps all three in Marvin's records (Marvin stays the source of truth; Settings -> Workers reads them). `WORKER_SINKS` (comma-separated
URLs, `WORKER_SINK_AUTH` for an Authorization header) ALSO posts every announcement and outcome as JSON to those addresses. A queue (RabbitMQ,
Redis) is another implementation of the same three calls, named by `WORKER_BACKEND=package.module:factory` so its library lives in the image that
wants it.

## One base image, many purposes

`docker/Dockerfile` is the **base**: this core and Python, about 120 MB, with no Node and no Marvin CLI (a job talks to Marvin with `marvin_api`).
It ships no kinds of job. A purpose image builds `FROM` it, adds its tools, and names the modules that define its kinds. `/models` (`HF_HOME`) is
where a worker keeps what it downloads once (model weights): mount one volume there and every image built on this one shares it:

```dockerfile
FROM marvin-worker-base
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY mypack ./mypack
ENV WORKER_JOB_MODULES=mypack.jobs
```

[Screenplay Studio](https://github.com/iWobble/ScreenplayStudio) is the first one: its media worker (ffmpeg, rendering, transcribing) is one image built on this base. No container platform? It is plain Python:
`WORKER_JOB_MODULES=mypack.jobs python -m marvin_worker` runs it as a process, on any machine Marvin can reach.

## Configuration

On the worker: `MARVIN_API_URL`, `MARVIN_USER_TOKEN` (a token pinned to one workspace, so it can reach nothing else; mint it with
`marvin user tokens create --name worker --pin <workspace>`; the `marvin` CLI reads the same two), `WORKER_TOKEN`, `WORKER_JOB_MODULES`, `PORT` (8080).

In Marvin, the worker's address and secret are an ordinary workspace Variable and Secret, so a workflow's `request` step reads them and
nothing is written into a workflow (its `request` step reaches public hosts only, so the worker needs a public URL):

```json
{"kind": "request", "method": "POST", "url": "{{WORKER_URL}}/jobs", "secret_ref": "WORKER_TOKEN",
 "body": {"kind": "audio-cut", "job": "${entry.slug}", "args": {"story": "the-last-onion"}}}
```

## Writing a kind of job

The short version; [docs/adding-kinds.md](docs/adding-kinds.md) has the full walk-through.

```python
from marvin_worker import marvin_api
from marvin_worker.jobs import job_kind

@job_kind("thumbnails")
def thumbnails(job, ctx):
    rows = marvin_api.entries(ctx.creds)                        # talk to Marvin with marvin_api, as the pinned token
    ...                                                         # ctx.work is a scratch folder, removed afterwards
    return {"log": "made 12 thumbnails"}                        # fields merged onto the job's record
```

`marvin_worker.marvin_api` has the few calls the worker makes itself (read records, download and upload an asset, merge fields into a
record); anything else is one `marvin_api.request(ctx.creds, path, ...)` to Marvin's HTTP API (it retries a dropped connection safely).
`ctx.marvin(...)` still runs the Marvin CLI, for an image that adds Node and `@inneropen/marvin-cli` itself; the base image has neither.

### A worker's files are marked as a worker's

Every file a job uploads with `marvin_api.upload_asset` carries, in its metadata, which kind of job made it and the job's record:

```json
{"worker": {"kind": "render", "job": "job-render-the-last-onion"}}
```

The worker adds it around every job (runner, standing worker and `run`), so a kind never has to. It is merged with the metadata the job
passes: the job's own keys (`kind`, `derived_from`, anything else) are kept as given, and a `worker` key the job sets itself wins. Outside a
job (a script calling `upload_asset` directly) nothing is added.

It is there so a workflow on `asset_uploaded` can tell a file a person uploaded from one a worker made: a condition
`asset.metadata.worker exists false` keeps a "describe every new recording" workflow from running on the worker's own posters, converted
audio and transcripts, and so from looping. A job that uploads from threads it starts itself should run them with
`contextvars.copy_context().run(...)`, or files uploaded from those threads go unmarked.

A kind's name is unique: two functions registering the same name (in one module or in two named by `WORKER_JOB_MODULES`) stop the worker at
start with an error naming both, rather than one silently taking the other's jobs.

Tests: `uvx --from pytest pytest`.

## Licence

MIT. See [LICENSE](LICENSE).
