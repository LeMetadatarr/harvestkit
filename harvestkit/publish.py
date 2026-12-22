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
    --dry-run            Parse + validate but don't push

Requirements:
    pip install datasets huggingface_hub
    (or: pip install harvestkit[hf])
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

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

_HF_LICENSES_URL = "https://huggingface.co/docs/hub/repositories-licenses"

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


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    rows.append(_coerce_row(json.loads(line)))
                except json.JSONDecodeError:
                    continue
    return rows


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
                       sample: Dict[str, Any], *, license: str,
                       license_name: Optional[str] = None,
                       license_link: Optional[str] = None,
                       source_name: Optional[str] = None,
                       source_url: Optional[str] = None,
                       attribution: Optional[str] = None) -> str:
    fields = "\n".join(f"- `{k}`" for k in sample.keys())
    collection_url = f"https://huggingface.co/collections/LeData/{collection}"

    # A JSON string is a valid YAML scalar, so free text cannot break the header.
    license_yaml = f"license: {license}"
    if license == "other":
        license_yaml += (
            f"\nlicense_name: {json.dumps(license_name, ensure_ascii=False)}"
            f"\nlicense_link: {json.dumps(license_link, ensure_ascii=False)}"
        )

    source = ""
    if source_name and source_url:
        source = f"Data from [{source_name}]({source_url}).\n\n"
    elif source_name or source_url:
        source = f"Data from {source_name or source_url}.\n\n"
    if attribution:
        source += f"{attribution}\n\n"

    return f"""---
{license_yaml}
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
) -> str:
    """Publish {output_dir}/{name}.jsonl to HuggingFace.

    ``repo_id``, if given, overrides the ``collection``/``org`` derived one.
    Returns the resolved repo_id.

    ``license`` is a Hugging Face licence id, or ``"other"`` together with
    ``license_name`` and ``license_link``. It has no default: without it a push
    raises ``ValueError`` before any upload. A dry run needs no licence.
    ``source_name``, ``source_url`` and ``attribution`` go on the dataset card.
    """
    if license or not dry_run:
        _check_license(license, license_name, license_link)

    output_dir = output_dir or default_output_dir()
    resolved_repo_id = repo_id or resolve_repo_id(name, collection=collection, org=org)

    _import_deps()

    jsonl_path = output_dir / f"{name}.jsonl"
    if not jsonl_path.exists():
        raise FileNotFoundError(f"No JSONL file found at {jsonl_path}")

    n_rows = count_rows(name, output_dir)
    print(f"Loading {n_rows:,} rows from {jsonl_path} …", flush=True)

    # Stream via generator — avoids loading all rows into RAM and lets us
    # infer schema from a representative sample before committing to arrow types.
    def _gen():
        with open(jsonl_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        yield _coerce_row(json.loads(line))
                    except Exception:
                        continue

    # Sample first 2000 rows to detect mixed-type columns, then cast all such
    # columns to string so PyArrow doesn't infer int64 then choke on str later.
    sample = []
    col_has_str: set = set()
    col_has_int: set = set()
    col_has_list: set = set()
    col_has_scalar: set = set()

    def _scan_row(r: dict) -> None:
        for k, v in r.items():
            if isinstance(v, list):
                col_has_list.add(k)
            else:
                if isinstance(v, int):
                    col_has_int.add(k)
                if isinstance(v, str):
                    col_has_str.add(k)
                if v is not None:
                    col_has_scalar.add(k)

    with open(jsonl_path, encoding="utf-8") as fh:
        for i, line in enumerate(fh):
            if i >= 2000:
                break
            if not line.strip():
                continue
            try:
                r = _coerce_row(json.loads(line))
            except Exception:
                continue
            sample.append(r)
            _scan_row(r)

    if not sample:
        raise ValueError("JSONL is empty, nothing to push.")

    mixed_cols = col_has_str & col_has_int
    # Columns that are lists in some rows but scalars in others: wrap scalars in []
    list_or_scalar_cols = col_has_list & col_has_scalar

    # Collect full key universe from sample so every yielded row has the same keys.
    all_keys: set = set()
    for r in sample:
        all_keys.update(r.keys())
    # Scan tail + middle windows to catch sparse/late columns and type mismatches.
    with open(jsonl_path, encoding="utf-8") as fh:
        lines = fh.readlines()
    total_lines = len(lines)
    mid_start = max(2000, total_lines // 2 - 1000)
    for line in lines[-2000:] + lines[mid_start:mid_start + 2000]:
        line = line.strip()
        if not line:
            continue
        try:
            r2 = json.loads(line)
            all_keys.update(r2.keys())
            _scan_row(r2)
        except Exception:
            continue
    del lines

    # Re-evaluate after all scans
    mixed_cols = col_has_str & col_has_int
    # Any column ever seen as a list must always emit a list.
    always_list_cols = col_has_list
    # Columns that were always None in every sample window: Arrow infers them as
    # null type; any actual value later breaks the cast.  Force to str.
    col_with_data = col_has_str | col_has_int | col_has_list
    null_cols = all_keys - col_with_data

    def _gen_safe():
        with open(jsonl_path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = _coerce_row(json.loads(line))
                except Exception:
                    continue
                for col in mixed_cols:
                    if col in r and r[col] is not None:
                        r[col] = str(r[col])
                for col in always_list_cols:
                    if col in r and not isinstance(r[col], list):
                        r[col] = [r[col]] if r[col] is not None else []
                # Columns that were all-None in sample windows: force to str to
                # prevent Arrow inferring null type and then failing on real values.
                for col in null_cols:
                    if col in r and r[col] is not None:
                        r[col] = str(r[col])
                # Fill missing keys with None so every row has identical schema
                for k in all_keys:
                    if k not in r:
                        r[k] = None
                yield r

    print(f"  Streaming rows (mixed-type cols: str/int={sorted(mixed_cols)}, always-list={sorted(always_list_cols)}) …", flush=True)

    # Build explicit features to avoid Arrow inferring null type for sparse columns.
    import pyarrow as _pa
    _feat_map = {}
    for k in all_keys:
        if k in always_list_cols:
            _feat_map[k] = _datasets.Sequence(_datasets.Value("string"))
        elif k in (col_has_str | null_cols):
            _feat_map[k] = _datasets.Value("string")
        elif k in col_has_int and k not in mixed_cols:
            _feat_map[k] = _datasets.Value("int64")
        else:
            _feat_map[k] = _datasets.Value("string")
    features = _datasets.Features(_feat_map)

    dataset = _datasets.Dataset.from_generator(_gen_safe, features=features)
    print(f"  Dataset schema: {dataset.features}", flush=True)

    if dry_run:
        print("--dry-run: skipping push.", flush=True)
        return resolved_repo_id

    card_content = _make_dataset_card(
        name, resolved_repo_id, collection, n_rows, sample[0],
        license=license, license_name=license_name, license_link=license_link,
        source_name=source_name, source_url=source_url, attribution=attribution,
    )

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
    )


if __name__ == "__main__":
    main()
