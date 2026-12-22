"""Tests for harvestkit.publish: repo-id routing and the licence on the card.

No network: fakes replace the ``datasets`` and ``huggingface_hub`` modules.
"""
from __future__ import annotations

import json
import sys
import types

import pytest

from harvestkit import publish as publish_dataset
from harvestkit.publish import COLLECTIONS, main, resolve_repo_id

# The package re-exports the function under the name of the module.
publish_module = sys.modules["harvestkit.publish"]


def test_media_metadata_collection_routes_to_ledata_media_metadata_prefix():
    repo_id = resolve_repo_id("tvmaze_shows", collection="media-metadata")
    assert repo_id == "LeData/media-metadata-tvmaze-shows"


def test_drugs_and_substances_collection_routes_to_ledata_drugs_prefix():
    repo_id = resolve_repo_id("unified_drugs", collection="drugs-and-substances")
    assert repo_id == "LeData/drugs-and-substances-unified-drugs"


def test_default_collection_is_media_metadata():
    assert resolve_repo_id("some_source") == resolve_repo_id(
        "some_source", collection="media-metadata"
    )


def test_org_override_changes_namespace_only():
    repo_id = resolve_repo_id("tvmaze_shows", collection="media-metadata", org="Acme")
    assert repo_id == "Acme/media-metadata-tvmaze-shows"


def test_unknown_collection_rejected():
    with pytest.raises(ValueError):
        resolve_repo_id("x", collection="not-a-real-collection")


def test_known_collections_are_exactly_media_metadata_and_drugs():
    assert set(COLLECTIONS) == {"media-metadata", "drugs-and-substances"}


@pytest.fixture
def hub(tmp_path, monkeypatch):
    """A one-row harvest and a fake Hugging Face that records each call."""
    calls = types.SimpleNamespace(pushed=[], files={}, dir=tmp_path)

    class FakeDataset:
        features = "fake"

        @classmethod
        def from_generator(cls, gen, features):
            list(gen())
            return cls()

        def push_to_hub(self, repo_id, **kw):
            calls.pushed.append(repo_id)

    def upload_file(*, path_or_fileobj, path_in_repo, **kw):
        calls.files[path_in_repo] = path_or_fileobj.decode()

    monkeypatch.setattr(publish_module, "_import_deps", lambda: None)
    monkeypatch.setattr(publish_module, "_datasets", types.SimpleNamespace(
        Dataset=FakeDataset, Features=dict, Value=str, Sequence=list))
    monkeypatch.setattr(publish_module, "_hf_hub",
                        types.SimpleNamespace(upload_file=upload_file))
    monkeypatch.setitem(sys.modules, "pyarrow", types.ModuleType("pyarrow"))
    (tmp_path / "shows.jsonl").write_text(json.dumps({"title": "A"}) + "\n")
    return calls


def _header(card):
    return card.split("---\n")[1].splitlines()


def test_no_license_stops_before_any_upload(hub):
    with pytest.raises(ValueError, match="--license"):
        publish_dataset("shows", output_dir=hub.dir)
    assert hub.pushed == []
    assert hub.files == {}


def test_card_states_the_chosen_license_and_the_source(hub):
    publish_dataset("shows", output_dir=hub.dir, license="cc-by-sa-4.0",
                    source_name="TVmaze", source_url="https://www.tvmaze.com",
                    attribution="Data provided by TVmaze.com.")
    assert hub.pushed == ["LeData/media-metadata-shows"]
    card = hub.files["README.md"]
    assert _header(card)[0] == "license: cc-by-sa-4.0"
    assert "cc0" not in card
    assert "Data from [TVmaze](https://www.tvmaze.com)." in card
    assert "Data provided by TVmaze.com." in card


def test_other_license_puts_name_and_link_on_the_card(hub):
    publish_dataset("shows", output_dir=hub.dir, license="other",
                    license_name="Terms: no resale",
                    license_link="https://example.test/terms")
    assert _header(hub.files["README.md"])[:3] == [
        "license: other",
        'license_name: "Terms: no resale"',
        'license_link: "https://example.test/terms"',
    ]


@pytest.mark.parametrize("kwargs", [
    {"license": "CC BY-SA"},
    {"license": "other"},
    {"license": "other", "license_name": "Terms"},
    {"license": "other", "license_link": "https://example.test/terms"},
    {"license": "mit", "license_name": "Terms"},
])
def test_unusable_license_stops_before_any_upload(hub, kwargs):
    with pytest.raises(ValueError):
        publish_dataset("shows", output_dir=hub.dir, **kwargs)
    assert hub.pushed == []
    assert hub.files == {}


def test_dry_run_needs_no_license(hub):
    publish_dataset("shows", output_dir=hub.dir, dry_run=True)
    assert hub.pushed == []
    assert hub.files == {}


def test_command_passes_license_and_source(hub, monkeypatch):
    monkeypatch.setattr(sys, "argv", [
        "publish", "--name", "shows", "--output", str(hub.dir),
        "--license", "other", "--license-name", "Terms",
        "--license-link", "https://example.test/terms",
        "--source-name", "Example", "--source-url", "https://example.test",
        "--attribution", "Data by Example."])
    main()
    card = hub.files["README.md"]
    assert _header(card)[:3] == ["license: other", 'license_name: "Terms"',
                                 'license_link: "https://example.test/terms"']
    assert "Data from [Example](https://example.test)." in card
    assert "Data by Example." in card
