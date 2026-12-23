"""Offline tests for the scraper engine — no network.

Fake Sources drive the engine loop directly and a fake ``get_json`` exercises
:class:`PaginatedJSONSource`, so every guarantee (resume, dedup, cursor
advance, limit, short-page termination) is checked deterministically.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from harvestkit.checkpoint import count_rows, load_checkpoint
from harvestkit.engine import (
    PaginatedJSONSource,
    PartitionedJSONSource,
    Source,
    all_sources,
    deep_get,
    get_source,
    register,
    run_cli,
)


class _FakePagedSource(Source):
    """Yields three fixed pages of two rows each, then stops."""

    name = "fake_paged"
    id_field = "id"
    default_delay = 0.0

    PAGES = {
        0: ([{"id": "1", "v": "a"}, {"id": "2", "v": "b"}], 1),
        1: ([{"id": "3", "v": "c"}, {"id": "4", "v": "d"}], 2),
        2: ([{"id": "5", "v": "e"}, {"id": "6", "v": "f"}], None),
    }

    def __init__(self, **kw):
        super().__init__(**kw)
        self.fetched = []

    def fetch(self, cursor):
        self.fetched.append(cursor)
        return self.PAGES[cursor]


def _read_rows(output_dir, name):
    path = output_dir / f"{name}.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_runs_all_pages_and_writes_rows(tmp_path):
    src = _FakePagedSource()
    total = src.run(tmp_path)
    assert total == 6
    rows = _read_rows(tmp_path, "fake_paged")
    assert [r["id"] for r in rows] == ["1", "2", "3", "4", "5", "6"]
    assert src.fetched == [0, 1, 2]


def test_checkpoint_persists_next_cursor(tmp_path):
    _FakePagedSource().run(tmp_path)
    ckpt = load_checkpoint("fake_paged", tmp_path)
    # last page's next_cursor is None -> harvest complete
    assert ckpt["cursor"] is None
    assert ckpt["total"] == 6


def test_resume_skips_already_written_rows(tmp_path):
    # First run stops after the dataset reaches 2 rows.
    first = _FakePagedSource()
    first.run(tmp_path, limit=2)
    assert count_rows("fake_paged", tmp_path) == 2

    # Second run resumes from the saved cursor and appends the rest, with no
    # duplicates even though ids could overlap.
    second = _FakePagedSource()
    total = second.run(tmp_path)
    assert total == 6
    rows = _read_rows(tmp_path, "fake_paged")
    ids = [r["id"] for r in rows]
    assert ids == ["1", "2", "3", "4", "5", "6"]
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("id_field", ["id", ""])
def test_complete_harvest_warns_with_the_files_to_delete(tmp_path, monkeypatch, caplog, id_field):
    class _Once(Source):
        name = "once"
        dataset_name = "shared"
        default_delay = 0.0

        def fetch(self, cursor):
            return [{"id": "1"}], None

    _Once.id_field = id_field
    monkeypatch.chdir(tmp_path)
    _Once().run(Path("out"))
    caplog.clear()

    _Once().run(Path("out"))

    [warning] = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    checkpoint = str(tmp_path / "out" / "once_checkpoint.json")
    dataset = str(tmp_path / "out" / "shared.jsonl")
    assert checkpoint in warning
    assert (dataset in warning) is (not id_field)


@pytest.mark.parametrize("id_field", ["id", ""])
def test_second_run_of_a_complete_harvest_returns_at_once(tmp_path, id_field):
    class _DictCursor(Source):
        name = "dict_cursor"
        default_delay = 0.0

        def initial_cursor(self):
            return {"page": 1}

        def fetch(self, cursor):
            return [{"id": str(cursor.get("page"))}], None

    _DictCursor.id_field = id_field
    assert _DictCursor().run(tmp_path) == 1
    assert load_checkpoint("dict_cursor", tmp_path)["cursor"] is None

    assert _DictCursor().run(tmp_path) == 1
    assert _read_rows(tmp_path, "dict_cursor") == [{"id": "1"}]


def test_dedup_drops_repeat_ids_within_a_run(tmp_path):
    class _Dupes(Source):
        name = "dupes"
        id_field = "id"
        default_delay = 0.0

        def fetch(self, cursor):
            if cursor == 0:
                return [{"id": "x"}, {"id": "y"}], 1
            return [{"id": "y"}, {"id": "z"}], None  # 'y' repeats

    total = _Dupes().run(tmp_path)
    assert total == 3
    assert [r["id"] for r in _read_rows(tmp_path, "dupes")] == ["x", "y", "z"]


def test_no_id_field_keeps_everything(tmp_path):
    class _NoId(Source):
        name = "noid"
        id_field = ""
        default_delay = 0.0

        def fetch(self, cursor):
            if cursor == 0:
                return [{"v": 1}, {"v": 1}], None
            return [], None

    assert _NoId().run(tmp_path) == 2


def test_deep_get():
    obj = {"meta": {"results": {"total": 7}}}
    assert deep_get(obj, "meta.results.total") == 7
    assert deep_get(obj, "meta.missing.total") is None
    assert deep_get({"a": 1}, "a.b") is None


class _FakeJSONSource(PaginatedJSONSource):
    name = "fake_json"
    id_field = "id"
    default_delay = 0.0
    base = "https://example.test/api"
    results_key = "data.items"
    page_size = 2

    def map_row(self, record):
        return {"id": str(record["id"]), "title": record["name"].strip()}


def test_paginated_json_source_offset_walk(tmp_path, monkeypatch):
    # A two-page API: full page (2) then a short page (1) -> stop.
    pages = {
        0: {"data": {"items": [{"id": 1, "name": " A "}, {"id": 2, "name": "B"}]}},
        2: {"data": {"items": [{"id": 3, "name": "C"}]}},
    }
    calls = []

    def fake_get_json(self, url, params=None):
        calls.append((url, dict(params)))
        return pages[params["skip"]]

    monkeypatch.setattr(_FakeJSONSource, "get_json", fake_get_json, raising=True)

    total = _FakeJSONSource().run(tmp_path)
    assert total == 3
    rows = _read_rows(tmp_path, "fake_json")
    assert rows == [
        {"id": "1", "title": "A"},
        {"id": "2", "title": "B"},
        {"id": "3", "title": "C"},
    ]
    # offset advanced by page_size and stopped after the short page
    assert [c[1]["skip"] for c in calls] == [0, 2]
    assert calls[0][0] == "https://example.test/api"


def test_map_row_can_drop_records(tmp_path, monkeypatch):
    class _Filtering(_FakeJSONSource):
        name = "filtering"

        def map_row(self, record):
            if record["name"] == "skip":
                return None
            return {"id": str(record["id"]), "title": record["name"]}

    page = {"data": {"items": [{"id": 1, "name": "keep"}, {"id": 2, "name": "skip"}]}}
    monkeypatch.setattr(_Filtering, "get_json",
                        lambda self, url, params=None: page if params["skip"] == 0
                        else {"data": {"items": []}}, raising=True)
    total = _Filtering().run(tmp_path)
    assert total == 1
    assert [r["id"] for r in _read_rows(tmp_path, "filtering")] == ["1"]


def test_registry_and_dispatch():
    @register
    class _Reg(Source):
        name = "reg_demo"
        id_field = "id"
        default_delay = 0.0

        def fetch(self, cursor):
            return [], None

    assert get_source("reg_demo") is _Reg
    assert "reg_demo" in all_sources()
    with pytest.raises(KeyError):
        get_source("does_not_exist")


def test_source_without_name_rejected():
    class _Nameless(Source):
        def fetch(self, cursor):
            return [], None

    with pytest.raises(ValueError):
        _Nameless()


def test_run_cli_end_to_end(tmp_path):
    rc = run_cli(_FakePagedSource, ["--output", str(tmp_path), "--delay", "0"])
    assert rc == 0
    assert count_rows("fake_paged", tmp_path) == 6


class _FakePartitioned(PartitionedJSONSource):
    name = "fake_part"
    id_field = "id"
    default_delay = 0.0
    base = "https://example.test/search"
    results_key = "docs"
    page_size = 2

    def partitions(self):
        return [{"subject": "a"}, {"subject": "b"}]

    def map_row(self, record):
        return {"id": str(record["id"])}


def test_partitioned_source_walks_every_seed_then_stops(tmp_path, monkeypatch):
    # seed a: one full page (2) then a short page (1) -> exhausted
    # seed b: one short page (1) -> exhausted immediately
    responses = {
        ("a", 0): {"docs": [{"id": 1}, {"id": 2}]},
        ("a", 2): {"docs": [{"id": 3}]},
        ("b", 0): {"docs": [{"id": 4}]},
    }
    seen_calls = []

    def fake_get_json(self, url, params=None):
        seen_calls.append((params["subject"], params["skip"]))
        return responses[(params["subject"], params["skip"])]

    monkeypatch.setattr(_FakePartitioned, "get_json", fake_get_json, raising=True)
    total = _FakePartitioned().run(tmp_path)
    assert total == 4
    assert [r["id"] for r in _read_rows(tmp_path, "fake_part")] == ["1", "2", "3", "4"]
    # walked seed a's offsets, then seed b
    assert seen_calls == [("a", 0), ("a", 2), ("b", 0)]


def test_partitioned_source_resumes_mid_seed(tmp_path, monkeypatch):
    responses = {
        ("a", 0): {"docs": [{"id": 1}, {"id": 2}]},
        ("a", 2): {"docs": [{"id": 3}]},
        ("b", 0): {"docs": [{"id": 4}]},
    }
    monkeypatch.setattr(_FakePartitioned, "get_json",
                        lambda self, url, params=None: responses[(params["subject"], params["skip"])],
                        raising=True)
    # Stop after 2 rows (mid seed a), then resume.
    _FakePartitioned().run(tmp_path, limit=2)
    ck = load_checkpoint("fake_part", tmp_path)
    assert ck["cursor"] == {"part": 0, "skip": 2}
    _FakePartitioned().run(tmp_path)
    assert [r["id"] for r in _read_rows(tmp_path, "fake_part")] == ["1", "2", "3", "4"]


def test_http_retry_then_success(tmp_path, monkeypatch):
    import harvestkit.engine as eng

    monkeypatch.setattr(eng.time if hasattr(eng, "time") else __import__("time"),
                        "sleep", lambda s: None, raising=False)

    class _Flaky(PaginatedJSONSource):
        name = "flaky"
        id_field = "id"
        default_delay = 0.0
        base = "https://x.test"
        results_key = "items"
        page_size = 5
        backoff_base = 0.0

        def map_row(self, record):
            return {"id": str(record["id"])}

    attempts = {"n": 0}

    class _Resp:
        def __init__(self, data): self._data = data
        def raise_for_status(self): pass
        def json(self): return self._data

    def flaky_get(url, params=None, timeout=None):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise RuntimeError("boom")
        return _Resp({"items": [{"id": 1}]})

    src = _Flaky()
    monkeypatch.setattr(src, "session", lambda: type("S", (), {"get": staticmethod(flaky_get)})())
    total = src.run(tmp_path)
    assert total == 1
    assert attempts["n"] == 3  # failed twice, succeeded on the third


def test_empty_id_rows_are_never_deduped(tmp_path):
    class _BlankIds(Source):
        name = "blankids"
        id_field = "uid"
        default_delay = 0.0

        def fetch(self, cursor):
            if cursor == 0:
                return [{"uid": "a"}, {"uid": ""}, {"uid": ""}], 1
            return [{"uid": ""}, {"uid": "a"}, {"uid": None}], None

    total = _BlankIds().run(tmp_path)
    # 'a' deduped to one; every empty/None uid kept (1 + 2 + 1 blank + 1 None)
    rows = _read_rows(tmp_path, "blankids")
    assert [r["uid"] for r in rows] == ["a", "", "", "", None]
    assert total == 5


def test_dataset_name_decouples_output_file_from_checkpoint(tmp_path):
    class _Topup(Source):
        name = "topup"
        dataset_name = "shared_ds"
        id_field = "id"
        default_delay = 0.0

        def fetch(self, cursor):
            return [{"id": "x"}], None

    _Topup().run(tmp_path)
    # rows land in the shared dataset file...
    assert (tmp_path / "shared_ds.jsonl").exists()
    assert not (tmp_path / "topup.jsonl").exists()
    # ...while the checkpoint is keyed by the scraper name
    assert (tmp_path / "topup_checkpoint.json").exists()
    assert load_checkpoint("topup", tmp_path)["cursor"] is None


class _TwoPages(Source):
    name = "two_pages"
    default_delay = 0.0

    def fetch(self, cursor):
        if cursor == 0:
            return [{"id": "1"}, {"id": "2"}], 1
        return [{"id": "3", "t": "caf\u00e9"}, {"id": "4"}], None


def _crash_after_page_two(monkeypatch, tmp_path, source):
    """Run *source* and stop it before it checkpoints its second page."""
    import harvestkit.engine as engine
    real = engine.save_checkpoint

    def save(name, state, output_dir):
        if state.get("cursor", 0) is None:
            raise KeyboardInterrupt
        real(name, state, output_dir)

    monkeypatch.setattr(engine, "save_checkpoint", save)
    with pytest.raises(KeyboardInterrupt):
        source().run(tmp_path)
    monkeypatch.setattr(engine, "save_checkpoint", real)


@pytest.mark.parametrize("id_field, lost", [
    ("id", 0), ("id", 3), ("", 0), ("", 3), ("", 14),
    ("id", 16), ("", 16),  # 16 bytes from the end is inside the two-byte letter
])
def test_resume_after_a_crash_has_each_row_once(tmp_path, monkeypatch, id_field, lost):
    class _Source(_TwoPages):
        pass

    _Source.id_field = id_field
    _crash_after_page_two(monkeypatch, tmp_path, _Source)
    path = tmp_path / "two_pages.jsonl"
    data = path.read_bytes()
    path.write_bytes(data[:len(data) - lost])

    assert _Source().run(tmp_path) == 4
    assert [r["id"] for r in _read_rows(tmp_path, "two_pages")] == ["1", "2", "3", "4"]


def test_resume_keeps_the_rows_of_another_source_in_the_dataset(tmp_path, monkeypatch):
    _crash_after_page_two(monkeypatch, tmp_path, _TwoPages)
    with open(tmp_path / "two_pages.jsonl", "a") as fh:
        fh.write('{"id": "other"}\n')

    _TwoPages().run(tmp_path)

    assert {"id": "other"} in _read_rows(tmp_path, "two_pages")


@pytest.mark.parametrize("id_field", ["id", ""])
@pytest.mark.parametrize("cut", [1, 20])
def test_a_dataset_shorter_than_its_checkpoint_stops_the_run(tmp_path, id_field, cut):
    class _Source(_TwoPages):
        pass

    _Source.id_field = id_field
    _Source().run(tmp_path, limit=2)
    path = tmp_path / "two_pages.jsonl"
    path.write_bytes(path.read_bytes()[:-cut - 1])

    with pytest.raises(RuntimeError, match=r"rows, \d+ bytes.*--accept-gap"):
        _Source().run(tmp_path)

    run_cli(_Source, ["--output", str(tmp_path), "--accept-gap"])
    assert [r["id"] for r in _read_rows(tmp_path, "two_pages")][-2:] == ["3", "4"]
    _Source().run(tmp_path)  # the gap is recorded, so it is not reported again


def test_the_command_line_keeps_the_accept_gap_of_the_source(tmp_path):
    class _Source(_TwoPages):
        pass

    _Source().run(tmp_path, limit=2)
    path = tmp_path / "two_pages.jsonl"
    path.write_bytes(path.read_bytes()[:-2])
    _Source.accept_gap = True

    run_cli(_Source, ["--output", str(tmp_path)])
    assert [r["id"] for r in _read_rows(tmp_path, "two_pages")][-2:] == ["3", "4"]


def test_a_complete_harvest_with_lost_rows_is_not_reported_as_complete(tmp_path):
    _TwoPages().run(tmp_path)
    path = tmp_path / "two_pages.jsonl"
    path.write_text(path.read_text().splitlines()[0] + "\n")

    with pytest.raises(RuntimeError, match="3 rows"):
        _TwoPages().run(tmp_path)


class _BlankIdPage(Source):
    name = "blank_page"
    id_field = "id"
    default_delay = 0.0

    def fetch(self, cursor):
        if cursor == 0:
            return [{"id": "1"}, {"id": "", "v": "x"}], 1
        return [{"id": "2"}, {"id": "", "v": "x"}, {"id": ""}, {"id": ""}], None


@pytest.mark.parametrize("lost", [0, 3, 14])
def test_rows_with_a_blank_id_are_not_doubled_by_a_crash(tmp_path, monkeypatch, lost):
    _crash_after_page_two(monkeypatch, tmp_path, _BlankIdPage)
    path = tmp_path / "blank_page.jsonl"
    data = path.read_bytes()
    path.write_bytes(data[:len(data) - lost])

    assert _BlankIdPage().run(tmp_path) == 6
    assert [r["id"] for r in _read_rows(tmp_path, "blank_page")] == ["1", "", "2", "", "", ""]
