"""The manifest of a dataset, and the folder of a refresh.

``{dataset}_manifest.json`` says whether the dataset is ``complete`` or
``partial``, with the state of each source that feeds it::

    {"dataset": "games", "state": "partial",
     "sources": {"games": {"state": "partial", "reason": "failed items",
                           "failed": {"count": 1, "ids": ["17"]}}},
     "rows": 5120}

The reason ``cut`` is a source that the site ended before all of its catalogue;
``cut`` names the parts. A refresh replaces the dataset also then.

A dataset that a run is writing has no ``rows``. A refresh that kept rows which
no known source wrote counts them in ``kept_rows``. Rows without an id are not
merged: the old file stays beside the new one. ``kept_files`` names the old files
that a refresh left there.

The sources of a dataset are those with a checkpoint for it, and those that
:meth:`harvestkit.engine.Source.sources_of_dataset` names.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from harvestkit.checkpoint import (
    _ckpt_path,
    _jsonl_path,
    count_rows,
    end_last_line,
    is_damaged,
    load_existing_ids,
    move_set_aside,
    read_json,
    save_checkpoint,
    set_aside,
    sync,
    write_atomic,
)

LOG = logging.getLogger("metadatarr.scrapers")

#: How many ids of failed items the checkpoint and the manifest keep.
MAX_FAILED_IDS = 20

_SUFFIX = "_checkpoint.json"


def _manifest_path(dataset: str, output_dir: Path) -> Path:
    return output_dir / f"{dataset}_manifest.json"


def read_manifest(dataset: str, output_dir: Path) -> Dict[str, Any]:
    """The manifest of *dataset*, or {} when it has none."""
    return read_json(_manifest_path(dataset, output_dir))


def _checkpoints(dataset: str, output_dir: Path,
                 feeding: Iterable[str]) -> Iterator[Tuple[str, Dict[str, Any]]]:
    """The checkpoints of *dataset*. One of an older version records no dataset:
    it counts when its name, or its name up to a dot, is in *feeding*."""
    feeding = {dataset, *feeding}
    for path in sorted(output_dir.glob(f"*{_SUFFIX}")):
        name = path.name[:-len(_SUFFIX)]
        # A damaged one is left for the run of its source.
        ckpt = {} if is_damaged(path) else read_json(path)
        owner = ckpt.get("dataset")
        if owner == dataset or (owner is None and (
                name in feeding or name.split(".")[0] in feeding)):
            yield name, ckpt


def cut_names(cut: List[str]) -> str:
    """The first names of the cut parts, and how many there are when more."""
    named = ", ".join(cut[:MAX_FAILED_IDS])
    more = len(cut) - MAX_FAILED_IDS
    return f"{named} and {more} more, {len(cut)} in all" if more > 0 else named


def _source_state(ckpt: Dict[str, Any]) -> Dict[str, Any]:
    if ckpt.get("cursor", 0) is not None:
        reason = "stopped"
    elif "failed" in ckpt:
        reason = "failed items"
    elif "lost" in ckpt:
        reason = "lost rows"
    elif "cut" in ckpt:
        reason = "cut"
    else:
        return {"state": "complete"}
    losses = {key: ckpt[key] for key in ("failed", "lost", "cut") if key in ckpt}
    return {"state": "partial", "reason": reason, **losses}


def source_states(dataset: str, output_dir: Path, feeding: Iterable[str] = (),
                  expected: Iterable[str] = ()) -> Dict[str, Dict[str, Any]]:
    """The state of each source of *dataset*. One of *expected* without a
    checkpoint did not start."""
    states = {name: _source_state(ckpt)
              for name, ckpt in _checkpoints(dataset, output_dir, feeding)}
    for name in expected:
        states.setdefault(name, {"state": "partial", "reason": "not started"})
    return dict(sorted(states.items()))


def _holds_data(path: Path) -> bool:
    """Whether *path* is a file that is not empty. A kill in :func:`set_aside`
    can leave an empty one."""
    return path.is_file() and path.stat().st_size > 0


def _write(dataset: str, sources: Dict[str, Dict[str, Any]], output_dir: Path,
           rows: Optional[int] = None, kept: int = 0) -> None:
    states = {entry["state"] for entry in sources.values()}
    manifest = {"dataset": dataset, "sources": sources,
                "state": "complete" if states == {"complete"} else "partial"}
    if rows is not None:
        manifest["rows"] = rows
    old = read_manifest(dataset, output_dir)
    if kept or old.get("kept_rows"):
        manifest["kept_rows"] = kept or old["kept_rows"]
    kept_files = [name for name in old.get("kept_files", ())
                  if _holds_data(output_dir / name)]
    if kept_files:
        manifest["kept_files"] = kept_files
    if manifest != old:
        write_atomic(_manifest_path(dataset, output_dir),
                     json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")


def report(dataset: str, output_dir: Path, feeding: Iterable[str],
           expected: Iterable[str] = (), rows: Optional[int] = None,
           carry: bool = True) -> None:
    """Write the manifest from the checkpoints.

    In the folder of a refresh, the sources that the manifest names stay, unless
    *carry* is false.
    """
    if carry and output_dir.name == refresh_dir(dataset, output_dir).name:
        expected = {*expected, *read_manifest(dataset, output_dir).get("sources", {})}
    _write(dataset, source_states(dataset, output_dir, feeding, expected), output_dir, rows)


def note_kept(dataset: str, output_dir: Path, name: str) -> None:
    """Record that the file *name* holds the rows that the dataset had."""
    old = read_manifest(dataset, output_dir)
    manifest = {"dataset": dataset, "sources": {}, **old, "state": "partial",
                "kept_files": sorted({*old.get("kept_files", ()), name})}
    manifest.pop("rows", None)
    manifest.pop("kept_rows", None)
    write_atomic(_manifest_path(dataset, output_dir),
                 json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")


def mark_started(name: str, dataset: str, output_dir: Path) -> None:
    """Record, before the first fetch, that source *name* feeds *dataset*."""
    ckpt = read_json(_ckpt_path(name, output_dir))
    if ckpt.get("dataset") != dataset:
        save_checkpoint(name, {**ckpt, "dataset": dataset}, output_dir)


def report_lost(dataset: str, name: str, output_dir: Path, feeding: Iterable[str]) -> None:
    """The dataset is empty: the other sources that wrote rows are not complete."""
    for other, ckpt in list(_checkpoints(dataset, output_dir, feeding)):
        if other != name and ckpt.get("total"):
            ckpt.pop("added", None)
            save_checkpoint(other, {**ckpt, "lost": ckpt["total"]}, output_dir)


def _all_sources(dataset: str, output_dir: Path) -> Dict[str, Dict[str, Any]]:
    """The sources of the manifest, with what the checkpoints say now, and those
    that a refresh is putting in place."""
    sources = {**read_manifest(dataset, output_dir).get("sources", {}),
               **source_states(dataset, output_dir)}
    folder = refresh_dir(dataset, output_dir)
    if not is_damaged(_manifest_path(dataset, folder)):
        done = read_manifest(dataset, folder)
        if _replaces(done):  # a stop can leave its rows beside the old manifest
            sources.update({name: entry for name, entry in done["sources"].items()
                            if entry["state"] == "partial"})
    return sources


def _replaces(manifest: Dict[str, Any]) -> bool:
    """Whether the refresh of *manifest* replaces the dataset: it has rows, and
    each of its sources is complete or cut."""
    sources = manifest.get("sources", {}).values()
    return bool(manifest.get("rows") and sources) and all(
        entry["state"] == "complete" or entry.get("reason") == "cut" for entry in sources)


def _rows_missing(dataset: str, output_dir: Path) -> bool:
    rows = read_manifest(dataset, output_dir).get("rows")
    return rows is not None and count_rows(dataset, output_dir) < rows


def only_cut(dataset: str, output_dir: Path) -> bool:
    """Whether a site that cut a source short is all that makes *dataset* partial."""
    reasons = {entry["reason"] for entry in _all_sources(dataset, output_dir).values()
               if entry["state"] == "partial"}
    return reasons == {"cut"} and not _rows_missing(dataset, output_dir)


def state_unknown(dataset: str, output_dir: Path) -> bool:
    """True when no manifest and no checkpoint says whether *dataset* is whole."""
    return not _all_sources(dataset, output_dir)


def why_partial(dataset: str, output_dir: Path, ids: bool = True) -> str:
    """Why *dataset* is not complete, or "". The checkpoints tell what an older
    version did not write in a manifest."""
    reasons = []
    if _rows_missing(dataset, output_dir):
        rows = read_manifest(dataset, output_dir)["rows"]
        reasons.append(f"the file has {count_rows(dataset, output_dir)} of {rows} rows")
    for name, entry in _all_sources(dataset, output_dir).items():
        if entry["state"] == "partial":
            text = f"{name}: {entry['reason']}"
            if "failed" in entry:
                text += f", {entry['failed']['count']} failed"
                if ids:
                    text += f" ({', '.join(entry['failed']['ids'])})"
            if "lost" in entry:
                text += f", at least {entry['lost']} rows lost"
            if "cut" in entry:
                if entry["reason"] != "cut":
                    text += ", cut"
                if ids:
                    text += f" ({cut_names(entry['cut'])})"
            reasons.append(text)
    return "; ".join(reasons)


# ---------------------------------------------------------------------------
# Refresh
# ---------------------------------------------------------------------------

def refresh_dir(dataset: str, output_dir: Path) -> Path:
    return output_dir / f"{dataset}.refresh"


def start_refresh(dataset: str, name: str, expected: Iterable[str], output_dir: Path) -> Path:
    """The folder where source *name* collects *dataset* again.

    Its manifest names each source of *expected*, so that the refresh is complete
    only when each one ran. A refresh that reached its end but could not replace
    the dataset starts again.
    """
    folder = refresh_dir(dataset, output_dir)
    if is_damaged(_manifest_path(dataset, folder)):
        LOG.warning("the manifest in %s is damaged, the folder is now %s",
                    folder.resolve(), set_aside(folder).name)
    manifest = read_manifest(dataset, folder)
    sources = manifest.get("sources", {})
    # A cut source starts again only when no other source would lose what it has.
    ended = not any(entry.get("reason") in ("stopped", "not started")
                    for entry in sources.values())
    again = ("failed items", "lost rows", *(("cut",) if ended else ()))
    failed = any(entry.get("reason") in again for source, entry in sources.items()
                 if source == name or source.startswith(f"{name}."))
    if not sources or manifest["state"] == "complete" or failed:
        # Renamed first: a stop while files are removed leaves no half refresh.
        discarded = output_dir / f"{dataset}.discarded"
        if discarded.exists():
            move_set_aside(discarded, output_dir)
            shutil.rmtree(discarded)
        if folder.exists():
            move_set_aside(folder, output_dir)
            os.replace(folder, discarded)
            shutil.rmtree(discarded)
        folder.mkdir()
    report(dataset, folder, (), expected, carry=False)
    return folder


def _row_id(line: str, id_field: str) -> Optional[str]:
    try:
        value = json.loads(line).get(id_field)
    except (ValueError, AttributeError):
        return None
    return None if value in (None, "") else str(value)


def _keep_unknown_rows(dataset: str, id_field: str, feeding: Iterable[str],
                       output_dir: Path, folder: Path,
                       sources: Dict[str, Dict[str, Any]]) -> None:
    """Keep the rows of the old dataset that no checkpoint accounts for.

    With ids, the old rows whose id the new dataset lacks are added to it. A row
    without an id cannot be matched: it is not added, and the old file is renamed
    and stays beside the new one, as for a dataset without ids.
    """
    def added(where: Path) -> int:
        return sum(ckpt.get("added", 0)
                   for _, ckpt in _checkpoints(dataset, where, feeding))

    old = _jsonl_path(dataset, output_dir)
    unknown = count_rows(dataset, output_dir) - added(output_dir)
    if unknown <= 0:
        return
    if not id_field:
        aside = set_aside(old, "kept")
        LOG.warning("%d rows of %s are of no known source; the old file is now %s",
                    unknown, old.name, aside.name)
        return
    end_last_line(dataset, folder)
    new = _jsonl_path(dataset, folder)
    ids = load_existing_ids(dataset, id_field, folder) - {""}
    blank: Counter = Counter()  # rows without an id that only the old file has
    with open(old, encoding="utf-8") as source, open(new, "a", encoding="utf-8",
                                                    newline="\n") as target:
        for line in source:
            line = line.rstrip("\n")
            if not line.strip():
                continue
            value = _row_id(line, id_field)
            if value is None:
                blank[line] += 1
            elif value not in ids:
                target.write(line + "\n")
    with open(new, encoding="utf-8") as fh:
        blank -= Counter(line.rstrip("\n") for line in fh)
    # Counted from the files, so that a second try after a stop gives the same.
    rows = count_rows(dataset, folder)
    kept = max(rows - added(folder), 0)
    _write(dataset, sources, folder, rows, kept)
    if kept:
        LOG.warning("%d rows of %s are of no known source; the refresh keeps the %d "
                    "that it did not collect", unknown, old.name, kept)
    # Rows that an earlier refresh kept are not a reason to set the file aside.
    if blank and unknown > read_manifest(dataset, output_dir).get("kept_rows", 0):
        # Last: a stop before this line does all of the above again.
        LOG.warning("%d rows of %s have no id and are not in the new dataset; the "
                    "old file is now %s", sum(blank.values()), old.name,
                    set_aside(old, "kept").name)


def _keys(path: Path, id_field: str) -> set:
    """The id of each row of *path*, or its line when it has none."""
    with open(path, encoding="utf-8", errors="surrogateescape") as fh:
        return {id_field and _row_id(line, id_field) or line.rstrip("\n")
                for line in fh if line.strip()}


def _keep_copy(path: Path) -> Path:
    """Give *path* a second name that stays. The dataset has its file until the
    new one replaces it, also when the run stops in between."""
    number = 1
    while (target := path.with_name(f"{path.name}.kept-{number}")).exists():
        if target.samefile(path):  # made before a stop
            return target
        number += 1
    try:
        os.link(path, target)
    except OSError:  # no hard links on this file system
        os.replace(path, target)
    return target


def _keep_old_files(dataset: str, id_field: str, feeding: Iterable[str],
                    output_dir: Path, folder: Path) -> None:
    """Keep each old JSONL file whose new one lacks some of its rows, unless each
    source collected both with the same options and none was cut short."""
    new = dict(_checkpoints(dataset, folder, feeding))
    old_ones = list(_checkpoints(dataset, output_dir, feeding))
    # With no checkpoint, nothing tells what the old files hold.
    if old_ones and not any("cut" in ckpt for ckpt in new.values()) and all(ckpt.get("options") is not None
                        and ckpt["options"] == new.get(name, {}).get("options")
                        for name, ckpt in old_ones):
        return
    for path in sorted(folder.rglob("*.jsonl")):
        old = output_dir / path.relative_to(folder)
        if not old.exists():
            continue
        # The rows of a sidecar have no id of their own: the whole line counts.
        field = id_field if path == _jsonl_path(dataset, folder) else ""
        lost = len(_keys(old, field) - _keys(path, field))
        if lost:
            aside = _keep_copy(old)
            LOG.warning("%d rows of %s are not in the new file; the old file is now "
                        "%s (%d bytes)", lost, old.name, aside.name, aside.stat().st_size)


def finish_refresh(dataset: str, output_dir: Path, id_field: str,
                   feeding: Iterable[str]) -> bool:
    """Put the files of a refresh in place when each source is complete or cut.
    False when there is no such refresh, or when it has no rows: that is a fault
    of the source, not a new dataset.

    The manifest goes last. While it is in the folder, a stop is not final: the
    next call moves the files that are left.
    """
    folder = refresh_dir(dataset, output_dir)
    manifest = _manifest_path(dataset, folder)
    if is_damaged(manifest):
        return False  # start_refresh sets the folder aside
    done = read_manifest(dataset, folder)
    if not _replaces(done):
        return False
    move_set_aside(folder, output_dir)
    if _jsonl_path(dataset, folder).exists():
        _keep_unknown_rows(dataset, id_field, feeding, output_dir, folder,
                           done["sources"])
    _keep_old_files(dataset, id_field, feeding, output_dir, folder)
    # each JSONL file of this refresh, also those that an earlier try has moved
    written = {f"{dataset}.jsonl", *(p.relative_to(folder).as_posix()
                                     for p in folder.rglob("*.jsonl"))}
    kept = {*done.get("kept_files", ()),
            *read_manifest(dataset, output_dir).get("kept_files", ()),
            *(p.relative_to(output_dir).as_posix()
              for name in written for p in output_dir.glob(f"{name}.kept-*"))}
    kept = sorted(name for name in kept if _holds_data(output_dir / name))
    if kept:
        write_atomic(manifest, json.dumps(
            {**read_manifest(dataset, folder), "kept_files": kept},
            ensure_ascii=False, indent=2) + "\n")
    files = [p for p in sorted(folder.rglob("*"))
             if p.is_file() and p != manifest and p.suffix != ".tmp"]
    files.sort(key=lambda p: p.name.endswith(_SUFFIX))
    sync(*files, manifest)
    for path in files:
        target = output_dir / path.relative_to(folder)
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(path, target)
    os.replace(manifest, _manifest_path(dataset, output_dir))
    shutil.rmtree(folder)
    return True
