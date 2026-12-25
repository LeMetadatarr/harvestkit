"""A dataset with rows and no checkpoint. Offline."""
from __future__ import annotations

import json

import pytest

from harvestkit import engine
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
