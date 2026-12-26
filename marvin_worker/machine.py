"""What the machine looks like, for the heartbeat: one flat dict (`snapshot`) under the `machine` key of the worker's record, so
Settings -> Workers can say where a worker runs and how loaded it is. Standard library only, a few milliseconds in all.

Each probe stands alone: one that cannot be answered here (no /proc, no cgroup, a directory that is not there, another operating system)
leaves its keys out, and never raises, so a heartbeat is never late or lost because of it. There is no address in it: nothing looks one up.
Sizes are binary: 1 MB is 2**20 bytes, 1 GB is 2**30."""

import functools
import os
import platform
import shutil
import socket
from collections.abc import Callable
from importlib import metadata
from pathlib import Path

PROC = Path("/proc")
CGROUP = Path("/sys/fs/cgroup")  # a container's own limits (cgroup v2), as the container sees them
MODELS = Path("/models")  # where the base image keeps what a worker downloads once
MB, GB = 2**20, 2**30


def _text(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _limit(name: str) -> int | None:
    """A cgroup v2 file that holds one number, or None when it is not there or says `max` (no limit)."""
    text = _text(CGROUP / name)
    return int(text) if text and text != "max" else None


def _host() -> dict:
    return {"hostname": os.environ.get("WORKER_MACHINE", "").strip() or socket.gethostname()}


def _cpus() -> dict:
    try:
        count = len(os.sched_getaffinity(0))  # the CPUs this process may use, not those the host has
    except (AttributeError, OSError):
        count = os.cpu_count()
    return {"cpus": count} if count else {}


def _cpu_limit() -> dict:
    """The quota of a container (`cpu.max` is `<quota> <period>` in microseconds, or `max <period>`), as a number of CPUs."""
    quota, period = (_text(CGROUP / "cpu.max") or "max 100000").split()
    return {} if quota == "max" else {"cpu_limit": round(int(quota) / int(period), 2)}


def _load() -> dict:
    return dict(zip(("load1", "load5", "load15"), (round(v, 2) for v in os.getloadavg()), strict=True))


def _memory() -> dict:
    """The container's limit and use when a limit is set, else the machine's (`MemAvailable` is what can be taken without swapping)."""
    limit, used = _limit("memory.max"), _limit("memory.current")
    if limit is not None and used is not None:
        return {"mem_total_mb": round(limit / MB), "mem_used_mb": round(used / MB)}
    info = {}  # kB
    for line in (PROC / "meminfo").read_text().splitlines():
        name, _, rest = line.partition(":")
        if rest.split():
            info[name] = int(rest.split()[0])
    return {"mem_total_mb": round(info["MemTotal"] * 1024 / MB), "mem_used_mb": round((info["MemTotal"] - info["MemAvailable"]) * 1024 / MB)}


def _disk() -> dict:
    usage = shutil.disk_usage(os.getcwd())
    return {"disk_free_gb": round(usage.free / GB, 1), "disk_total_gb": round(usage.total / GB, 1)}


def _models() -> dict:
    return {"models_free_gb": round(shutil.disk_usage(MODELS).free / GB, 1)} if MODELS.is_dir() else {}


def _uptime() -> dict:
    return {"host_uptime_s": int(float((PROC / "uptime").read_text().split()[0]))}


def _platform() -> dict:
    return {"os": f"{platform.system()} {platform.release()}".strip(), "arch": platform.machine(), "python": platform.python_version()}


@functools.cache
def _worker_lib() -> dict:
    """This package's version, when it is installed (an image that only copies the folder has none, and says nothing)."""
    try:
        return {"worker_lib": metadata.version("marvin-worker")}
    except metadata.PackageNotFoundError:
        return {}


PROBES: tuple[Callable[[], dict], ...] = (_host, _cpus, _cpu_limit, _load, _memory, _disk, _models, _uptime, _platform, _worker_lib)


def snapshot() -> dict:
    """The machine now. Never raises: a probe that fails adds nothing."""
    out: dict = {}
    for probe in PROBES:
        try:
            out.update(probe())
        except Exception:  # noqa: BLE001 — a machine that will not say one thing still says the rest
            continue
    return out
