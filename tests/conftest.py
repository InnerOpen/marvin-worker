"""Shared by the tests: the slugs a process has been given (marvin_api._adopted) are forgotten between tests, and a fake Marvin that has a Trash."""

import io
import json
import urllib.error
import urllib.parse

import pytest

from marvin_worker import marvin_api


@pytest.fixture(autouse=True)
def _forget_adopted_slugs():
    marvin_api._adopted.clear()
    yield
    marvin_api._adopted.clear()


class _Reply:
    def __init__(self, body):
        self._body = json.dumps(body).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class TrashMarvin:
    """Marvin as a heartbeat meets it: records, and a Trash. A trashed record keeps its slug, so a new record made under that slug is given
    the next free one (`slug-2`); a lookup by slug and a query see live records only, unless the query asks for `statuses: ["trashed"]`,
    which answers with EVERY trashed record of the type (the `slug` filter is not to be trusted, so a test can see it is not trusted).
    A trashed record is read-only until it is restored. `refuse(method, path, body)` may answer a status to fail a call with."""

    def __init__(self):
        self.rows: list[dict] = []
        self.calls: list[str] = []
        self.refuse = lambda method, path, body: None

    def trash(self, slug: str | None = None) -> None:
        """A person clicks Remove: the record (or every record) moves to the Trash."""
        for row in self.rows:
            if slug in (None, row["slug"]):
                row["status"] = "trashed"

    def live(self) -> list[dict]:
        return [r for r in self.rows if r["status"] != "trashed"]

    def slugs(self) -> list[str]:
        return [r["slug"] for r in self.rows]

    def calls_to(self, method: str, tail: str) -> list[str]:
        return [c for c in self.calls if c.startswith(f"{method} ") and c.endswith(tail)]

    def urlopen(self, req, timeout=0):
        method, path = req.get_method(), urllib.parse.urlsplit(req.full_url).path
        body = json.loads(req.data) if req.data else {}
        self.calls.append(f"{method} {path}")
        if status := self.refuse(method, path, body):
            raise urllib.error.HTTPError(req.full_url, status, "refused", {}, io.BytesIO(b"refused"))
        if method == "GET" and path == "/api/platform/entry-types":
            return _Reply([{"slug": "worker", "id": "type-worker"}])
        if method == "POST" and path == "/api/platform/entries/query":
            spec = body["spec"]
            if "entries" in spec:
                hits = [r for r in self.live() if r["slug"] == spec["entries"]]
            elif spec.get("statuses") == ["trashed"]:
                hits = [r for r in self.rows if r["status"] == "trashed" and r["entryType"] == spec["entry_type"]]
            else:
                hits = [r for r in self.live() if r["entryType"] == spec["entry_type"]]
            return _Reply({"entries": hits[: body.get("limit", 100)], "total": len(hits)})
        if method == "POST" and path == "/api/platform/entries":
            slug, n = body["slug"], 1
            while slug in self.slugs():
                n += 1
                slug = f"{body['slug']}-{n}"
            row = {"id": f"id-{len(self.rows) + 1}", "slug": slug, "status": "draft", "entryType": "worker", "dataJson": body["dataJson"]}
            self.rows.append(row)
            return _Reply(row)
        row = next((r for r in self.rows if path.split("/")[4:5] == [r["id"]]), None)
        if row is not None and method == "POST" and path.endswith("/restore"):
            row["status"] = "draft"
            return _Reply(row)
        if row is not None and method == "PATCH":
            if row["status"] == "trashed":
                raise urllib.error.HTTPError(req.full_url, 409, "read-only", {}, io.BytesIO(b"a trashed entry is read-only"))
            row["dataJson"] = body["dataJson"]
            return _Reply(row)
        raise AssertionError(f"the fake Marvin has no answer for {method} {path}")


@pytest.fixture
def trash_marvin(monkeypatch):
    marvin = TrashMarvin()
    monkeypatch.setattr(marvin_api.urllib.request, "urlopen", marvin.urlopen)
    monkeypatch.setattr(marvin_api.time, "sleep", lambda s: None)
    return marvin
