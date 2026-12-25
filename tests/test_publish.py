"""Tests for harvestkit.publish: repo-id routing and the licence on the card.

No network: fakes replace the ``datasets`` and ``huggingface_hub`` modules.
"""
from __future__ import annotations

import json
import logging
import sys
import types

import pytest
import yaml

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

    def hf_hub_download(repo_id, filename, **kw):
        path = tmp_path / "remote-card"
        path.write_text(calls.files[filename], encoding="utf-8")
        return str(path)

    monkeypatch.setattr(publish_module, "_import_deps", lambda: None)
    monkeypatch.setattr(publish_module, "_datasets", types.SimpleNamespace(
        Dataset=FakeDataset, Features=dict, Value=str, Sequence=list))
    monkeypatch.setattr(publish_module, "_hf_hub",
                        types.SimpleNamespace(
                            upload_file=upload_file, hf_hub_download=hf_hub_download,
                            create_repo=lambda repo_id, **kw: None,
                            file_exists=lambda repo_id, filename, **kw: filename in calls.files))
    monkeypatch.setitem(sys.modules, "pyarrow", types.ModuleType("pyarrow"))
    (tmp_path / "shows.jsonl").write_text(json.dumps({"title": "A"}) + "\n")
    (tmp_path / "shows_checkpoint.json").write_text(json.dumps({"dataset": "shows", "cursor": None}))
    return calls


def _header_text(card):
    return card.split("---\n")[1]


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
                    license_name="no-resale-1.0",
                    license_link="https://example.test/terms")
    assert _header(hub.files["README.md"])[:3] == [
        "license: other",
        'license_name: "no-resale-1.0"',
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
        "--license", "other", "--license-name", "terms",
        "--license-link", "https://example.test/terms",
        "--source-name", "Example", "--source-url", "https://example.test",
        "--attribution", "Data by Example."])
    main()
    card = hub.files["README.md"]
    assert _header(card)[:3] == ["license: other", 'license_name: "terms"',
                                 'license_link: "https://example.test/terms"']
    assert "Data from [Example](https://example.test)." in card
    assert "Data by Example." in card


def test_failed_card_upload_leaves_no_data_up(hub, monkeypatch):
    def fail(**kw):
        raise OSError("upload failed")

    monkeypatch.setattr(publish_module._hf_hub, "upload_file", fail)
    with pytest.raises(OSError):
        publish_dataset("shows", output_dir=hub.dir, license="mit")
    assert hub.pushed == []


EDITED = """---
license:
- cc0-1.0
license_name: old
license_link: https://example.test/old
tags:
- mine
---

# Edited by a person

license: this line is text
"""


def test_update_keeps_the_text_of_an_edited_card(hub, caplog):
    hub.files["README.md"] = EDITED
    publish_dataset("shows", output_dir=hub.dir, license="mit", source_name="TVmaze")
    assert hub.files["README.md"] == (
        "---\nlicense: mit\ntags:\n- mine\n---\n\n"
        "# Edited by a person\n\nlicense: this line is text\n")
    assert [r for r in caplog.records if r.levelno == logging.WARNING]


@pytest.mark.parametrize("name, link", [
    ("   ", "https://example.test/terms"),
    ("terms", "   "),
    ("ter\x7fms", "https://example.test/terms"),
    ("ter\u2028ms", "https://example.test/terms"),
    ("Terms: no resale", "https://example.test/terms"),
    ("terms", "https://example.test/\x7f"),
])
def test_other_license_rejects_a_malformed_name_or_link(hub, name, link):
    with pytest.raises(ValueError, match="license_(name|link)"):
        publish_dataset("shows", output_dir=hub.dir, license="other",
                        license_name=name, license_link=link)
    assert hub.files == {}


@pytest.mark.parametrize("header", [
    '"license": cc0-1.0\n',
    "license : cc0-1.0\n",
    "'license_name' : old\n",
    "license:\n# why\n\n- cc0-1.0\n  # more\n- apache-2.0\ntags:\n- mine\n",
])
def test_no_old_licence_survives_an_update(hub, header):
    hub.files["README.md"] = f"---\n{header}---\n\nText\n"
    publish_dataset("shows", output_dir=hub.dir, license="mit")
    data = yaml.safe_load(_header_text(hub.files["README.md"]))
    assert data.pop("tags", ["mine"]) == ["mine"]
    assert data == {"license": "mit"}


@pytest.mark.parametrize("header", [
    "{license: cc0-1.0}\n",
    "? license\n: cc0-1.0\n",
    "tags: [unclosed\n",
])
def test_a_card_that_would_state_another_licence_stops_before_any_upload(hub, header):
    card = f"---\n{header}---\n\nText\n"
    hub.files["README.md"] = card
    with pytest.raises(ValueError, match="edit"):
        publish_dataset("shows", output_dir=hub.dir, license="mit")
    assert hub.pushed == []
    assert hub.files == {"README.md": card}


def _forget_state(hub):
    (hub.dir / "shows_checkpoint.json").unlink()


@pytest.mark.parametrize("card", [None, EDITED], ids=["new-card", "old-card"])
def test_a_dataset_with_no_manifest_or_checkpoint_is_published_as_unknown(hub, caplog, card):
    _forget_state(hub)
    if card:
        hub.files["README.md"] = card
    publish_dataset("shows", output_dir=hub.dir, license="mit")
    assert hub.pushed == ["LeData/media-metadata-shows"]
    assert "**State**: unknown. There is no record of whether the collection was finished" in hub.files["README.md"]
    assert "partial" not in hub.files["README.md"]
    assert "the state of the dataset shows is unknown" in caplog.text
    assert "partial" not in caplog.text


def test_require_complete_refuses_an_unknown_state_before_any_request(hub, monkeypatch):
    _forget_state(hub)

    def request(*args, **kwargs):
        raise AssertionError("a request went out")

    monkeypatch.setattr(publish_module, "_hf_hub", types.SimpleNamespace(
        file_exists=request, hf_hub_download=request, create_repo=request, upload_file=request))
    with pytest.raises(ValueError, match="the state of the dataset shows is unknown"):
        publish_dataset("shows", output_dir=hub.dir, license="mit", require_complete=True)
    assert hub.pushed == []


def test_missing_rows_are_partial_also_when_the_manifest_names_no_source(hub):
    _forget_state(hub)
    (hub.dir / "shows_manifest.json").write_text(json.dumps({"dataset": "shows", "rows": 9}))
    publish_dataset("shows", output_dir=hub.dir, license="mit")
    assert "**State**: partial" in hub.files["README.md"]


def test_a_known_state_takes_the_place_of_unknown_on_the_card(hub):
    _forget_state(hub)
    publish_dataset("shows", output_dir=hub.dir, license="mit")
    (hub.dir / "shows_manifest.json").write_text(json.dumps(
        {"dataset": "shows", "state": "complete", "sources": {"shows": {"state": "complete"}}}))
    publish_dataset("shows", output_dir=hub.dir, license="mit", require_complete=True)
    assert "**State**: complete" in hub.files["README.md"]
    assert "unknown" not in hub.files["README.md"]
