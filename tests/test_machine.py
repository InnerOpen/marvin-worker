"""What a heartbeat says about the machine (machine.snapshot): the keys the Workers page reads, and that a machine that cannot answer
one question never costs the heartbeat."""

import json
import os
from collections import namedtuple
from pathlib import Path

import pytest

from marvin_worker import machine

ALL = {
    "hostname", "cpus", "cpu_limit", "load1", "load5", "load15", "mem_total_mb", "mem_used_mb", "disk_free_gb", "disk_total_gb",
    "models_free_gb", "host_uptime_s", "os", "arch", "python", "worker_lib",
}  # fmt: skip
Usage = namedtuple("Usage", "total used free")
MEMINFO = "MemTotal:       16384000 kB\nMemFree:         1000000 kB\nMemAvailable:    8192000 kB\nBuffers:           10 kB\n"


def _write(root: Path, name: str, text: str) -> None:
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(text)


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A machine with /proc, a container's cgroup limits and a /models volume, all under tmp_path."""
    proc, cgroup, models = tmp_path / "proc", tmp_path / "cgroup", tmp_path / "models"
    _write(proc, "meminfo", MEMINFO)
    _write(proc, "uptime", "86400.55 172000.10\n")
    _write(cgroup, "cpu.max", "150000 100000\n")
    _write(cgroup, "memory.max", f"{1024 * 2**20}\n")
    _write(cgroup, "memory.current", f"{256 * 2**20}\n")
    models.mkdir()
    for name, value in (("PROC", proc), ("CGROUP", cgroup), ("MODELS", models)):
        monkeypatch.setattr(machine, name, value)
    monkeypatch.setattr(machine.metadata, "version", lambda name: "1.2.3")
    machine._worker_lib.cache_clear()
    monkeypatch.delenv("WORKER_MACHINE", raising=False)
    yield tmp_path
    machine._worker_lib.cache_clear()


def test_a_snapshot_has_every_documented_key_and_is_plain_json(box):
    snap = machine.snapshot()
    assert set(snap) == ALL
    assert json.loads(json.dumps(snap)) == snap and all(isinstance(v, str | int | float) for v in snap.values())  # flat, and nothing else
    assert not [k for k in snap if "ip" in k.split("_") or "addr" in k]  # no address: nothing looks one up


def test_the_values_come_from_where_they_should(box, monkeypatch):
    monkeypatch.setenv("WORKER_MACHINE", " gpu-box ")
    monkeypatch.setattr(os, "getloadavg", lambda: (0.126, 1.5, 2.004))
    asked = []

    def usage(path):
        asked.append(str(path))
        return Usage(250 * 2**30, 0, 100.04 * 2**30) if len(asked) == 1 else Usage(1000 * 2**30, 0, 7.26 * 2**30)

    monkeypatch.setattr(machine.shutil, "disk_usage", usage)
    snap = machine.snapshot()
    assert snap["hostname"] == "gpu-box" and snap["worker_lib"] == "1.2.3"
    assert (snap["load1"], snap["load5"], snap["load15"]) == (0.13, 1.5, 2.0)
    assert snap["cpus"] == len(os.sched_getaffinity(0)) and snap["cpu_limit"] == 1.5  # a quota of 150000 µs in every 100000
    assert snap["mem_total_mb"] == 1024 and snap["mem_used_mb"] == 256  # the container's limit and use, not the machine's
    assert snap["host_uptime_s"] == 86400 and snap["os"].startswith(("Linux", "Darwin", "Windows")) and snap["python"].count(".") == 2
    assert snap["disk_total_gb"] == 250.0 and snap["disk_free_gb"] == 100.0 and snap["models_free_gb"] == 7.3
    assert asked == [os.getcwd(), str(machine.MODELS)]  # the disk the worker writes to, and the volume for the models


def test_with_no_cgroup_limit_the_memory_is_the_machines_and_there_is_no_cpu_limit(box):
    _write(machine.CGROUP, "cpu.max", "max 100000\n")
    _write(machine.CGROUP, "memory.max", "max\n")
    snap = machine.snapshot()
    assert "cpu_limit" not in snap
    assert snap["mem_total_mb"] == 16000 and snap["mem_used_mb"] == 8000  # MemTotal, and MemTotal - MemAvailable (kB -> MB)


def test_a_machine_with_no_proc_and_no_cgroup_still_says_what_it_can(box, monkeypatch):
    monkeypatch.setattr(machine, "PROC", box / "nowhere")
    monkeypatch.setattr(machine, "CGROUP", box / "nowhere-either")
    monkeypatch.setattr(machine, "MODELS", box / "no-models")
    monkeypatch.delattr(os, "sched_getaffinity")  # as on macOS: the count falls back to os.cpu_count()
    monkeypatch.setattr(os, "getloadavg", lambda: (_ for _ in ()).throw(OSError("no load average here")))
    snap = machine.snapshot()
    assert set(snap) == {"hostname", "cpus", "disk_free_gb", "disk_total_gb", "os", "arch", "python", "worker_lib"}
    assert snap["cpus"] == os.cpu_count()


def test_half_a_cgroup_is_not_used_for_memory(box):
    machine.CGROUP.joinpath("memory.current").unlink()  # a limit with no use to go with it: the machine's figures are used together
    snap = machine.snapshot()
    assert (snap["mem_total_mb"], snap["mem_used_mb"]) == (16000, 8000)


def test_a_probe_that_raises_leaves_out_its_keys_and_nothing_else(box, monkeypatch):
    monkeypatch.setattr(machine.socket, "gethostname", lambda: (_ for _ in ()).throw(OSError("no name")))
    _write(machine.CGROUP, "cpu.max", "garbage\n")
    _write(machine.CGROUP, "memory.max", "max\n")
    _write(machine.PROC, "meminfo", "MemTotal: lots\n")
    assert ALL - set(machine.snapshot()) == {"hostname", "cpu_limit", "mem_total_mb", "mem_used_mb"}  # the other twelve are still there


def test_no_installed_package_means_no_worker_lib(box, monkeypatch):
    def missing(name):
        raise machine.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(machine.metadata, "version", missing)
    machine._worker_lib.cache_clear()
    assert "worker_lib" not in machine.snapshot()


def test_the_current_directory_gone_leaves_out_the_disk_and_nothing_else(box, monkeypatch):
    def gone():
        raise FileNotFoundError("cwd")

    monkeypatch.setattr(os, "getcwd", gone)
    snap = machine.snapshot()
    assert not {"disk_free_gb", "disk_total_gb"} & set(snap) and "hostname" in snap
