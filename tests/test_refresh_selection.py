"""A refresh with other options must not lose the rows of the dataset."""
import json
import logging

import pytest

from harvestkit import Source, run_cli
from harvestkit.checkpoint import append_rows


class Range(Source):
    """The ids from ``start`` to ``end``, two to a page."""

    name = "range"
    id_field = "id"
    default_delay = 0.0
    start, end = 1, 4

    @classmethod
    def add_cli_arguments(cls, parser):
        parser.add_argument("--start", type=int, default=1)
        parser.add_argument("--end", type=int, default=4)

    def configure(self, args):
        self.start, self.end = args.start, args.end

    def initial_cursor(self):
        return self.start

    def fetch(self, cursor):
        stop = min(cursor + 2, self.end + 1)
        rows = [{"id": str(n)} for n in range(cursor, stop) if n not in self.gone]
        return rows, stop if stop <= self.end else None

    gone: tuple = ()


class Declared(Range):
    row_options = ("start", "end")


class NoId(Declared):
    id_field = ""


def ids(path):
    return [json.loads(line)["id"] for line in path.read_text().splitlines()]


def cli(source, folder, *args):
    run_cli(source, ["--output", str(folder), *args])


@pytest.mark.parametrize("source", [Range, Declared, NoId])
def test_a_refresh_of_another_range_keeps_a_copy_of_the_dataset(tmp_path, source, caplog):
    cli(source, tmp_path)
    cli(source, tmp_path, "--refresh", "--start", "5", "--end", "8")

    assert ids(tmp_path / "range.jsonl") == ["5", "6", "7", "8"]
    assert ids(tmp_path / "range.jsonl.kept-1") == ["1", "2", "3", "4"]
    assert "range.jsonl.kept-1" in caplog.text


@pytest.mark.parametrize("old", [Range, Declared])
def test_a_checkpoint_without_options_keeps_a_copy(tmp_path, old):
    cli(old, tmp_path)
    path = tmp_path / "range_checkpoint.json"
    state = json.loads(path.read_text())
    state.pop("options", None)  # as an older version wrote it
    path.write_text(json.dumps(state))

    cli(Declared, tmp_path, "--refresh", "--end", "2")

    assert ids(tmp_path / "range.jsonl.kept-1") == ["1", "2", "3", "4"]


def test_a_harvest_resumed_with_other_options_keeps_a_copy(tmp_path):
    cli(Declared, tmp_path, "--limit", "2")
    cli(Declared, tmp_path, "--end", "6")  # goes on, with another end
    cli(Declared, tmp_path, "--refresh", "--end", "6", "--start", "3")

    assert ids(tmp_path / "range.jsonl.kept-1") == ["1", "2", "3", "4", "5", "6"]


@pytest.mark.parametrize("end", ["4", "6"])
def test_a_refresh_that_loses_no_row_keeps_no_copy(tmp_path, end):
    cli(Range, tmp_path)
    cli(Range, tmp_path, "--refresh", "--end", end)

    assert not list(tmp_path.glob("*.kept-*"))


def test_a_row_that_the_catalogue_lost_is_gone_for_the_same_options(tmp_path, monkeypatch):
    cli(Declared, tmp_path)
    monkeypatch.setattr(Declared, "gone", (2,))
    cli(Declared, tmp_path, "--refresh")

    assert ids(tmp_path / "range.jsonl") == ["1", "3", "4"]
    assert not list(tmp_path.glob("*.kept-*"))


def test_a_complete_harvest_says_what_a_refresh_replaces(tmp_path, caplog):
    cli(Range, tmp_path)
    with caplog.at_level(logging.WARNING):
        cli(Range, tmp_path, "--end", "8")

    assert "--refresh collects all again and replaces the dataset" in caplog.text
    assert "--output" in caplog.text


def manifest(folder):
    return json.loads((folder / "range_manifest.json").read_text())


def test_the_manifest_names_the_kept_files_and_the_warning_their_size(tmp_path, caplog):
    cli(Range, tmp_path)
    size = (tmp_path / "range.jsonl").stat().st_size
    cli(Range, tmp_path, "--refresh", "--start", "5", "--end", "8")

    assert manifest(tmp_path)["kept_files"] == ["range.jsonl.kept-1"]
    assert f"range.jsonl.kept-1 ({size} bytes)" in caplog.text

    # a later run and a later refresh that loses nothing name it still
    cli(Range, tmp_path, "--start", "5", "--end", "8")
    cli(Range, tmp_path, "--refresh", "--start", "5", "--end", "8")
    assert manifest(tmp_path)["kept_files"] == ["range.jsonl.kept-1"]


class Side(Declared):
    """Writes a second file, one row for each row of the dataset."""

    sidecars = ("side",)

    def fetch(self, cursor):
        rows, stop = super().fetch(cursor)
        append_rows("side", [{"of": row["id"]} for row in rows], self._output_dir)
        return rows, stop


def side(path):
    return [json.loads(line)["of"] for line in path.read_text().splitlines()]


def test_a_refresh_of_another_range_keeps_a_copy_of_a_sidecar(tmp_path, caplog):
    cli(Side, tmp_path)
    cli(Side, tmp_path, "--refresh", "--start", "5", "--end", "8")

    assert side(tmp_path / "side.jsonl") == ["5", "6", "7", "8"]
    assert side(tmp_path / "side.jsonl.kept-1") == ["1", "2", "3", "4"]
    assert "side.jsonl.kept-1" in caplog.text
    assert manifest(tmp_path)["kept_files"] == ["range.jsonl.kept-1", "side.jsonl.kept-1"]


def test_a_refresh_of_the_same_range_keeps_no_copy_of_a_sidecar(tmp_path, monkeypatch):
    cli(Side, tmp_path)
    monkeypatch.setattr(Side, "gone", (2,))
    cli(Side, tmp_path, "--refresh")

    assert not list(tmp_path.glob("*.kept-*"))


def test_the_manifest_names_no_file_that_the_user_deleted(tmp_path):
    cli(Side, tmp_path)
    cli(Side, tmp_path, "--refresh", "--start", "5", "--end", "8")
    (tmp_path / "side.jsonl.kept-1").unlink()

    cli(Side, tmp_path, "--start", "5", "--end", "8")
    assert manifest(tmp_path)["kept_files"] == ["range.jsonl.kept-1"]

    (tmp_path / "range.jsonl.kept-1").unlink()
    cli(Side, tmp_path, "--start", "5", "--end", "8")
    assert "kept_files" not in manifest(tmp_path)
