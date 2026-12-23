"""The manifest of a dataset, and the folder of a refresh.

``{dataset}_manifest.json`` says whether the dataset is ``complete`` or
``partial``, with the state of each source that feeds it::

    {"dataset": "games", "state": "partial",
     "sources": {"games": {"state": "partial", "reason": "failed items",
                           "failed": {"count": 1, "ids": ["17"]}}},
     "rows": 5120}

A dataset that a run is writing has no ``rows``.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from harvestkit.checkpoint import load_checkpoint, read_json, write_atomic

#: How many ids of failed items the checkpoint and the manifest keep.
MAX_FAILED_IDS = 20


def _manifest_path(dataset: str, output_dir: Path) -> Path:
    return output_dir / f"{dataset}_manifest.json"


def read_manifest(dataset: str, output_dir: Path) -> Dict[str, Any]:
    """The manifest of *dataset*, or {} when it has none."""
    return read_json(_manifest_path(dataset, output_dir))


def _write(dataset: str, sources: Dict[str, Dict[str, Any]], output_dir: Path,
           rows: Optional[int] = None) -> None:
    states = {entry["state"] for entry in sources.values()}
    manifest = {"dataset": dataset, "sources": sources,
                "state": "complete" if states == {"complete"} else "partial"}
    if rows is not None:
        manifest["rows"] = rows
    if manifest != read_manifest(dataset, output_dir):
        write_atomic(_manifest_path(dataset, output_dir),
                     json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")


def _source_state(ckpt: Dict[str, Any]) -> Dict[str, Any]:
    if ckpt.get("cursor", 0) is not None:
        reason = "stopped"
    elif "failed" in ckpt:
        reason = "failed items"
    elif "lost" in ckpt:
        reason = "lost rows"
    else:
        return {"state": "complete"}
    losses = {key: ckpt[key] for key in ("failed", "lost") if key in ckpt}
    return {"state": "partial", "reason": reason, **losses}


def report_source(dataset: str, name: str, ckpt: Dict[str, Any], output_dir: Path,
                  rows: Optional[int] = None) -> None:
    """Write the state of source *name*, as its checkpoint gives it."""
    sources = read_manifest(dataset, output_dir).get("sources", {})
    _write(dataset, {**sources, name: _source_state(ckpt)}, output_dir, rows)


def report_lost(dataset: str, name: str, output_dir: Path) -> None:
    """The dataset is empty: the other sources that wrote rows are not complete."""
    sources = read_manifest(dataset, output_dir).get("sources", {})
    lost = {}
    for other in sources.keys() - {name}:
        rows = load_checkpoint(other, output_dir).get("total", 0)
        if rows:
            lost[other] = {"state": "partial", "reason": "lost rows", "lost": rows}
    if lost:
        _write(dataset, {**sources, **lost}, output_dir)


def why_partial(dataset: str, output_dir: Path) -> str:
    """Why *dataset* is not complete, or "".

    Without a manifest, the checkpoint of the same name tells.
    """
    sources = read_manifest(dataset, output_dir).get("sources")
    if sources is None:
        ckpt = load_checkpoint(dataset, output_dir)
        sources = {dataset: _source_state(ckpt)} if ckpt else {}
    reasons = []
    for name, entry in sources.items():
        if entry["state"] == "partial":
            text = f"{name}: {entry['reason']}"
            if "failed" in entry:
                text += f", {entry['failed']['count']} failed ({', '.join(entry['failed']['ids'])})"
            if "lost" in entry:
                text += f", at least {entry['lost']} rows lost"
            reasons.append(text)
    return "; ".join(reasons)


# ---------------------------------------------------------------------------
# Refresh
# ---------------------------------------------------------------------------

def refresh_dir(dataset: str, output_dir: Path) -> Path:
    return output_dir / f"{dataset}.refresh"


def start_refresh(dataset: str, name: str, shared: Iterable[str], output_dir: Path) -> Path:
    """The folder where source *name* collects *dataset* again.

    Its manifest names each source that feeds the dataset, so that the refresh
    is complete only when each one ran. A refresh that reached its end but could
    not replace the dataset starts again.
    """
    folder = refresh_dir(dataset, output_dir)
    manifest = read_manifest(dataset, folder)
    sources = manifest.get("sources", {})
    if not sources or manifest["state"] == "complete" or sources.get(name, {}).get("reason") in ("failed items", "lost rows"):
        # Renamed first: a stop while files are removed leaves no half refresh.
        discarded = output_dir / f"{dataset}.discarded"
        if discarded.exists():
            shutil.rmtree(discarded)
        if folder.exists():
            os.replace(folder, discarded)
            shutil.rmtree(discarded)
        folder.mkdir()
        feeding = {*read_manifest(dataset, output_dir).get("sources", {}), *shared, name}
        _write(dataset, {source: {"state": "partial", "reason": "not started"}
                         for source in sorted(feeding)}, folder)
    return folder


def finish_refresh(dataset: str, output_dir: Path) -> bool:
    """Put the files of a complete refresh in place. False when there is none,
    or when it has no rows: that is a fault of the source, not a new dataset.

    The manifest goes last. While it is in the folder, a stop is not final: the
    next call moves the files that are left.
    """
    folder = refresh_dir(dataset, output_dir)
    done = read_manifest(dataset, folder)
    if done.get("state") != "complete" or not done.get("rows"):
        return False
    manifest = _manifest_path(dataset, folder)
    for path in sorted(folder.rglob("*")):
        if path.is_file() and path != manifest and path.suffix != ".tmp":
            target = output_dir / path.relative_to(folder)
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(path, target)
    os.replace(manifest, _manifest_path(dataset, output_dir))
    shutil.rmtree(folder)
    return True
