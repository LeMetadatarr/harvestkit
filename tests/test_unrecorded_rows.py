"""A dataset with rows and no checkpoint. Offline."""
from __future__ import annotations

import json
import os

import pytest

from harvestkit import checkpoint, engine
from harvestkit import manifest as manifest_module
from harvestkit.engine import Source

PAGES = {0: ["a", "b"], 1: ["c", "d"], 2: ["e"]}
WHOLE = list("abcde")


class Lines(Source):
    name = "lines"
    default_delay = 0.0

    def fetch(self, cursor):
        rows = [{"t": letter} for letter in PAGES[cursor]]
        return rows, cursor + 1 if cursor + 1 in PAGES else None


class Keyed(Lines):
    id_field = "t"


def letters(path):
    return [json.loads(line)["t"] for line in path.read_text(encoding="utf-8").splitlines()]


def warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]


def test_a_lost_checkpoint_gives_a_whole_harvest_and_keeps_the_old_file(tmp_path, caplog):
    Lines().run(tmp_path)
    old = (tmp_path / "lines.jsonl").read_bytes()
    (tmp_path / "lines_checkpoint.json").unlink()

    assert Lines().run(tmp_path) == 5

    assert letters(tmp_path / "lines.jsonl") == WHOLE
    assert (tmp_path / "lines.jsonl.kept-1").read_bytes() == old
    assert len(warnings(caplog)) == 1
    assert "lines.jsonl.kept-1" in warnings(caplog)[0]


@pytest.mark.parametrize("text", ['{"t": "mine"}\n', '{"t": "mi'], ids=["row", "part of a row"])
def test_rows_put_there_before_the_first_run_are_set_aside(tmp_path, text):
    (tmp_path / "lines.jsonl").write_text(text)

    assert Lines().run(tmp_path) == 5

    assert letters(tmp_path / "lines.jsonl") == WHOLE
    assert (tmp_path / "lines.jsonl.kept-1").read_text() == text


def test_a_second_loss_keeps_both_old_files(tmp_path):
    for _ in range(3):
        Lines().run(tmp_path)
        (tmp_path / "lines_checkpoint.json").unlink()

    assert sorted(p.name for p in tmp_path.glob("lines.jsonl*")) == [
        "lines.jsonl", "lines.jsonl.kept-1", "lines.jsonl.kept-2"]


def test_with_an_id_the_file_stays_and_no_row_comes_twice(tmp_path):
    (tmp_path / "lines.jsonl").write_text('{"t": "mine"}\n{"t": "a"}\n')

    assert Keyed().run(tmp_path) == 6

    assert letters(tmp_path / "lines.jsonl") == ["mine", "a", "b", "c", "d", "e"]
    assert not list(tmp_path.glob("*.kept-*"))


@pytest.mark.parametrize("text", ["", "\n\n"], ids=["empty", "blank lines"])
def test_a_file_with_no_row_stays(tmp_path, caplog, text):
    (tmp_path / "lines.jsonl").write_text(text)

    assert Lines().run(tmp_path) == 5

    assert not list(tmp_path.glob("*.kept-*"))
    assert not warnings(caplog)


def test_csv_and_parquet_files_are_not_row_files(tmp_path, caplog):
    for suffix in ("csv", "parquet"):
        (tmp_path / f"lines.{suffix}").write_text("mine")

    assert Lines().run(tmp_path) == 5

    assert (tmp_path / "lines.csv").read_text() == "mine"
    assert (tmp_path / "lines.parquet").read_text() == "mine"
    assert not list(tmp_path.glob("*.kept-*"))
    assert not warnings(caplog)


@pytest.mark.parametrize("stop_at", [0, 1])
def test_a_stopped_run_goes_on(tmp_path, stop_at):
    class Stops(Lines):
        def fetch(self, cursor):
            if cursor == stop_at:
                raise KeyboardInterrupt
            return super().fetch(cursor)

    with pytest.raises(KeyboardInterrupt):
        Stops().run(tmp_path)

    assert Lines().run(tmp_path) == 5
    assert letters(tmp_path / "lines.jsonl") == WHOLE
    assert not list(tmp_path.glob("*.kept-*"))


def test_a_second_run_at_the_same_time_sets_nothing_aside(tmp_path):
    class Overlapped(Lines):
        def fetch(self, cursor):
            if cursor == 1:
                Lines().run(tmp_path)
            return super().fetch(cursor)

    Overlapped().run(tmp_path)

    assert not list(tmp_path.glob("*.kept-*"))


def test_another_run_starts_between_the_two_looks(tmp_path, monkeypatch):
    """The other run saves its checkpoint and a row between the two looks."""
    count = engine.has_rows

    def count_then_start(dataset, output_dir):
        monkeypatch.setattr(engine, "has_rows", count)
        with pytest.raises(KeyboardInterrupt):
            Stops().run(output_dir)
        return count(dataset, output_dir)

    class Stops(Lines):
        def fetch(self, cursor):
            if cursor == 1:
                raise KeyboardInterrupt
            return super().fetch(cursor)

    monkeypatch.setattr(engine, "has_rows", count_then_start)

    Lines().run(tmp_path)

    assert not list(tmp_path.glob("*.kept-*"))


def test_the_first_run_of_a_second_source_adds_to_a_shared_file(tmp_path):
    class First(Lines):
        name = "first"
        dataset_name = "shared"

    class Second(First):
        name = "second"

    First().run(tmp_path)

    assert Second().run(tmp_path) == 10
    assert letters(tmp_path / "shared.jsonl") == WHOLE + WHOLE
    assert not list(tmp_path.glob("*.kept-*"))


def test_a_refresh_folder_without_its_checkpoint_is_collected_again(tmp_path):
    class Stops(Lines):
        def fetch(self, cursor):
            if cursor == 1:
                raise KeyboardInterrupt
            return super().fetch(cursor)

    Lines().run(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        Stops().run(tmp_path, refresh=True)
    (tmp_path / "lines.refresh" / "lines_checkpoint.json").unlink()

    assert Lines().run(tmp_path, refresh=True) == 5

    assert letters(tmp_path / "lines.jsonl") == WHOLE
    assert letters(tmp_path / "lines.jsonl.kept-1") == ["a", "b"]


class Refused(Lines):
    def fetch(self, cursor):
        raise ConnectionError("refused")


def refused(folder):
    with pytest.raises(ConnectionError):
        Refused().run(folder)


def test_old_rows_put_back_after_a_refused_run_are_not_doubled(tmp_path):
    Lines().run(tmp_path)
    (tmp_path / "lines_checkpoint.json").unlink()
    refused(tmp_path)
    (tmp_path / "lines.jsonl.kept-1").rename(tmp_path / "lines.jsonl")

    assert Lines().run(tmp_path) == 5

    assert letters(tmp_path / "lines.jsonl") == WHOLE
    assert letters(tmp_path / "lines.jsonl.kept-1") == WHOLE


def test_a_checkpoint_of_a_refused_run_of_an_earlier_release_records_no_row(tmp_path):
    (tmp_path / "lines.jsonl").write_text('{"t": "a"}\n')
    (tmp_path / "lines_checkpoint.json").write_text('{"dataset": "lines"}')

    assert Lines().run(tmp_path) == 5

    assert letters(tmp_path / "lines.jsonl") == WHOLE


def test_rows_put_there_after_a_first_refused_run_are_set_aside(tmp_path):
    refused(tmp_path)
    (tmp_path / "lines.jsonl").write_text('{"t": "mine"}\n')

    assert Lines().run(tmp_path) == 5

    assert letters(tmp_path / "lines.jsonl") == WHOLE
    assert letters(tmp_path / "lines.jsonl.kept-1") == ["mine"]


def test_a_refused_run_of_another_source_does_not_keep_the_file(tmp_path):
    class First(Lines):
        name = "first"
        dataset_name = "shared"

    class Other(Refused):
        name = "other"
        dataset_name = "shared"

    with pytest.raises(ConnectionError):
        Other().run(tmp_path)
    (tmp_path / "shared.jsonl").write_text('{"t": "mine"}\n')

    assert First().run(tmp_path) == 5


def test_a_run_killed_in_its_first_page_keeps_its_file(tmp_path, monkeypatch):
    save = engine.save_checkpoint

    def killed(name, state, output_dir):
        if "cursor" in state:
            raise KeyboardInterrupt
        save(name, state, output_dir)

    monkeypatch.setattr(engine, "save_checkpoint", killed)
    with pytest.raises(KeyboardInterrupt):
        Lines().run(tmp_path)
    monkeypatch.setattr(engine, "save_checkpoint", save)

    assert Lines().run(tmp_path) == 5

    assert letters(tmp_path / "lines.jsonl") == WHOLE
    assert not list(tmp_path.glob("*.kept-*"))


def test_the_manifest_still_names_the_kept_file_after_two_refused_runs(tmp_path):
    Lines().run(tmp_path)
    (tmp_path / "lines_checkpoint.json").unlink()

    refused(tmp_path)
    refused(tmp_path)

    manifest = json.loads((tmp_path / "lines_manifest.json").read_text())
    assert manifest["kept_files"] == ["lines.jsonl.kept-1"]
    assert manifest["state"] == "partial"


def test_a_name_taken_in_the_meantime_is_not_replaced(tmp_path, monkeypatch):
    (tmp_path / "f").write_text("mine")
    (tmp_path / "f.kept-1").write_text("theirs")
    free = checkpoint._free_name

    def late(path, why):
        monkeypatch.setattr(checkpoint, "_free_name", free)
        return tmp_path / "f.kept-1"  # free when it was looked for

    monkeypatch.setattr(checkpoint, "_free_name", late)

    assert checkpoint.set_aside(tmp_path / "f", "kept") == tmp_path / "f.kept-2"

    assert (tmp_path / "f.kept-1").read_text() == "theirs"
    assert (tmp_path / "f.kept-2").read_text() == "mine"
    assert not (tmp_path / "f").exists()


def test_a_link_as_the_dataset_file_is_renamed(tmp_path):
    (tmp_path / "elsewhere").write_text('{"t": "mine"}\n')
    (tmp_path / "lines.jsonl").symlink_to(tmp_path / "elsewhere")

    assert Lines().run(tmp_path) == 5

    assert (tmp_path / "lines.jsonl.kept-1").is_symlink()
    assert not (tmp_path / "lines.jsonl").is_symlink()
    assert (tmp_path / "elsewhere").read_text() == '{"t": "mine"}\n'


def test_the_kept_file_is_named_also_when_the_manifest_write_fails(tmp_path, caplog, monkeypatch):
    (tmp_path / "lines.jsonl").write_text('{"t": "mine"}\n')

    def full(path, text):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(manifest_module, "write_atomic", full)
    with pytest.raises(OSError):
        Lines().run(tmp_path)

    assert "lines.jsonl.kept-1" in warnings(caplog)[0]
    assert (tmp_path / "lines.jsonl.kept-1").read_text() == '{"t": "mine"}\n'


@pytest.mark.parametrize("refresh", [False, True])
def test_an_empty_kept_file_is_not_listed(tmp_path, refresh):
    Lines().run(tmp_path)
    (tmp_path / "lines.jsonl.kept-1").write_bytes(b"")  # a kill left the taken name
    record = tmp_path / "lines_manifest.json"
    listed = json.loads(record.read_text())
    record.write_text(json.dumps({**listed, "kept_files": ["lines.jsonl.kept-1"]}))

    (tmp_path / "lines_checkpoint.json").unlink()
    Lines().run(tmp_path, refresh=refresh)

    kept = json.loads(record.read_text()).get("kept_files", [])
    assert "lines.jsonl.kept-1" not in kept


@pytest.mark.parametrize("tries", [1, 3])
def test_a_refused_rename_leaves_no_empty_file(tmp_path, monkeypatch, tries):
    (tmp_path / "f").write_text("mine")

    def refuse(source, target):
        raise PermissionError(13, "in use")

    monkeypatch.setattr(os, "replace", refuse)
    for _ in range(tries):
        with pytest.raises(PermissionError):
            checkpoint.set_aside(tmp_path / "f", "kept")

    assert [p.name for p in tmp_path.iterdir()] == ["f"]
    assert (tmp_path / "f").read_text() == "mine"


def test_a_rename_that_happened_and_then_failed_keeps_the_rows(tmp_path, monkeypatch):
    (tmp_path / "f").write_text("mine")
    replace = os.replace

    def late_error(source, target):
        replace(source, target)
        raise OSError(5, "I/O error")

    monkeypatch.setattr(os, "replace", late_error)
    with pytest.raises(OSError):
        checkpoint.set_aside(tmp_path / "f", "kept")

    assert (tmp_path / "f.kept-1").read_text() == "mine"
