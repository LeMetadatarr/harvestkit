"""A stop at any write, the manifest, and a refresh. Offline."""
from __future__ import annotations

import json
import os
import re
import signal
import sys
import types
from pathlib import Path

import pytest

from harvestkit import engine
from harvestkit.checkpoint import append_rows
from harvestkit.engine import Source, register, run_cli
from harvestkit.publish import publish
from harvestkit.testkit import check_export

PAGES = {0: ["a", "b"], 1: ["c", "d"], 2: ["e"]}


class Letters(Source):
    name = "letters"
    default_delay = 0.0
    #: Goes into each row, so that a refresh gives other rows.
    edition = 1

    def fetch(self, cursor):
        rows = [{"id": i, "edition": self.edition, "t": "é" * 9} for i in PAGES[cursor]]
        return rows, cursor + 1 if cursor + 1 in PAGES else None


def make(**attributes):
    return type("Letters", (Letters,), attributes)()


def rows(folder, name="letters"):
    return [json.loads(x) for x in (folder / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()]


def ids(folder, name="letters"):
    return "".join(r["id"] for r in rows(folder, name))


def manifest(folder, name="letters"):
    path = folder / f"{name}_manifest.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


# --- a real SIGKILL at each change of the disk --------------------------------

STEPS = ("replace", "link", "fsync", "mkdir", "unlink", "rmdir")


class Cut:
    """A file whose flush is a step, at which a part of its last write is lost."""

    def __init__(self, fh, step):
        self.fh, self.flush = fh, step(fh.flush, fh)

    def __getattr__(self, name):
        return getattr(self.fh, name)

    def __iter__(self):
        return iter(self.fh)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.fh.close()


def killed_at(number, run, cut=0):
    """Fork, and kill the child before its change *number*. False: it ended.

    *cut* takes bytes from the end of a dataset that is being written, as a
    kill in the middle of a write does.
    """
    child = os.fork()
    if child == 0:
        count = 0

        def step(real, written=None):
            def call(*args, **kwargs):
                nonlocal count
                count += 1
                if count == number:
                    if written and cut and written.name.endswith(".jsonl"):
                        real()
                        size = os.path.getsize(written.name)
                        os.truncate(written.name, max(0, size - cut))
                    os.kill(os.getpid(), signal.SIGKILL)
                return real(*args, **kwargs)
            return call
        for name in STEPS:
            setattr(os, name, step(getattr(os, name)))
        sys.modules["harvestkit.checkpoint"].open = lambda *a, **kw: Cut(open(*a, **kw), step)
        try:
            run()
        except BaseException:
            os._exit(1)
        os._exit(0)
    status = os.waitpid(child, 0)[1]
    assert os.WIFSIGNALED(status) or os.WEXITSTATUS(status) == 0, "the run raised"
    return os.WIFSIGNALED(status)


def each_kill(tmp_path, run, cut=0, before=lambda folder: None):
    """The folder after a kill at each change, until the run ends by itself."""
    for number in range(1, 200):
        folder = tmp_path / str(number)
        folder.mkdir()
        before(folder)
        if not killed_at(number, lambda: run(folder), cut):
            assert number > 5, "nothing was counted"
            return
        yield folder
    raise AssertionError("the run never ends")


@pytest.mark.parametrize("cut", [0, 7, 40])
@pytest.mark.parametrize("id_field", ["id", ""])
def test_a_kill_at_any_write_loses_and_doubles_nothing(tmp_path, id_field, cut):
    for folder in each_kill(tmp_path, lambda f: make(id_field=id_field).run(f), cut):
        found = manifest(folder)
        if (folder / "letters.jsonl").exists():
            assert found["state"] in ("partial", "complete")
        if found.get("state") == "complete":
            assert ids(folder) == "abcde"
        make(id_field=id_field).run(folder)
        assert ids(folder) == "abcde", folder.name
        assert manifest(folder) == {"dataset": "letters", "state": "complete", "rows": 5,
                                    "sources": {"letters": {"state": "complete"}}}


@pytest.mark.parametrize("cut", [0, 7])
@pytest.mark.parametrize("id_field", ["id", ""])
@pytest.mark.parametrize("row_options", [(), None])
def test_a_kill_in_a_refresh_leaves_the_old_or_the_new_dataset(
        tmp_path, row_options, id_field, cut):
    source = {"id_field": id_field, "row_options": row_options}
    # without ids and options, the changed rows count as lost: one file stays
    kept = ["letters.jsonl.kept-1"] if row_options is None and not id_field else []

    def refresh(folder):
        make(edition=2, **source).run(folder, refresh=True)

    seen = set()
    for folder in each_kill(tmp_path, refresh, cut, lambda f: make(**source).run(f)):
        after_kill = {r["edition"] for r in rows(folder)}
        assert ids(folder) == "abcde" and len(after_kill) == 1
        assert manifest(folder)["state"] == "complete"
        seen |= after_kill
        refresh(folder)
        assert (ids(folder), {r["edition"] for r in rows(folder)}) == ("abcde", {2})
        assert manifest(folder)["rows"] == 5
        assert sorted(p.name for p in folder.iterdir()) == [
            "letters.jsonl", *kept, "letters_checkpoint.json", "letters_manifest.json"]
    assert seen == {1, 2}  # kills before and after the replacement


class WithSide(Letters):
    sidecars = ("side",)

    def fetch(self, cursor):
        rows, following = super().fetch(cursor)
        append_rows("side", rows, self._output_dir)
        return rows, following


@pytest.mark.parametrize("row_options", [(), None])
def test_a_kill_in_a_refresh_loses_no_sidecar(tmp_path, row_options):
    def source(edition):
        return type("Letters", (WithSide,),
                    {"edition": edition, "id_field": "id", "row_options": row_options})()

    def refresh(folder):
        source(2).run(folder, refresh=True)

    # without options the changed rows of the sidecar count as lost: one file stays
    kept = [] if row_options == () else ["side.jsonl.kept-1"]
    for folder in each_kill(tmp_path, refresh, before=lambda f: source(1).run(f)):
        refresh(folder)
        assert {r["edition"] for r in rows(folder, "side")} == {2}
        assert sorted(p.name for p in folder.glob("*.kept-*")) == kept
        assert manifest(folder).get("kept_files", []) == kept


def test_a_normal_run_ends_a_replacement_that_was_killed(tmp_path):
    for folder in each_kill(tmp_path, lambda f: make(edition=2).run(f, refresh=True),
                            before=lambda f: make().run(f)):
        old = {r["edition"] for r in rows(folder)}
        make().run(folder)
        assert ids(folder) == "abcde"
        assert {r["edition"] for r in rows(folder)} in ({2}, old)
        assert json.loads((folder / "letters_checkpoint.json").read_text())["size"] == (
            folder / "letters.jsonl").stat().st_size


@pytest.mark.parametrize("id_field", ["id", ""])
def test_the_export_check_of_the_test_kit(tmp_path, id_field):
    expected = [{"id": i, "edition": 1, "t": "é" * 9} for i in "abcde"]
    check_export(lambda: make(id_field=id_field), tmp_path, expected)
    for folder in tmp_path.iterdir():
        assert manifest(folder)["state"] == "complete"


class PrivatePages(Letters):
    """Its position is in a URL that the checkpoint does not keep."""

    private_url = True
    id_field = "id"

    def initial_cursor(self):
        return "https://api.example.org/hunter2/0"

    def fetch(self, cursor):
        page = int(cursor.rpartition("/")[2])
        self.item_failed(f"page {page}")
        rows, following = super().fetch(page)
        return rows, following and f"https://api.example.org/hunter2/{following}"


def test_a_private_url_starts_again_and_doubles_nothing(tmp_path):
    for folder in each_kill(tmp_path, lambda f: PrivatePages().run(f)):
        PrivatePages().run(folder)
        assert ids(folder) == "abcde"
        assert manifest(folder)["sources"]["letters"]["failed"] == {
            "count": 3, "ids": ["page 0", "page 1", "page 2"]}
        assert not [p for p in folder.iterdir() if "hunter2" in p.read_text()]


def test_a_private_url_does_not_start_again_when_a_row_has_no_id(tmp_path):
    class Blank(PrivatePages):
        def fetch(self, cursor):
            rows, following = super().fetch(cursor)
            return [*rows, {"id": ""}], following
    Blank().run(tmp_path, limit=2)
    with pytest.raises(engine.MissingParameterError):
        Blank().run(tmp_path)


# --- the last line --------------------------------------------------------------

@pytest.mark.parametrize("last, kept", [
    ('{"id": "z"', []), ('{"id": "z"}', ["z"]), ('{"id": "z"}\n', ["z"]),
    ('{"id": "' + "z" * 200_000, []), ('{"id": "' + "z" * 200_000 + '"}', ["z" * 200_000])],
    ids=["cut", "only the line break is lost", "whole", "long and cut", "long"])
def test_only_a_cut_line_is_removed_also_from_a_sidecar(tmp_path, last, kept):
    first = '{"id": "é"}\n'
    for file in ("letters", "letters_repeats"):
        (tmp_path / f"{file}.jsonl").write_text(first + last, encoding="utf-8")
    (tmp_path / "letters_checkpoint.json").write_text('{"size": 0}')
    make(sidecars=("letters_repeats",)).run(tmp_path)
    assert [r["id"] for r in rows(tmp_path)] == ["é", *kept, *"abcde"]
    assert [r["id"] for r in rows(tmp_path, "letters_repeats")] == ["é", *kept]


@pytest.mark.parametrize("damaged", ['{"cursor": 1, "tot', "", "[1]"])
@pytest.mark.parametrize("id_field", ["id", ""])
def test_a_damaged_checkpoint_is_set_aside_and_no_row_is_lost(tmp_path, caplog, id_field,
                                                              damaged):
    make(id_field=id_field).run(tmp_path, limit=2)
    first = (tmp_path / "letters.jsonl").read_bytes()
    (tmp_path / "letters_checkpoint.json").write_text(damaged)
    assert make(id_field=id_field).run(tmp_path) == 5
    assert (ids(tmp_path), manifest(tmp_path)["state"]) == ("abcde", "complete")
    assert (tmp_path / "letters_checkpoint.json.damaged-1").read_text() == damaged
    assert "letters_checkpoint.json.damaged-1" in caplog.text
    kept = tmp_path / "letters.jsonl.kept-1"
    assert kept.exists() == (not id_field)
    if not id_field:
        assert kept.read_bytes() == first


def test_a_damaged_manifest_is_set_aside(tmp_path):
    make().run(tmp_path, limit=2)
    (tmp_path / "letters_manifest.json").write_text("{")
    make().run(tmp_path)
    assert (ids(tmp_path), manifest(tmp_path)["state"]) == ("abcde", "complete")
    assert (tmp_path / "letters_manifest.json.damaged-1").read_text() == "{"


def old_shared(folder):
    """A shared dataset of 0.1.5a1: "more" stopped at cursor 1, no manifest."""
    (folder / "letters.jsonl").write_text(
        '{"id": "a"}\n{"id": "b"}\n{"id": "m0"}\n', encoding="utf-8")
    (folder / "letters_checkpoint.json").write_text('{"cursor": null, "total": 3}')
    (folder / "more_checkpoint.json").write_text('{"cursor": 1, "total": 3}')


def test_an_old_shared_dataset_is_not_complete_for_a_stopped_source(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "_REGISTRY", {})
    register(Letters)
    register(More)
    old_shared(tmp_path)
    make().run(tmp_path)
    assert manifest(tmp_path)["state"] == "partial"
    assert manifest(tmp_path)["sources"]["more"] == {"state": "partial", "reason": "stopped"}


@pytest.mark.parametrize("id_field", ["id", ""])
def test_a_refresh_keeps_the_rows_of_a_source_that_is_not_imported(tmp_path, monkeypatch,
                                                                   caplog, id_field):
    monkeypatch.setattr(engine, "_REGISTRY", {})
    old_shared(tmp_path)
    old = (tmp_path / "letters.jsonl").read_bytes()
    make(edition=2, id_field=id_field).run(tmp_path, refresh=True)
    assert "of no known source" in caplog.text
    if id_field:
        assert [r["id"] for r in rows(tmp_path)] == [*"abcde", "m0"]
        assert manifest(tmp_path)["kept_rows"] == 1
    else:  # no id to merge by: the old file stays beside the new one
        assert ids(tmp_path) == "abcde"
        assert (tmp_path / "letters.jsonl.kept-1").read_bytes() == old


def test_a_source_that_fails_on_its_first_page_is_partial(tmp_path):
    class Broken(Letters):
        name = "broken"
        dataset_name = "letters"

        def fetch(self, cursor):
            raise OSError("no answer")

    make().run(tmp_path)
    with pytest.raises(OSError):
        Broken().run(tmp_path)
    assert manifest(tmp_path)["state"] == "partial"
    assert manifest(tmp_path)["sources"]["broken"] == {"state": "partial", "reason": "stopped"}


class Queries(Letters):
    """One checkpoint for each query, as a client with its own run()."""

    name = "queries"
    dataset_name = "queries"
    queries = ("one", "two")
    stop_after = None

    def sources_of_dataset(self):
        return [f"queries.{query}" for query in Queries.queries]

    def run(self, output_dir=None, *, limit=0):
        total = 0
        try:
            for query in self.queries[:self.stop_after]:
                self.name = f"queries.{query}"
                total = super().run(output_dir, limit=limit)
        finally:
            self.__dict__.pop("name", None)
        return total


def test_a_query_that_did_not_run_shows_in_the_manifest(tmp_path):
    source = Queries()
    source.stop_after = 1
    source.run(tmp_path)
    assert manifest(tmp_path, "queries")["sources"] == {
        "queries.one": {"state": "complete"},
        "queries.two": {"state": "partial", "reason": "not started"}}


def test_a_source_with_its_own_run_can_refresh(tmp_path):
    run_cli(Queries, ["--output", str(tmp_path)])
    run_cli(type("Queries", (Queries,), {"edition": 2}), ["--output", str(tmp_path), "--refresh"])
    assert {r["edition"] for r in rows(tmp_path, "queries")} == {2}
    assert manifest(tmp_path, "queries")["state"] == "complete"


def test_a_refresh_completes_when_a_removed_source_has_its_checkpoint_renamed(tmp_path):
    make(id_field="id").run(tmp_path)
    type("More", (More,), {"id_field": "id"})().run(tmp_path)
    make(edition=2, id_field="id").run(tmp_path, refresh=True)
    assert {r["edition"] for r in rows(tmp_path)} == {1}
    (tmp_path / "more_checkpoint.json").rename(tmp_path / "more_checkpoint.json.removed")
    make(edition=2, id_field="id").run(tmp_path, refresh=True)
    assert [(r["id"], r["edition"]) for r in rows(tmp_path)] == [
        *((i, 2) for i in "abcde"), ("x", 1)]
    assert manifest(tmp_path)["state"] == "complete"


def test_a_run_does_not_sync_for_each_page(tmp_path, monkeypatch):
    synced = []
    monkeypatch.setattr(os, "fsync", lambda fd: synced.append(
        Path(os.readlink(f"/proc/self/fd/{fd}")).name))
    make().run(tmp_path)
    assert sorted(synced) == ["letters.jsonl", "letters_checkpoint.json",
                              "letters_manifest.json"]


# --- the manifest ---------------------------------------------------------------

def test_the_manifest_is_partial_before_the_first_row_is_written(tmp_path, monkeypatch):
    states = []
    real = engine.append_rows

    def append(name, page, output_dir):
        states.append((manifest(tmp_path)["state"], manifest(tmp_path).get("rows")))
        return real(name, page, output_dir)
    monkeypatch.setattr(engine, "append_rows", append)
    make().run(tmp_path)
    assert states == [("partial", None)] * 3


def test_a_stopped_run_is_partial(tmp_path):
    make().run(tmp_path, limit=2)
    assert manifest(tmp_path) == {
        "dataset": "letters", "state": "partial", "rows": 2,
        "sources": {"letters": {"state": "partial", "reason": "stopped"}}}


class Failing(Letters):
    def fetch(self, cursor):
        for number in range(10):
            self.item_failed(f"https://x.test/{cursor}/{number}?api_key=DUMMY")
        return super().fetch(cursor)


def test_failed_items_are_counted_and_named_once(tmp_path):
    for folder in each_kill(tmp_path, lambda f: Failing().run(f)):
        Failing().run(folder)
        [entry] = manifest(folder)["sources"].values()
        assert (manifest(folder)["state"], entry["reason"]) == ("partial", "failed items")
        assert entry["failed"]["count"] == 30
        assert entry["failed"]["ids"] == [
            f"https://x.test/{page}/{n}?api_key=***" for page in (0, 1) for n in range(10)]


def test_a_gap_makes_the_dataset_partial(tmp_path):
    make().run(tmp_path, limit=2)
    path = tmp_path / "letters.jsonl"
    path.write_bytes(path.read_bytes().splitlines(keepends=True)[0])
    make(accept_gap=True).run(tmp_path)
    make().run(tmp_path)
    assert manifest(tmp_path)["sources"]["letters"] == {
        "state": "partial", "reason": "lost rows", "lost": 1}


class More(Letters):
    name = "more"
    dataset_name = "letters"

    def fetch(self, cursor):
        return [{"id": "x", "edition": self.edition}], None


def test_a_shared_dataset_is_complete_when_each_source_is(tmp_path):
    make().run(tmp_path, limit=2)
    More().run(tmp_path)
    assert manifest(tmp_path)["state"] == "partial"
    assert manifest(tmp_path)["sources"]["more"] == {"state": "complete"}
    make().run(tmp_path)
    assert (manifest(tmp_path)["state"], ids(tmp_path)) == ("complete", "abxcde")


def test_a_deleted_shared_dataset_is_not_complete_for_the_other_source(tmp_path):
    More().run(tmp_path)
    (tmp_path / "letters.jsonl").unlink()
    make().run(tmp_path)
    assert manifest(tmp_path)["sources"] == {
        "letters": {"state": "complete"},
        "more": {"state": "partial", "reason": "lost rows", "lost": 1}}


@pytest.mark.parametrize("with_size", [True, False])
@pytest.mark.parametrize("id_field", ["id", ""])
def test_an_old_checkpoint_continues(tmp_path, id_field, with_size):
    """The files of 0.1.5a1, and of the versions that record no size."""
    data = "".join(json.dumps({"id": i}) + "\n" for i in "ab").encode()
    (tmp_path / "letters.jsonl").write_bytes(data)
    state = {"cursor": 1, "total": 2, **({"size": len(data)} if with_size else {})}
    (tmp_path / "letters_checkpoint.json").write_text(json.dumps(state))
    assert make(id_field=id_field).run(tmp_path) == 5
    assert (ids(tmp_path), manifest(tmp_path)["state"]) == ("abcde", "complete")


def test_an_old_complete_harvest_gets_a_manifest(tmp_path):
    (tmp_path / "letters.jsonl").write_text('{"id": "a"}\n')
    (tmp_path / "letters_checkpoint.json").write_text('{"cursor": null, "total": 1, "size": 12}')
    assert make().run(tmp_path) == 1
    assert (manifest(tmp_path)["state"], manifest(tmp_path)["rows"]) == ("complete", 1)


# --- refresh --------------------------------------------------------------------

def test_a_stopped_refresh_keeps_the_old_dataset_and_continues(tmp_path):
    make().run(tmp_path)
    assert make(edition=2).run(tmp_path, refresh=True, limit=2) == 2
    assert {r["edition"] for r in rows(tmp_path)} == {1}
    assert make().run(tmp_path) == 5  # the normal run knows nothing of the refresh
    make(edition=3).run(tmp_path, refresh=True)
    assert [(r["id"], r["edition"]) for r in rows(tmp_path)] == [
        ("a", 2), ("b", 2), ("c", 3), ("d", 3), ("e", 3)]
    make(edition=4).run(tmp_path, refresh=True)
    assert {r["edition"] for r in rows(tmp_path)} == {4}


def test_a_refresh_with_failed_items_does_not_replace_and_starts_again(tmp_path):
    make().run(tmp_path)
    source = Failing()
    source.edition = 2
    source.run(tmp_path, refresh=True)
    assert {r["edition"] for r in rows(tmp_path)} == {1}
    assert ids(tmp_path / "letters.refresh") == "abcde"
    make(edition=3).run(tmp_path, refresh=True)
    assert {r["edition"] for r in rows(tmp_path)} == {3}


def test_a_refresh_without_rows_does_not_replace_and_starts_again(tmp_path):
    class Empty(Letters):
        def fetch(self, cursor):
            return [], None
    make().run(tmp_path)
    for _ in range(2):
        Empty().run(tmp_path, refresh=True)
        assert ids(tmp_path) == "abcde"
        assert manifest(tmp_path)["rows"] == 5
    make(edition=2).run(tmp_path, refresh=True)
    assert {r["edition"] for r in rows(tmp_path)} == {2}


def test_a_shared_dataset_is_replaced_when_each_source_is_refreshed(tmp_path, monkeypatch):
    make().run(tmp_path)
    More().run(tmp_path)
    (tmp_path / "letters_manifest.json").unlink()  # as 0.1.5a1 leaves it
    monkeypatch.setattr(engine, "_REGISTRY", {})
    register(Letters)
    register(More)
    make(edition=2).run(tmp_path, refresh=True)
    assert {r["edition"] for r in rows(tmp_path)} == {1}
    More().run(tmp_path, refresh=True)
    assert ids(tmp_path) == "abcdex"
    assert {r["edition"] for r in rows(tmp_path)} == {1, 2}
    assert manifest(tmp_path)["state"] == "complete"


def test_the_files_beside_the_dataset_are_collected_again(tmp_path):
    class Cached(Letters):
        def fetch(self, cursor):
            cache = self._output_dir / "cache" / "page.txt"
            cache.parent.mkdir(exist_ok=True)
            if not cache.exists():
                cache.write_text(str(self.edition))
            return super().fetch(cursor)
    Cached().run(tmp_path)
    source = Cached()
    source.edition = 2
    source.run(tmp_path, refresh=True)
    assert (tmp_path / "cache" / "page.txt").read_text() == "2"
    assert source._output_dir == tmp_path


def test_refresh_on_the_command_line(tmp_path):
    run_cli(Letters, ["--output", str(tmp_path)])
    run_cli(type("Letters", (Letters,), {"edition": 2}), ["--output", str(tmp_path), "--refresh"])
    assert {r["edition"] for r in rows(tmp_path)} == {2}

    class OwnRun(Letters):
        def run(self, output_dir=None, *, limit=0):
            return 0  # it writes on its own, with no checkpoint
    with pytest.raises(SystemExit, match="--refresh cannot tell that it is complete"):
        run_cli(OwnRun, ["--output", str(tmp_path), "--refresh"])
    assert {r["edition"] for r in rows(tmp_path)} == {2}


# --- publish --------------------------------------------------------------------

class Accepted(Exception):
    """The dataset passed the check of the manifest."""


@pytest.fixture(autouse=True)
def no_publisher_packages(monkeypatch):
    def refuse(**_):
        raise Accepted
    module = sys.modules["harvestkit.publish"]
    monkeypatch.setattr(module, "_import_deps", lambda: None)
    monkeypatch.setattr(module, "_datasets", types.SimpleNamespace(
        Value=str, Sequence=list, List=list, Features=lambda _: refuse()), raising=False)


@pytest.mark.parametrize("with_manifest", [True, False])
def test_publish_warns_and_refuses_only_when_asked(tmp_path, caplog, with_manifest):
    make().run(tmp_path, limit=2)
    if not with_manifest:  # as 0.1.5a1 leaves it
        (tmp_path / "letters_manifest.json").unlink()
    with pytest.raises(Accepted):
        publish("letters", license="cc0-1.0", output_dir=tmp_path)
    assert "letters is partial: letters: stopped" in caplog.text
    with pytest.raises(ValueError, match=r"letters is partial: letters: stopped"):
        publish("letters", license="cc0-1.0", output_dir=tmp_path, require_complete=True)
    make().run(tmp_path)
    with pytest.raises(Accepted):
        publish("letters", license="cc0-1.0", output_dir=tmp_path, require_complete=True)


def test_publish_names_the_failed_items(tmp_path):
    Failing().run(tmp_path)
    with pytest.raises(ValueError, match=r"failed items, 30 failed \(https://x.test/0/0"):
        publish("letters", dry_run=True, output_dir=tmp_path, require_complete=True)


def test_the_card_gives_the_state_of_the_dataset():
    module = sys.modules["harvestkit.publish"]
    card = module._make_dataset_card("letters", "o/r", "media-metadata", 2, {"id": "a"},
                                     license="cc0-1.0", partial="letters: stopped")
    assert "**State**: partial, the harvest did not collect all. letters: stopped" in card
    assert "**State**: complete" in module._card_with_state(card, "")
    assert module._card_with_state("Text\n", "") == "Text\n"
    assert module._card_with_state("Text\n", "a: stopped").count("**State**: partial") == 1


# --- a reply that is not the end ------------------------------------------------

class Api(engine.PaginatedJSONSource):
    name = "api"
    default_delay = 0.0


@pytest.mark.parametrize("body", [{"error": "quota"}, {"results": None},
                                  {"results": "error"}, []])
def test_a_reply_without_the_list_is_not_the_end(tmp_path, body):
    source = Api()
    source.get_json = lambda url, params=None: body
    with pytest.raises(engine.ReplyError, match="not the end"):
        source.run(tmp_path)
    assert manifest(tmp_path, "api")["state"] == "partial"


def test_an_empty_list_is_the_end_and_so_is_a_missing_key_when_the_source_says(tmp_path):
    for number, (body, says) in enumerate([({"results": []}, False), ({}, True)]):
        source = Api()
        source.missing_key_is_end = says
        source.get_json = lambda url, params=None: body
        source.run(tmp_path / str(number))
        assert manifest(tmp_path / str(number), "api")["state"] == "complete"


class Html(engine.PaginatedHTMLSource):
    name = "html"
    default_delay = 0.0
    url_template = "https://x.test/{page}"

    def parse_page(self, soup, page):
        return [{"t": li.text} for li in soup.select("ul.list li")]


@pytest.mark.parametrize("selector, pages", [
    ("", ["<p>blocked</p>"]),
    ("ul.list", ["<ul class=list><li>a</li></ul>", "<p>blocked</p>"])])
def test_a_block_page_is_not_the_end(tmp_path, monkeypatch, selector, pages):
    class Soup:
        """What Html and the engine ask of BeautifulSoup."""

        def __init__(self, html, parser):
            self.html = html

        def select(self, css):
            return [types.SimpleNamespace(text=t) for t in re.findall("<li>(.*?)</li>", self.html)]

        def select_one(self, css):
            return "<ul class=list>" in self.html or None

    monkeypatch.setitem(sys.modules, "bs4", types.SimpleNamespace(BeautifulSoup=Soup))
    source = Html()
    source.list_selector = selector
    source.get_text = lambda url, params=None: pages[int(url[-1]) - 1]
    with pytest.raises(engine.ReplyError):
        source.run(tmp_path)


# --- the documentation ------------------------------------------------------------

def test_the_example_of_the_documentation_runs(tmp_path, monkeypatch, capsys):
    text = (Path(__file__).parents[1] / "docs" / "run.md").read_text(encoding="utf-8")
    [example] = re.findall(r"```python\n(# squares\.py\n.*?)```", text, re.S)
    [output] = re.findall(r"```text\n(.*?)```", text, re.S)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(engine, "_REGISTRY", {})
    exec(compile(example, "squares.py", "exec"), {"__name__": "squares"})
    assert capsys.readouterr().out == output


def test_rows_without_an_id_do_not_grow_with_each_refresh(tmp_path):
    def source(edition, removed):
        class Some(Source):
            name = "letters"
            id_field = "id"
            default_delay = 0.0
            row_options = ()

            def fetch(self, cursor):
                rows = [{"id": "a", "v": edition}, {"id": "", "v": edition, "n": "No Id"}]
                if not removed:
                    rows += [{"id": "b"}, {"id": None, "n": "Gone"}]
                return rows, None

        return Some()

    source(1, False).run(tmp_path)
    # a folder of an older version: no checkpoint accounts for all rows
    path = tmp_path / "letters_checkpoint.json"
    ckpt = json.loads(path.read_text(encoding="utf-8"))
    del ckpt["added"]
    path.write_text(json.dumps(ckpt), encoding="utf-8")
    first = (tmp_path / "letters.jsonl").read_bytes()
    for edition in (2, 3):
        source(edition, True).run(tmp_path, refresh=True)
        assert sorted((r["id"] or "", r.get("v", 0)) for r in rows(tmp_path)) == [
            ("", edition), ("a", edition), ("b", 0)]
        assert manifest(tmp_path)["rows"] == 3
        assert manifest(tmp_path)["kept_rows"] == 1
    assert [p.name for p in tmp_path.glob("*.kept-*")] == ["letters.jsonl.kept-1"]
    assert (tmp_path / "letters.jsonl.kept-1").read_bytes() == first


def test_fewer_rows_than_the_manifest_is_partial(tmp_path, caplog):
    make().run(tmp_path)
    path = tmp_path / "letters.jsonl"
    path.write_bytes(path.read_bytes().split(b"\n", 1)[1])
    with pytest.raises(ValueError, match="4 of 5 rows"):
        publish("letters", output_dir=tmp_path, dry_run=True, require_complete=True)
    with pytest.raises(Accepted):
        publish("letters", output_dir=tmp_path, dry_run=True)
    assert "4 of 5 rows" in caplog.text
