# The base image: a generic job worker for Marvin, as small as it can be (Python and the worker core, about 120 MB). It holds no tools of
# its own and no Node: the worker talks to Marvin over HTTP with `marvin_api` (standard library only). A purpose image builds FROM this
# one, adds what its jobs need (ffmpeg, a PDF toolkit, a browser...) and names the modules that define its kinds of job in
# WORKER_JOB_MODULES. It keeps nothing of its own (Marvin's records are the state), so it can be restarted or replaced at any time.
#
#   FROM marvin-worker-base
#   USER root
#   RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
#   COPY mypack ./mypack
#   USER 1001
#   ENV WORKER_JOB_MODULES=mypack.jobs
FROM python:3.12-slim

# /models: one place for what a worker downloads once and keeps (model weights, caches), the same in every image built on this one, so a single
# volume mounted here serves them all. HF_HOME points the Hugging Face libraries at it. OpenShift runs the container as an arbitrary user in
# group 0, so the folder is group-writable.
RUN mkdir /models && chown 1001:0 /models && chmod g=u /models
ENV HF_HOME=/models

WORKDIR /app
COPY marvin_worker ./marvin_worker

# A purpose image runs as a non-root user too (OpenShift assigns an arbitrary one): nothing here is written except /tmp and /models.
ENV PYTHONUNBUFFERED=1 PORT=8080 PYTHONPATH=/app
EXPOSE 8080
USER 1001

# Needs MARVIN_API_URL and MARVIN_USER_TOKEN (a workspace-pinned token) and
# WORKER_TOKEN (the secret Marvin sends), plus WORKER_JOB_MODULES from the purpose image.
CMD ["python", "-m", "marvin_worker"]
