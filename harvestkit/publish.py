"""Push a scraped JSONL file to HuggingFace as a Dataset.

Reads {output_dir}/{name}.jsonl, converts to a datasets.Dataset,
and pushes to {org}/{collection}-{name} (or --repo override).

Usage:
    python -m harvestkit.publish --name tvmaze_shows [options]

Options:
    --name NAME          Scraper name (matches JSONL filename stem)
    --output DIR         Directory containing the JSONL (default: ~/.cache/metadatarr/scrapers)
    --collection NAME    Known collection key (default: media-metadata); see COLLECTIONS
    --org ORG            HuggingFace org/namespace (default: LeData)
    --repo REPO          HuggingFace repo id override (default: {org}/{collection}-{name})
    --private            Create/keep the dataset private (default: private)
    --public             Make the dataset public
    --token TOKEN        HF token (default: reads HF_TOKEN env or huggingface-cli login)
    --dry-run            Parse + validate but don't push

Requirements:
    pip install datasets huggingface_hub
    (or: pip install harvestkit[hf])
"""

from __future__ import annotations

import argparse
import json
import os
from itertools import islice
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, Optional

from harvestkit.checkpoint import count_rows, default_output_dir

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


def _make_dataset_card(name: str, repo_id: str, collection: str, n_rows: int,
                        sample: Dict[str, Any]) -> str:
    fields = "\n".join(f"- `{k}`" for k in sample.keys())
    collection_url = f"https://huggingface.co/collections/LeData/{collection}"
    return f"""---
license: cc0-1.0
tags:
  - {collection}
  - entity-dataset
---

# {repo_id}

Rich entity dataset scraped by [harvestkit](https://github.com/LeMetadatarr/harvestkit)
scraper `{name}`.

Part of the [{collection}]({collection_url}) collection.

**Rows**: {n_rows:,}

## Fields

{fields}

## Source

Generated by a harvestkit `Source` named `{name}`. See the harvestkit repo for
the full pipeline and engine source code.
"""


def publish(
    name: str,
    *,
    collection: str = "media-metadata",
    org: str = "LeData",
    output_dir: Optional[Path] = None,
    repo_id: Optional[str] = None,
    private: bool = True,
    token: Optional[str] = None,
    dry_run: bool = False,
) -> str:
    """Publish {output_dir}/{name}.jsonl to HuggingFace.

    ``repo_id``, if given, overrides the ``collection``/``org`` derived one.
    Returns the resolved repo_id.
    """
    output_dir = output_dir or default_output_dir()
    resolved_repo_id = repo_id or resolve_repo_id(name, collection=collection, org=org)

    _import_deps()

    jsonl_path = output_dir / f"{name}.jsonl"
    if not jsonl_path.exists():
        raise FileNotFoundError(f"No JSONL file found at {jsonl_path}")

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

    card_content = _make_dataset_card(name, resolved_repo_id, collection, n_rows, sample[0])

    print(f"Pushing to {resolved_repo_id} (private={private}) …", flush=True)
    dataset.push_to_hub(
        resolved_repo_id,
        private=private,
        token=token,
        commit_message=f"{name}: {n_rows:,} rows",
    )

    # Upload dataset card
    _hf_hub.upload_file(
        path_or_fileobj=card_content.encode(),
        path_in_repo="README.md",
        repo_id=resolved_repo_id,
        repo_type="dataset",
        token=token,
        commit_message="Add dataset card",
    )

    print(f"Done. Dataset available at https://huggingface.co/datasets/{resolved_repo_id}", flush=True)
    return resolved_repo_id


def main() -> None:
    ap = argparse.ArgumentParser(description="Push scraped JSONL to HuggingFace Datasets")
    ap.add_argument("--name", required=True, help="Scraper name (JSONL stem)")
    ap.add_argument("--output", default=str(default_output_dir()))
    ap.add_argument("--collection", default="media-metadata",
                    help=f"known collection key (default: media-metadata); one of {sorted(COLLECTIONS)}")
    ap.add_argument("--org", default="LeData", help="HuggingFace org/namespace")
    ap.add_argument("--repo", default=None, help="HF repo id override (default: {org}/{collection}-{name})")
    ap.add_argument("--private", dest="private", action="store_true", default=True)
    ap.add_argument("--public", dest="private", action="store_false")
    ap.add_argument("--token", default=os.environ.get("HF_TOKEN"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    publish(
        name=args.name,
        collection=args.collection,
        org=args.org,
        output_dir=Path(args.output),
        repo_id=args.repo,
        private=args.private,
        token=args.token,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()
