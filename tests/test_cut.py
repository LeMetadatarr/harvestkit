"""A harvest that the site cuts short. Offline."""
import errno
import json
import os
import sys

import pytest
from test_safe_state import STEPS, Letters, each_kill, ids, manifest, rows

from harvestkit.manifest import why_partial
from harvestkit.publish import publish


class Short(Letters):
    """The site can end the catalogue after the first page."""

    name = "letters"
    site_cuts = True
    failing = False

    def fetch(self, cursor):
        if self.failing and cursor == 0:
            self.item_failed("x")
        if self.site_cuts and cursor == 1:
            self.cut_short("vowels")
            return [], None
        return super().fetch(cursor)


def make(**attributes):
    return type("Letters", (Short,), attributes)()


def checkpoint(folder, name="letters"):
    return json.loads((folder / f"{name}_checkpoint.json").read_text())


def kept(folder):
    """The ids of each kept file of the dataset."""
    return ["".join(json.loads(line)["id"] for line in path.read_text().splitlines())
            for path in sorted(folder.glob("letters.jsonl.kept-*"))]


CUT = {"state": "partial", "reason": "cut", "cut": ["vowels"]}


def test_a_cut_harvest_is_partial_and_does_not_continue(tmp_path):
    make().run(tmp_path)

    assert checkpoint(tmp_path)["cursor"] is None
    assert checkpoint(tmp_path)["cut"] == ["vowels"]
    assert manifest(tmp_path) == {"dataset": "letters", "state": "partial", "rows": 2,
                                  "sources": {"letters": CUT}}
    make(site_cuts=False).run(tmp_path)
    assert (ids(tmp_path), manifest(tmp_path)["sources"]) == ("ab", {"letters": CUT})


def test_publish_names_the_cut_and_what_to_do(tmp_path):
    make().run(tmp_path)

    with pytest.raises(ValueError) as error:
        publish("letters", dry_run=True, output_dir=tmp_path, require_complete=True)

    assert str(error.value) == (
        "the dataset letters is partial: letters: cut (vowels). The site gives no more "
        "than this, so another run cannot complete it. Harvest a narrower selection or "
        "use another source, or publish it as partial: leave out --require-complete "
        "(require_complete=False).")


def test_publish_of_a_cut_and_a_failed_item_says_complete_the_harvest(tmp_path):
    make(failing=True).run(tmp_path)

    with pytest.raises(ValueError, match=r"failed items, 1 failed \(x\), cut \(vowels\)\. "
                                         r"Complete the harvest\.$"):
        publish("letters", dry_run=True, output_dir=tmp_path, require_complete=True)


def test_a_run_after_a_cut_harvest_says_that_it_is_cut(tmp_path, caplog):
    make().run(tmp_path)
    caplog.clear()

    make().run(tmp_path)

    assert ("[letters] the site cut vowels short: 2 rows, nothing fetched. --refresh "
            "asks again and replaces the dataset") in caplog.text
    assert "already complete" not in caplog.text


def test_a_run_after_a_cut_with_a_failed_item_logs_as_before(tmp_path, caplog):
    make(failing=True).run(tmp_path)
    caplog.clear()

    make().run(tmp_path)

    assert "[letters] already complete, 2 rows, nothing fetched" in caplog.text


@pytest.mark.parametrize("row_options", [(), None])
def test_a_cut_refresh_replaces_the_dataset_and_keeps_the_old_file(tmp_path, row_options, caplog):
    make(site_cuts=False, row_options=row_options, id_field="id").run(tmp_path)
    make(row_options=row_options, id_field="id", edition=2).run(tmp_path, refresh=True)

    assert ids(tmp_path) == "ab"
    assert kept(tmp_path) == ["abcde"]
    assert not (tmp_path / "letters.refresh").exists()
    assert manifest(tmp_path) == {"dataset": "letters", "state": "partial", "rows": 2,
                                  "sources": {"letters": CUT},
                                  "kept_files": ["letters.jsonl.kept-1"]}
    assert "letters: cut (vowels)" in caplog.text

    make(row_options=row_options, id_field="id", edition=3).run(tmp_path, refresh=True)

    assert {r["edition"] for r in rows(tmp_path)} == {3}  # asked again
    assert kept(tmp_path) == ["abcde"]  # no id is missing now


def test_a_cut_refresh_that_loses_no_row_keeps_no_file(tmp_path):
    make(row_options=(), id_field="id").run(tmp_path)
    make(row_options=(), id_field="id", edition=2).run(tmp_path, refresh=True)

    assert {r["edition"] for r in rows(tmp_path)} == {2}
    assert not kept(tmp_path)


def test_a_refresh_cut_before_the_first_row_starts_again(tmp_path, monkeypatch):
    make(site_cuts=False).run(tmp_path)

    def nothing(self, cursor):
        self.cut_short("vowels")
        return [], None

    with monkeypatch.context() as patch:
        patch.setattr(Short, "fetch", nothing)
        make().run(tmp_path, refresh=True)
    assert ids(tmp_path) == "abcde"  # no rows: not a new dataset

    make(edition=2).run(tmp_path, refresh=True)

    assert (ids(tmp_path), kept(tmp_path)) == ("ab", ["abcde"])


def test_a_failed_item_with_a_cut_does_not_replace_the_dataset(tmp_path):
    make(site_cuts=False).run(tmp_path)
    make(failing=True, edition=2).run(tmp_path, refresh=True)

    assert ids(tmp_path) == "abcde" and {r["edition"] for r in rows(tmp_path)} == {1}
    entry = manifest(tmp_path / "letters.refresh")["sources"]["letters"]
    assert (entry["reason"], entry["failed"]["ids"], entry["cut"]) == (
        "failed items", ["x"], ["vowels"])

    make(edition=3).run(tmp_path, refresh=True)

    assert (ids(tmp_path), kept(tmp_path)) == ("ab", ["abcde"])


class Other(Short):
    name = "other"
    dataset_name = "letters"
    id_field = "id"
    site_cuts = False


def test_a_shared_dataset_is_replaced_when_each_source_is_complete_or_cut(tmp_path):
    make(site_cuts=False, id_field="id").run(tmp_path)
    Other().run(tmp_path)

    make(id_field="id", edition=2).run(tmp_path, refresh=True)
    assert ids(tmp_path) == "abcde"  # the other source did not run yet

    Other().run(tmp_path, refresh=True, limit=2)
    assert ids(tmp_path) == "abcde"  # it stopped

    Other().run(tmp_path, refresh=True)
    assert manifest(tmp_path)["sources"] == {"letters": CUT, "other": {"state": "complete"}}
    assert not (tmp_path / "letters.refresh").exists()


class Slow(Short):
    """Four pages; each run stops after two of them."""

    name = "slow"
    dataset_name = "letters"
    site_cuts = False

    def run(self, *args, **kwargs):
        self.asked = 0
        return super().run(*args, **kwargs)

    def fetch(self, cursor):
        self.asked += 1
        if self.asked == 3:
            raise RuntimeError("the night is over")
        return [{"id": f"s{cursor}", "edition": self.edition}], cursor + 1 if cursor < 3 else None


@pytest.mark.parametrize("site_cuts", [True, False])
def test_a_cut_source_keeps_what_its_sibling_has_collected(tmp_path, site_cuts):
    make(site_cuts=False, id_field="id").run(tmp_path)
    slow = type("Slow", (Slow,), {"id_field": "id"})
    with pytest.raises(RuntimeError):
        slow().run(tmp_path)
    slow().run(tmp_path)

    def night():
        make(site_cuts=site_cuts, id_field="id", edition=2).run(tmp_path, refresh=True)
        try:
            type("Slow", (slow,), {"edition": 2})().run(tmp_path, refresh=True)
        except RuntimeError:
            pass
        return {r["edition"] for r in rows(tmp_path)} == {2}

    assert next((number for number in range(1, 7) if night()), None) == 2
    assert "s3" in ids(tmp_path)


def test_a_log_of_a_shared_dataset_names_the_other_sources(tmp_path, caplog):
    make(id_field="id").run(tmp_path)
    Other().run(tmp_path)
    caplog.clear()

    make(id_field="id").run(tmp_path)

    assert ("--refresh asks again, and replaces the dataset when its other sources are "
            "refreshed too") in caplog.text


def test_more_than_twenty_cut_parts_are_counted(tmp_path, caplog):
    def many(self, cursor):
        for number in range(25):
            self.cut_short(f"p{number:02}")
        return [{"id": "a", "edition": 1}], None

    make(fetch=many).run(tmp_path)
    make(fetch=many).run(tmp_path)

    named = ", ".join(f"p{number:02}" for number in range(20)) + " and 5 more, 25 in all"
    assert why_partial("letters", tmp_path) == f"letters: cut ({named})"
    assert f"the site cut {named} short" in caplog.text


class One(Short):
    """A site with one entry, all of it."""

    def fetch(self, cursor):
        return [{"id": "a", "edition": 1}], None


def harvest_of_one(folder):
    type("Letters", (One,), {"row_options": (), "id_field": "id"})().run(folder)


def cut_is_told(folder):
    """A dataset with rows of the cut refresh is partial."""
    path = folder / "letters.jsonl"
    if path.exists() and '"edition": 2' in path.read_text():
        assert "cut (vowels)" in why_partial("letters", folder), folder.name


@pytest.mark.parametrize("links", [True, False])
def test_a_kill_leaves_no_cut_rows_that_read_as_complete(tmp_path, monkeypatch, links):
    if not links:
        monkeypatch.setattr(os, "link", no_hard_links)
    for folder in each_kill(tmp_path, cut_refresh, 0, harvest_of_one):
        cut_is_told(folder)


@pytest.mark.parametrize("links", [True, False])
def test_a_full_disk_leaves_no_cut_rows_that_read_as_complete(tmp_path, monkeypatch, links):
    if not links:
        monkeypatch.setattr(os, "link", no_hard_links)
    for number in range(1, 200):
        folder = tmp_path / str(number)
        folder.mkdir()
        harvest_of_one(folder)
        if not full_at(number, lambda: cut_refresh(folder)):
            return
        cut_is_told(folder)
    raise AssertionError("the run never ends")


# --- a stop at each change of the disk ----------------------------------------

def no_hard_links(*args, **kwargs):
    raise OSError(errno.EPERM, "no hard links")


class Full:
    """A file whose flush finds the disk full after a part of the data."""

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


def full_at(number, run):
    """Raise "disk full" at change *number* of *run*. False: it had fewer."""
    count = 0

    def step(real, written=None):
        def call(*args, **kwargs):
            nonlocal count
            count += 1
            if count == number:
                if written and written.name.endswith((".jsonl", ".tmp")):
                    real()
                    os.truncate(written.name, max(0, os.path.getsize(written.name) - 7))
                raise OSError(errno.ENOSPC, "disk full")
            return real(*args, **kwargs)
        return call

    with pytest.MonkeyPatch.context() as patch:
        for name in STEPS:
            patch.setattr(os, name, step(getattr(os, name)))
        patch.setattr(sys.modules["harvestkit.checkpoint"], "open",
                      lambda *a, **kw: Full(open(*a, **kw), step), raising=False)
        try:
            run()
        except OSError as exc:
            assert exc.errno == errno.ENOSPC
    return count >= number


def old_rows_are_kept(folder):
    """Each old row is in the dataset or in a kept file, whole."""
    files = [folder / "letters.jsonl", *folder.glob("letters.jsonl.kept-*")]
    assert any(path.exists() and '"edition": 1' in path.read_text()
               and len(path.read_text().splitlines()) == 5 for path in files), folder.name


def recover(folder):
    old_rows_are_kept(folder)
    make(row_options=(), id_field="id", edition=2).run(folder, refresh=True)
    old_rows_are_kept(folder)
    assert (ids(folder), kept(folder)) == ("ab", ["abcde"]), folder.name
    assert manifest(folder)["sources"] == {"letters": CUT}
    assert manifest(folder)["kept_files"] == ["letters.jsonl.kept-1"]


def complete_harvest(folder):
    make(site_cuts=False, row_options=(), id_field="id").run(folder)


def cut_refresh(folder):
    make(row_options=(), id_field="id", edition=2).run(folder, refresh=True)


@pytest.mark.parametrize("links", [True, False])
@pytest.mark.parametrize("cut", [0, 7])
def test_a_kill_in_a_cut_refresh_loses_no_row(tmp_path, monkeypatch, links, cut):
    if not links:
        monkeypatch.setattr(os, "link", no_hard_links)
    for folder in each_kill(tmp_path, cut_refresh, cut, complete_harvest):
        recover(folder)


@pytest.mark.parametrize("links", [True, False])
def test_a_full_disk_in_a_cut_refresh_loses_no_row(tmp_path, monkeypatch, links):
    if not links:
        monkeypatch.setattr(os, "link", no_hard_links)
    for number in range(1, 200):
        folder = tmp_path / str(number)
        folder.mkdir()
        complete_harvest(folder)
        if not full_at(number, lambda: cut_refresh(folder)):
            assert number > 5, "nothing was counted"
            return
        recover(folder)
    raise AssertionError("the run never ends")


@pytest.mark.parametrize("cut", [0, 7])
def test_a_kill_in_a_cut_harvest_ends_cut(tmp_path, cut):
    for folder in each_kill(tmp_path, lambda f: make(id_field="id").run(f), cut):
        assert manifest(folder).get("state") != "complete"
        make(id_field="id").run(folder)
        assert (ids(folder), manifest(folder)["sources"]) == ("ab", {"letters": CUT})
