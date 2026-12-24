"""Push a scraped JSONL file to HuggingFace as a Dataset.

Reads {output_dir}/{name}.jsonl, converts to a datasets.Dataset,
and pushes to {org}/{collection}-{name} (or --repo override).

Usage:
    python -m harvestkit.publish --name tvmaze_shows --license cc-by-sa-4.0 [options]

Options:
    --name NAME          Scraper name (matches JSONL filename stem)
    --license ID         Hugging Face licence id of the data; a push needs it, there is no default
    --license-name NAME  Name of the licence, required with "--license other"
    --license-link URL   Link to the licence text, required with "--license other"
    --source-name NAME   Name of the upstream catalogue, for the card
    --source-url URL     Address of the upstream catalogue, for the card
    --attribution TEXT   Attribution that the source asks for, for the card
    --output DIR         Directory containing the JSONL (default: ~/.cache/metadatarr/scrapers)
    --collection NAME    Known collection key (default: media-metadata); see COLLECTIONS
    --org ORG            HuggingFace org/namespace (default: LeData)
    --repo REPO          HuggingFace repo id override (default: {org}/{collection}-{name})
    --private            Create/keep the dataset private (default: private)
    --public             Make the dataset public
    --token TOKEN        HF token (default: reads HF_TOKEN env or huggingface-cli login)
    --require-complete   Refuse a dataset that is partial, or whose state is unknown
    --dry-run            Parse + validate but don't push

Requirements:
    pip install datasets huggingface_hub
    (or: pip install harvestkit[hf])
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
from itertools import islice
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, Optional

from harvestkit.checkpoint import count_rows, default_output_dir
from harvestkit.manifest import only_cut, state_unknown, why_partial

LOG = logging.getLogger("metadatarr.scrapers")

# Lazy imports so the module can be inspected without datasets installed
_datasets = None
_hf_hub = None


#: Known collection keys -> HF repo-id name prefix (joined with the org and
#: scraper name as ``{org}/{prefix}-{name}``). Callers pick a collection
#: explicitly via :func:`publish`'s ``collection`` argument instead of the
#: old filename-substring heuristic. Add new collections here as they show up.
COLLECTIONS: Dict[str, str] = {
    "media-metadata": "media-metadata",
    "drugs-and-substances": "drugs-and-substances",
}

_HF_LICENSES_URL = "https://huggingface.co/docs/hub/repositories-licenses"

# The forms that the Hugging Face card template gives for licence "other": an id
# such as "my-license-1.0", and a URL or a LICENSE file in the dataset repo.
_LICENSE_NAME = re.compile(r"[a-z0-9]+([.-][a-z0-9]+)*")
_LICENSE_LINK = re.compile(r"https?://[!-~]+|LICENSE(\.md)?")

# The YAML header of a card.
_FRONT_MATTER = re.compile(r"---\r?\n(.*?)^---[ \t]*$", re.S | re.M)

# A licence key of a card header, with the lines of its value. Blank lines and
# comments belong to the value only when more of it follows them.
_LICENSE_KEYS = re.compile(
    r"""^(["']?)license(_name|_link)?\1[ \t]*:.*\n?"""
    r"""(?:(?:[ \t]*(?:\#.*)?\r?\n)*(?:[ \t]|-[ \t]).*\n?)*""", re.M)

#: Licence ids that Hugging Face accepts in a card, from ``_HF_LICENSES_URL``.
HF_LICENSES = frozenset("""
    apache-2.0 mit openrail bigscience-openrail-m creativeml-openrail-m
    bigscience-bloom-rail-1.0 bigcode-openrail-m afl-3.0 artistic-2.0 bsl-1.0
    bsd bsd-2-clause bsd-3-clause bsd-3-clause-clear c-uda cc cc0-1.0
    cc-by-2.0 cc-by-2.5 cc-by-3.0 cc-by-4.0 cc-by-sa-3.0 cc-by-sa-4.0
    cc-by-nc-2.0 cc-by-nc-3.0 cc-by-nc-4.0 cc-by-nd-4.0 cc-by-nc-nd-3.0
    cc-by-nc-nd-4.0 cc-by-nc-sa-2.0 cc-by-nc-sa-3.0 cc-by-nc-sa-4.0
    cdla-sharing-1.0 cdla-permissive-1.0 cdla-permissive-2.0 wtfpl ecl-2.0
    epl-1.0 epl-2.0 etalab-2.0 eupl-1.1 eupl-1.2 agpl-3.0 gfdl gpl gpl-2.0
    gpl-3.0 lgpl lgpl-2.1 lgpl-3.0 isc h-research intel-research lppl-1.3c
    ms-pl apple-ascl apple-amlr mpl-2.0 odc-by odbl openmdw-1.0 openmdw-1.1
    openrail++ osl-3.0 postgresql ofl-1.1 ncsa unlicense zlib pddl lgpl-lr
    deepfloyd-if-license fair-noncommercial-research-license llama2 llama3
    llama3.1 llama3.2 llama3.3 llama4 grok2-community gemma unknown other
""".split())


def _check_license(license: Optional[str], license_name: Optional[str],
                   license_link: Optional[str]) -> None:
    """Raise ValueError unless the caller chose a licence the card can state."""
    if not license:
        raise ValueError(
            "no licence given for the dataset. The licence depends on the terms of "
            "the source, so harvestkit does not choose one.\n"
            "Pass license=\"<id>\" (command line: --license <id>) with an id from "
            f"{_HF_LICENSES_URL}\n"
            "For any other licence, pass license=\"other\" with license_name and "
            "license_link (--license other --license-name NAME --license-link URL)."
        )
    if license not in HF_LICENSES:
        raise ValueError(
            f"{license!r} is not a Hugging Face licence id. Use an id from "
            f"{_HF_LICENSES_URL}, or \"other\" with license_name and license_link."
        )
    if license == "other":
        if not (license_name and license_link):
            raise ValueError(
                "licence 'other' needs license_name and license_link "
                "(--license-name NAME --license-link URL)."
            )
        if not _LICENSE_NAME.fullmatch(license_name):
            raise ValueError(
                f"license_name {license_name!r} is not an id such as "
                "'my-license-1.0': lower-case letters and digits, joined by '-' or '.'."
            )
        if not _LICENSE_LINK.fullmatch(license_link):
            raise ValueError(
                f"license_link {license_link!r} is not an http(s) URL without "
                "spaces, LICENSE or LICENSE.md."
            )
    elif license_name or license_link:
        raise ValueError(
            "license_name and license_link are only for licence 'other', "
            f"not for {license!r}."
        )


def _import_deps() -> None:
    global _datasets, _hf_hub
    try:
        import datasets as _d
        _datasets = _d
    except ImportError:
        raise ImportError(
            "publish requires the 'datasets' package.\n"
            "Install with: pip install datasets huggingface_hub\n"
            "or: pip install 'harvestkit[hf]'"
        )
    try:
        import huggingface_hub as _h
        _hf_hub = _h
    except ImportError:
        raise ImportError(
            "publish requires the 'huggingface_hub' package.\n"
            "Install with: pip install huggingface_hub"
        )


def _coerce_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure type consistency across rows (mixed int/str in year/id fields, etc.)."""
    _YEAR_FIELDS = {"year", "start_year", "end_year", "inception_year",
                    "dissolved_year", "copyright_year", "first_publish_year"}
    _STR_ID_FIELDS = {"soundcloud_id", "bandcamp_id", "user_id", "band_id",
                      "adb_id", "ma_id", "mb_id", "wikidata_id"}
    for k, v in row.items():
        if v is None:
            continue
        if k.endswith("_year") or k in _YEAR_FIELDS:
            try:
                row[k] = int(v)
            except (ValueError, TypeError):
                row[k] = None
        elif k in _STR_ID_FIELDS or k.endswith("_id"):
            row[k] = str(v)
    return row


def _iter_jsonl(path: Path) -> Iterator[Dict[str, Any]]:
    """Yield the coerced rows, without the lines that do not parse to one."""
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                yield _coerce_row(json.loads(line))
            except (ValueError, AttributeError, OverflowError):
                continue


def _column_types(rows: Iterable[Dict[str, Any]]) -> Dict[str, str]:
    """Map each column to ``list`` or to the Arrow type that holds all its values.

    A float anywhere in the column makes it ``float64``. A column that mixes
    text with anything else, or that has no value, is ``string``.
    """
    seen: Dict[str, set] = {}
    for row in rows:
        for k, v in row.items():
            kinds = seen.setdefault(k, set())
            if v is not None:
                kinds.add(type(v))

    types = {}
    for k, kinds in seen.items():
        if list in kinds:
            types[k] = "list"
        elif kinds == {bool}:
            types[k] = "bool"
        elif kinds and kinds <= {bool, int}:
            types[k] = "int64"
        elif kinds and kinds <= {bool, int, float}:
            types[k] = "float64"
        else:
            types[k] = "string"
    return types


_CASTS = {"bool": bool, "int64": int, "float64": float, "string": str}


def _cast(value: Any, column_type: str) -> Any:
    if column_type == "list":
        if value is None:
            return []
        return value if isinstance(value, list) else [value]
    return None if value is None else _CASTS[column_type](value)


def resolve_repo_id(name: str, *, collection: str = "media-metadata",
                    org: str = "LeData") -> str:
    """Explicit collection -> repo-id resolution.

    Replaces the old filename-substring heuristic (``_drugs`` suffix etc.)
    with a caller-supplied ``collection`` key looked up in :data:`COLLECTIONS`.
    """
    if collection not in COLLECTIONS:
        raise ValueError(
            f"unknown collection {collection!r}; known: {sorted(COLLECTIONS)}"
        )
    prefix = COLLECTIONS[collection]
    return f"{org}/{prefix}-{name.replace('_', '-')}"


def _license_yaml(license: str, license_name: Optional[str],
                  license_link: Optional[str]) -> str:
    lines = f"license: {license}"
    if license == "other":
        # A JSON string is a valid YAML scalar.
        lines += (f"\nlicense_name: {json.dumps(license_name)}"
                  f"\nlicense_link: {json.dumps(license_link)}")
    return lines


def _relicense_card(card: str, license_yaml: str) -> str:
    """Return *card* with its licence keys replaced and all else unchanged."""
    header = _FRONT_MATTER.match(card)
    if not header:
        return f"---\n{license_yaml}\n---\n\n{card}"
    kept = _LICENSE_KEYS.sub("", header.group(1))
    return f"---\n{license_yaml}\n{kept}{card[header.end(1):]}"


def _check_card(card: str, license: str, license_name: Optional[str],
                license_link: Optional[str]) -> None:
    """Raise ValueError unless a YAML parser reads the asked licence in *card*."""
    import yaml  # installed with huggingface_hub

    header = _FRONT_MATTER.match(card)
    try:
        data = yaml.safe_load(header.group(1)) if header else None
    except yaml.YAMLError as exc:
        raise ValueError(f"the header of the card does not parse, edit it first: {exc}")
    if not isinstance(data, dict):
        raise ValueError("the header of the card is not a set of keys, edit it first")
    found = [data.get(k) for k in ("license", "license_name", "license_link")]
    if found != [license, license_name, license_link]:
        raise ValueError(
            "the card would state another licence than the one asked for "
            f"(license, license_name, license_link = {found}), edit its header first"
        )


_STATE_BLOCK = re.compile(r"<!-- state -->.*?<!-- /state -->\n?", re.S)


def _state_block(partial: Optional[str]) -> str:
    """The lines of a card that give the state of the dataset. *partial* says why
    it is partial, "" is complete and None is unknown."""
    if partial is None:
        text = ("**State**: unknown. There is no record of whether the collection was finished, "
                "so rows can be missing.")
    elif partial:
        text = f"**State**: partial, the harvest did not collect all. {partial}"
    else:
        text = "**State**: complete"
    return f"<!-- state -->\n{text}\n<!-- /state -->\n"


def _card_with_state(card: str, partial: Optional[str]) -> str:
    """An existing *card* with the state. A card that never had one gets it only
    when the dataset is not known to be complete."""
    if _STATE_BLOCK.search(card):
        return _STATE_BLOCK.sub(lambda _: _state_block(partial), card, count=1)
    if partial == "":
        return card
    return f"{card.rstrip()}\n\n{_state_block(partial)}"


def _make_dataset_card(name: str, repo_id: str, collection: str, n_rows: int,
                       sample: Dict[str, Any], *, license: str,
                       license_name: Optional[str] = None,
                       license_link: Optional[str] = None,
                       source_name: Optional[str] = None,
                       source_url: Optional[str] = None,
                       attribution: Optional[str] = None,
                       partial: Optional[str] = "") -> str:
    fields = "\n".join(f"- `{k}`" for k in sample.keys())
    collection_url = f"https://huggingface.co/collections/LeData/{collection}"

    source = ""
    if source_name and source_url:
        source = f"Data from [{source_name}]({source_url}).\n\n"
    elif source_name or source_url:
        source = f"Data from {source_name or source_url}.\n\n"
    if attribution:
        source += f"{attribution}\n\n"

    return f"""---
{_license_yaml(license, license_name, license_link)}
tags:
  - {collection}
  - entity-dataset
---

# {repo_id}

Rich entity dataset scraped by [harvestkit](https://github.com/LeMetadatarr/harvestkit)
scraper `{name}`.

Part of the [{collection}]({collection_url}) collection.

**Rows**: {n_rows:,}
{"" if partial == "" else _state_block(partial)}
## Fields

{fields}

## Source

{source}Generated by a harvestkit `Source` named `{name}`. See the harvestkit repo for
the full pipeline and engine source code.
"""


def publish(
    name: str,
    *,
    license: Optional[str] = None,
    license_name: Optional[str] = None,
    license_link: Optional[str] = None,
    source_name: Optional[str] = None,
    source_url: Optional[str] = None,
    attribution: Optional[str] = None,
    collection: str = "media-metadata",
    org: str = "LeData",
    output_dir: Optional[Path] = None,
    repo_id: Optional[str] = None,
    private: bool = True,
    token: Optional[str] = None,
    dry_run: bool = False,
    require_complete: bool = False,
) -> str:
    """Publish {output_dir}/{name}.jsonl to HuggingFace.

    ``repo_id``, if given, overrides the ``collection``/``org`` derived one.
    Returns the resolved repo_id.

    ``license`` is a Hugging Face licence id, or ``"other"`` together with
    ``license_name`` and ``license_link``. It has no default: without it a push
    raises ``ValueError`` before any upload. A dry run needs no licence.
    ``source_name``, ``source_url`` and ``attribution`` go on a new dataset
    card. An existing card keeps its text: only its licence keys change.

    The card is uploaded before the data, so no data is up without a licence.

    A partial dataset is pushed with a warning, and the card says so. So is one
    with no manifest or checkpoint, as "state unknown". With ``require_complete``
    both raise ``ValueError`` before any request.
    """
    if license or not dry_run:
        _check_license(license, license_name, license_link)

    output_dir = output_dir or default_output_dir()
    resolved_repo_id = repo_id or resolve_repo_id(name, collection=collection, org=org)

    _import_deps()

    jsonl_path = output_dir / f"{name}.jsonl"
    if not jsonl_path.exists():
        raise FileNotFoundError(f"No JSONL file found at {jsonl_path}")
    reason = why_partial(name, output_dir)
    unknown = not reason and state_unknown(name, output_dir)
    if unknown:
        text = (f"the state of the dataset {name} is unknown: no manifest or checkpoint "
                "says whether it is complete")
        if require_complete:
            raise ValueError(f"{text}. To publish it anyway, leave out --require-complete "
                             "(require_complete=False).")
        LOG.warning("%s", text)
    if reason and require_complete:
        advice = "Complete the harvest."
        if only_cut(name, output_dir):
            advice = ("The site gives no more than this, so another run cannot complete "
                      "it. Harvest a narrower selection or use another source, or publish "
                      "it as partial: leave out --require-complete (require_complete=False).")
        raise ValueError(f"the dataset {name} is partial: {reason}. {advice}")
    if reason:
        LOG.warning("the dataset %s is partial: %s", name, reason)
    # no item ids in the card
    partial = None if unknown else why_partial(name, output_dir, ids=False)

    n_rows = count_rows(name, output_dir)
    print(f"Loading {n_rows:,} rows from {jsonl_path} …", flush=True)

    sample = list(islice(_iter_jsonl(jsonl_path), 1))
    if not sample:
        raise ValueError("JSONL is empty, nothing to push.")

    # Read every row for the types: a float in a row that a sample misses would
    # lose its decimals in an integer column.
    column_types = _column_types(_iter_jsonl(jsonl_path))

    def _gen():
        for row in _iter_jsonl(jsonl_path):
            # Each row has every column, so that all rows share one schema.
            yield {k: _cast(row[k], t) if k in row else None
                   for k, t in column_types.items()}

    # Explicit features: Arrow infers a null type for a sparse column.
    features = _datasets.Features({
        k: _datasets.Sequence(_datasets.Value("string")) if t == "list"
        else _datasets.Value(t)
        for k, t in column_types.items()
    })

    dataset = _datasets.Dataset.from_generator(_gen, features=features)
    print(f"  Dataset schema: {dataset.features}", flush=True)

    if dry_run:
        print("--dry-run: skipping push.", flush=True)
        return resolved_repo_id

    if _hf_hub.file_exists(resolved_repo_id, "README.md", repo_type="dataset",
                           token=token):
        old = Path(_hf_hub.hf_hub_download(
            resolved_repo_id, "README.md", repo_type="dataset", token=token))
        card_content = _card_with_state(_relicense_card(
            old.read_text(encoding="utf-8"),
            _license_yaml(license, license_name, license_link)), partial)
        if source_name or source_url or attribution:
            LOG.warning("%s already has a card, so source_name, source_url and "
                        "attribution are not written; edit the card to change them",
                        resolved_repo_id)
    else:
        card_content = _make_dataset_card(
            name, resolved_repo_id, collection, n_rows, sample[0],
            license=license, license_name=license_name, license_link=license_link,
            source_name=source_name, source_url=source_url, attribution=attribution,
            partial=partial,
        )

    _check_card(card_content, license, license_name, license_link)
    _hf_hub.create_repo(resolved_repo_id, repo_type="dataset", private=private,
                        token=token, exist_ok=True)
    # The card goes first: if its upload fails, no data is up without a licence.
    # push_to_hub keeps the licence and the text of the card that it finds.
    _hf_hub.upload_file(
        path_or_fileobj=card_content.encode(),
        path_in_repo="README.md",
        repo_id=resolved_repo_id,
        repo_type="dataset",
        token=token,
        commit_message="Update dataset card",
    )

    print(f"Pushing to {resolved_repo_id} (private={private}) …", flush=True)
    dataset.push_to_hub(
        resolved_repo_id,
        private=private,
        token=token,
        commit_message=f"{name}: {n_rows:,} rows",
    )

    print(f"Done. Dataset available at https://huggingface.co/datasets/{resolved_repo_id}", flush=True)
    return resolved_repo_id


def main() -> None:
    ap = argparse.ArgumentParser(description="Push scraped JSONL to HuggingFace Datasets")
    ap.add_argument("--name", required=True, help="Scraper name (JSONL stem)")
    ap.add_argument("--license", default=None,
                    help=f"licence id of the data, required to push; ids: {_HF_LICENSES_URL}")
    ap.add_argument("--license-name", default=None,
                    help="licence name, required with --license other")
    ap.add_argument("--license-link", default=None,
                    help="link to the licence text, required with --license other")
    ap.add_argument("--source-name", default=None, help="name of the upstream catalogue")
    ap.add_argument("--source-url", default=None, help="address of the upstream catalogue")
    ap.add_argument("--attribution", default=None,
                    help="attribution text that the source asks for")
    ap.add_argument("--output", default=str(default_output_dir()))
    ap.add_argument("--collection", default="media-metadata",
                    help=f"known collection key (default: media-metadata); one of {sorted(COLLECTIONS)}")
    ap.add_argument("--org", default="LeData", help="HuggingFace org/namespace")
    ap.add_argument("--repo", default=None, help="HF repo id override (default: {org}/{collection}-{name})")
    ap.add_argument("--private", dest="private", action="store_true", default=True)
    ap.add_argument("--public", dest="private", action="store_false")
    ap.add_argument("--token", default=os.environ.get("HF_TOKEN"))
    ap.add_argument("--require-complete", action="store_true",
                    help="refuse a dataset that is partial, or whose state is unknown")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    publish(
        name=args.name,
        license=args.license,
        license_name=args.license_name,
        license_link=args.license_link,
        source_name=args.source_name,
        source_url=args.source_url,
        attribution=args.attribution,
        collection=args.collection,
        org=args.org,
        output_dir=Path(args.output),
        repo_id=args.repo,
        private=args.private,
        token=args.token,
        dry_run=args.dry_run,
        require_complete=args.require_complete,
    )


if __name__ == "__main__":
    main()
