"""Shared resumable-state helpers for harvestkit bulk scrapers.

Every scraper:
  - appends rows to  {output_dir}/{name}.jsonl  (one JSON object per line)
  - saves cursor to  {output_dir}/{name}_checkpoint.json  (atomic write)

On restart the scraper calls load_checkpoint() to get its cursor, then
load_existing_ids() to rebuild the dedup-set from already-written rows.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Set

LOG = logging.getLogger("metadatarr.scrapers")

_DEFAULT_OUTPUT = Path.home() / ".cache" / "metadatarr" / "scrapers"


class MissingDataError(RuntimeError):
    """The dataset or the checkpoint holds less than was written to it."""


def default_output_dir() -> Path:
    return _DEFAULT_OUTPUT


def _jsonl_path(name: str, output_dir: Path) -> Path:
    return output_dir / f"{name}.jsonl"


def _ckpt_path(name: str, output_dir: Path) -> Path:
    return output_dir / f"{name}_checkpoint.json"


def write_atomic(path: Path, text: str) -> None:
    """Replace *path* in one step, so that a killed run leaves the old or the new file."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        fh.flush()
    os.replace(tmp, path)


def sync(*paths: Path) -> None:
    """Put the files that exist on the disk."""
    for path in paths:
        if path.is_file():
            with open(path, "rb") as fh:
                os.fsync(fh.fileno())


def is_damaged(path: Path) -> bool:
    """Whether *path* exists and is not a whole JSON object."""
    try:
        return not isinstance(json.loads(path.read_text(encoding="utf-8")), dict)
    except FileNotFoundError:
        return False
    except ValueError:
        return True


def set_aside(path: Path, why: str = "damaged") -> Path:
    """Rename *path* to a free name beside it. No file is replaced, also when
    another process takes a name at the same time."""
    if path.is_dir():
        target = _free_name(path, why)
        os.replace(path, target)
        return target
    while True:
        target = _free_name(path, why)
        try:
            try:
                os.link(path, target, follow_symlinks=False)
            except (FileExistsError, FileNotFoundError):
                raise
            except (OSError, NotImplementedError):  # no hard links here
                open(target, "xb").close()  # takes the name
                os.replace(path, target)
                return target
        except FileExistsError:
            continue
        path.unlink(missing_ok=True)
        return target


def _free_name(path: Path, why: str) -> Path:
    number = 1
    while os.path.lexists(target := path.with_name(f"{path.name}.{why}-{number}")):
        number += 1
    return target


def move_set_aside(folder: Path, output_dir: Path) -> None:
    """Move each file that was set aside in *folder* to *output_dir*, before
    *folder* is removed. None replaces a file: a taken name gets the next number."""
    for path in sorted(folder.rglob("*")):
        match = re.fullmatch(r"(.*)\.(damaged|kept)-\d+", path.name)
        if not match or not path.is_file():
            continue
        target = output_dir / path.relative_to(folder)
        if target.exists():
            target = _free_name(target.with_name(match[1]), match[2])
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(path, target)
        LOG.warning("%s is now %s", path.resolve(), target.resolve())


def read_json(path: Path) -> Dict[str, Any]:
    """The JSON object in *path*, or {} when there is none.

    A damaged file is renamed, with a warning.
    """
    if is_damaged(path):
        LOG.warning("%s is damaged, it is now %s", path.resolve(), set_aside(path).name)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


# ---------------------------------------------------------------------------
# Checkpoint load / save
# ---------------------------------------------------------------------------

def load_checkpoint(name: str, output_dir: Path) -> Dict[str, Any]:
    """Return saved checkpoint dict, or {} if none exists."""
    return read_json(_ckpt_path(name, output_dir))


def save_checkpoint(name: str, state: Dict[str, Any], output_dir: Path) -> None:
    """Atomically write checkpoint state to disk."""
    output_dir.mkdir(parents=True, exist_ok=True)
    write_atomic(_ckpt_path(name, output_dir), json.dumps(state, ensure_ascii=False))


# ---------------------------------------------------------------------------
# JSONL append
# ---------------------------------------------------------------------------

def append_rows(name: str, rows: Iterable[Dict[str, Any]], output_dir: Path) -> int:
    """Append rows to the JSONL file. Returns number of rows written."""
    output_dir.mkdir(parents=True, exist_ok=True)
    path = _jsonl_path(name, output_dir)
    count = 0
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(_line(row))
            count += 1
        # To the operating system, so that a killed run keeps the rows.
        fh.flush()
    return count


def _line(row: Dict[str, Any]) -> str:
    return json.dumps(row, ensure_ascii=False) + "\n"


def end_last_line(name: str, output_dir: Path) -> None:
    """Repair a JSONL file that a crash left without its last newline.

    A whole last row gets its newline. A part of a row is cut off, so that the
    next row does not join it.
    """
    path = _jsonl_path(name, output_dir)
    if not path.exists() or not path.stat().st_size:
        return
    with open(path, "rb+") as fh:
        fh.seek(-1, os.SEEK_END)
        if fh.read(1) == b"\n":
            return
        start, line = fh.seek(0, os.SEEK_END), b""
        while start and b"\n" not in line:
            step = min(start, 1 << 16)
            start -= step
            fh.seek(start)
            line = fh.read(step) + line
        cut = line.rfind(b"\n") + 1
        start += cut
        fh.seek(0, os.SEEK_END)
        try:
            json.loads(line[cut:])
            fh.write(b"\n")
        except ValueError:
            fh.truncate(start)


def cut_repeated_page(name: str, rows: Iterable[Dict[str, Any]], size: int,
                      output_dir: Path) -> bool:
    """Cut what follows byte *size* if it is the start of *rows* as JSONL.

    That is the page that a run appended and then did not checkpoint. Other
    bytes, such as the rows of another source in a shared dataset, stay.
    """
    path = _jsonl_path(name, output_dir)
    if not path.exists() or path.stat().st_size <= size:
        return False
    page = "".join(map(_line, rows)).encode("utf-8")
    with open(path, "rb+") as fh:
        fh.seek(size)
        if not page.startswith(fh.read(len(page) + 1)):
            return False
        fh.truncate(size)
    return True


def dataset_size(name: str, output_dir: Path) -> int:
    path = _jsonl_path(name, output_dir)
    return path.stat().st_size if path.exists() else 0


def load_existing_ids(name: str, id_field: str, output_dir: Path) -> Set[str]:
    """Read existing JSONL and return the set of already-fetched IDs."""
    path = _jsonl_path(name, output_dir)
    seen: Set[str] = set()
    if not path.exists():
        return seen
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                val = obj.get(id_field)
                if val is not None:
                    seen.add(str(val))
            except Exception:
                continue
    return seen


def tail_ids(name: str, id_field: str, size: int, output_dir: Path) -> Set[str]:
    """The ids of the rows that follow byte *size* of the JSONL file."""
    ids: Set[str] = set()
    with open(_jsonl_path(name, output_dir), "rb") as fh:
        fh.seek(size)
        for line in fh:
            try:
                val = json.loads(line).get(id_field)
            except (ValueError, AttributeError):
                continue
            if val is not None and val != "":
                ids.add(str(val))
    return ids


def has_rows(name: str, output_dir: Path) -> bool:
    """Whether the JSONL file has a row, or a part of one."""
    path = _jsonl_path(name, output_dir)
    if not path.exists():
        return False
    with open(path, "rb") as fh:
        return any(line.strip() for line in fh)


def count_rows(name: str, output_dir: Path) -> int:
    path = _jsonl_path(name, output_dir)
    if not path.exists():
        return 0
    count = 0
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                count += 1
    return count


# ---------------------------------------------------------------------------
# Rate-limit helper
# ---------------------------------------------------------------------------

class Throttle:
    """Simple per-scraper rate limiter."""

    def __init__(self, min_delay: float = 1.0):
        self.min_delay = min_delay
        self._last: float = 0.0

    def wait(self) -> None:
        elapsed = time.time() - self._last
        if elapsed < self.min_delay:
            time.sleep(self.min_delay - elapsed)
        self._last = time.time()
