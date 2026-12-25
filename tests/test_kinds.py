"""A worker with no kinds, or a pack that will not load, says what to do; `kinds` shows what is loaded; the example pack works."""

import importlib
import sys
from pathlib import Path

import pytest

from marvin_worker import jobs, runner, serve

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "hello"


@pytest.fixture(autouse=True)
def clean_registry(monkeypatch):
    """Each test starts with no kinds and no modules, and its imports are forgotten after."""
    monkeypatch.setattr(jobs, "HANDLERS", {})
    monkeypatch.setattr(jobs, "META", {})
    for var in ("WORKER_JOB_MODULES", "WORKER_KINDS"):
        monkeypatch.delenv(var, raising=False)
    before = set(sys.modules)
    yield
    for name in set(sys.modules) - before:
        if name.startswith(("hello_pack", "broken_pack", "clash_")):
            del sys.modules[name]


def test_a_module_that_will_not_import_is_named_with_the_usual_causes(monkeypatch):
    monkeypatch.setenv("WORKER_JOB_MODULES", "no_such_pack.jobs")
    with pytest.raises(jobs.KindsError) as e:
        jobs.load_kinds()
    said = str(e.value)
    assert "“no_such_pack.jobs”" in said and "ModuleNotFoundError" in said and "PYTHONPATH" in said and "__init__.py" in said


def test_kinds_with_nothing_loaded_says_how_to_add_one_and_exits_with_an_error(capsys):
    assert jobs.kinds_command() == 2
    out = capsys.readouterr().out
    assert "WORKER_JOB_MODULES = (not set)" in out and "ships none on purpose" in out and "examples/hello" in out and "docs/adding-kinds.md" in out


def test_the_example_pack_loads_shows_its_contract_and_runs(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(EXAMPLE))
    monkeypatch.setenv("WORKER_JOB_MODULES", "hello_pack.jobs")
    assert jobs.kinds_command() == 0
    out = capsys.readouterr().out
    assert "1 kind offered" in out and "hello  -  Greet someone" in out and "takes: name (string), shout (boolean, optional)" in out
    ctx = jobs.Context(creds=("http://m", "tok"), work=Path("."), name="hello-1")
    assert jobs.HANDLERS["hello"]({"args": {"name": "Ada"}}, ctx)["result"] == {"greeting": "Hello, Ada!", "letters": 3}
    assert jobs.HANDLERS["hello"]({"args": {"name": "Ada", "shout": True}}, ctx)["log"] == "HELLO, ADA!"
    jobs.check_args("hello", {"name": "Ada"})  # `shout` is optional: no complaint
    with pytest.raises(jobs.JobError, match="“name” is needed"):  # and `name` is needed
        jobs.check_args("hello", {})


def test_a_kind_whose_tool_is_missing_is_flagged(monkeypatch, capsys, tmp_path):
    pack = tmp_path / "broken_pack"
    pack.mkdir()
    (pack / "__init__.py").write_text("")
    (pack / "jobs.py").write_text('from marvin_worker.jobs import job_kind\n\n@job_kind("cut", needs=["definitely-not-a-program"])\ndef cut(job, ctx):\n    return {}\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("WORKER_JOB_MODULES", "broken_pack.jobs")
    assert jobs.kinds_command() == 0
    out = capsys.readouterr().out
    assert "needs: definitely-not-a-program  <- NOT FOUND" in out and "warning: not found here: definitely-not-a-program" in out


def test_worker_kinds_that_names_none_of_the_loaded_ones_is_explained(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(EXAMPLE))
    monkeypatch.setenv("WORKER_JOB_MODULES", "hello_pack.jobs")
    monkeypatch.setenv("WORKER_KINDS", "render")
    assert jobs.kinds_command() == 2
    assert "1 kind(s) are loaded (hello) but WORKER_KINDS names none of them" in capsys.readouterr().out


def test_a_runner_and_a_standing_worker_with_no_kinds_stop_with_the_same_guidance(monkeypatch, capsys):
    for var, value in (("MARVIN_API_URL", "http://m"), ("MARVIN_USER_TOKEN", "tok"), ("WORKER_TOKEN", "w")):
        monkeypatch.setenv(var, value)
    assert runner.main() == 2 and "ships none on purpose" in capsys.readouterr().out
    assert serve.main() == 2 and "docs/adding-kinds.md" in capsys.readouterr().out
    monkeypatch.setenv("WORKER_JOB_MODULES", "no_such_pack.jobs")
    assert runner.main() == 2 and "could not be imported" in capsys.readouterr().out


def _pack(root: Path, name: str, kind: str) -> None:
    (root / name).mkdir()
    (root / name / "__init__.py").write_text("")
    (root / name / "jobs.py").write_text(f'from marvin_worker.jobs import job_kind\n\n@job_kind("{kind}")\ndef run(job, ctx):\n    return {{}}\n')


def test_two_modules_claiming_one_kind_stop_the_worker_naming_both_instead_of_the_last_one_winning(monkeypatch, capsys, tmp_path):
    _pack(tmp_path, "clash_a", "describe")
    _pack(tmp_path, "clash_b", "describe")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("WORKER_JOB_MODULES", "clash_a.jobs,clash_b.jobs")

    with pytest.raises(jobs.KindsError) as e:
        jobs.load_kinds()
    said = str(e.value)
    assert "“describe”" in said and "clash_a.jobs.run" in said and "clash_b.jobs.run" in said and "WORKER_JOB_MODULES" in said
    assert jobs.HANDLERS["describe"].__module__ == "clash_a.jobs"  # the first keeps its jobs: nothing was silently replaced

    sys.modules.pop("clash_b.jobs", None)
    assert jobs.kinds_command() == 2 and "two functions claim the kind of job “describe”" in capsys.readouterr().out
    for var, value in (("MARVIN_API_URL", "http://m"), ("MARVIN_USER_TOKEN", "tok"), ("WORKER_TOKEN", "w")):
        monkeypatch.setenv(var, value)
    sys.modules.pop("clash_b.jobs", None)
    assert runner.main() == 2 and "two functions claim" in capsys.readouterr().out


def test_the_same_module_loaded_again_registers_its_kinds_again_without_a_clash(monkeypatch, tmp_path):
    _pack(tmp_path, "clash_same", "describe")
    monkeypatch.syspath_prepend(str(tmp_path))
    assert jobs.load_kinds("clash_same.jobs") == ["describe"]
    assert jobs.load_kinds("clash_same.jobs") == ["describe"]  # already imported: nothing runs twice
    importlib.reload(sys.modules["clash_same.jobs"])  # a reload re-runs the decorator for the same function: still fine
    assert jobs.HANDLERS["describe"] is sys.modules["clash_same.jobs"].run


def test_a_kind_registered_in_code_twice_is_refused_too():
    @jobs.job_kind("twice")
    def first(job, ctx):
        return {}

    with pytest.raises(jobs.KindsError, match="“twice”"):

        @jobs.job_kind("twice")
        def second(job, ctx):
            return {}

    assert jobs.HANDLERS["twice"] is first


def test_a_python_module_is_a_need_too_and_is_looked_for_by_import_not_on_path(monkeypatch, capsys):
    """`faster-whisper` is a library, not a program: `kinds` used to say it was not on PATH. `python:name` is imported instead."""

    @jobs.job_kind("hear", needs=["python:json", "python:no_such_module_anywhere", "python:a.b.c", "python:", "gpu"])
    def hear(job, ctx):
        return {}

    assert jobs.need_met("python:json") and not jobs.need_met("python:no_such_module_anywhere")
    assert not jobs.need_met("python:a.b.c") and not jobs.need_met("python:")  # a dotted name with no parent, an empty one: missing, not a crash
    assert jobs.need_met("sh") and not jobs.need_met("no-such-program-anywhere")
    (offer,) = jobs.offered()
    assert offer["missing"] == ["python:no_such_module_anywhere", "python:a.b.c", "python:"]  # a gpu is not looked for
    assert jobs.kinds_command() == 0
    out = capsys.readouterr().out
    assert "needs: python:json\n" in out  # present: no complaint
    assert "needs: python:no_such_module_anywhere  <- NOT FOUND, this Python can't import it" in out
    assert "PATH" not in out.split("python:no_such_module_anywhere")[1].splitlines()[0]  # a library is not said to be missing from PATH
    assert all(isinstance(n, str) for n in offer["needs"])  # to Marvin a need is plain text either way


def test_the_marvin_cli_is_not_in_the_base_image_and_a_job_that_asks_for_it_is_told_so(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))  # no `marvin` on it
    with pytest.raises(jobs.JobError, match="Marvin CLI is not in this image.*marvin_api"):
        jobs.Context(creds=("https://marvin.example", "t"), work=tmp_path).marvin("platform", "entries", "list")
