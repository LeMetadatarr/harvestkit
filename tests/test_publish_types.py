"""Column types that harvestkit.publish gives to a dataset.

Dry runs only, with fakes in place of the ``datasets`` library: a fake
``Value`` is the name of its type and a fake ``Sequence`` is a one-item list.
"""
from __future__ import annotations

import json
import sys
import types

import pytest

from harvestkit import publish

# The package re-exports the function under the name of the module.
publish_module = sys.modules["harvestkit.publish"]


@pytest.fixture
def dry_run(tmp_path, monkeypatch):
    """Return a function that publishes rows and gives (features, rows)."""
    built = {}

    class FakeDataset:
        features = None

        @classmethod
        def from_generator(cls, gen, features):
            built.update(features=features, rows=list(gen()))
            return cls()

    monkeypatch.setattr(publish_module, "_import_deps", lambda: None)
    monkeypatch.setattr(publish_module, "_datasets", types.SimpleNamespace(
        Dataset=FakeDataset, Features=dict, Value=str, Sequence=lambda v: [v]))

    def run(rows):
        (tmp_path / "shows.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows))
        publish("shows", output_dir=tmp_path, dry_run=True)
        return built["features"], built["rows"]

    return run


def _same(value, expected):
    return type(value) is type(expected) and value == expected


@pytest.mark.parametrize("values, column_type, published", [
    ([8, 6.6, None], "float64", [8.0, 6.6, None]),
    ([8.5, 6.6], "float64", [8.5, 6.6]),
    ([True, False, None], "bool", [True, False, None]),
    ([1, 2, None], "int64", [1, 2, None]),
    ([True, 2], "int64", [1, 2]),
    (["a", 6.6, 3], "string", ["a", "6.6", "3"]),
    (["a", True], "string", ["a", "True"]),
    ([None, None], "string", [None, None]),
    ([["a"], "b", None], ["string"], [["a"], ["b"], []]),
])
def test_column_type_and_values(dry_run, values, column_type, published):
    features, rows = dry_run([{"v": v} for v in values])
    assert features == {"v": column_type}
    assert len(rows) == len(published)
    assert all(_same(r["v"], p) for r, p in zip(rows, published)), rows


def test_one_float_deep_in_a_long_file_is_kept(dry_run):
    # Row 5000 of 20000 is far from the start, the middle and the end.
    values = [7] * 20000
    values[5000] = 6.6
    features, rows = dry_run([{"rating": v} for v in values])
    assert features == {"rating": "float64"}
    assert rows[5000]["rating"] == 6.6


def test_missing_column_is_null(dry_run):
    features, rows = dry_run([{"a": 1}, {"b": 2.5}])
    assert features == {"a": "int64", "b": "float64"}
    assert rows == [{"a": 1, "b": None}, {"a": None, "b": 2.5}]
