"""Declarative engine for harvestkit's resumable bulk scrapers.

Every scraper harvests one upstream catalogue into a JSONL dataset under
``~/.cache/metadatarr/scrapers`` (see :mod:`harvestkit.checkpoint`).
They all share the same skeleton — resume from a cursor, fetch a page, map raw
records to flat rows, dedup by an id field, append, checkpoint, throttle, repeat
— which used to be copy-pasted into ~50 near-identical files.

The engine captures that skeleton once. A concrete scraper is a :class:`Source`
that answers two questions:

* :meth:`Source.initial_cursor` — where a fresh run starts.
* :meth:`Source.fetch` — given a cursor, return ``(rows, next_cursor)``; a
  ``next_cursor`` of ``None`` means the harvest is complete.

The cursor is any JSON-serialisable value (an ``int`` skip offset, a dict of
``{range_idx, skip}``, an opaque ``next`` URL — whatever the source needs), so
both trivial offset pagination and awkward partitioned crawls fit the same loop.

Most JSON REST catalogues need nothing more than :class:`PaginatedJSONSource`:
set ``base``/``results_key``/``page_size`` and implement :meth:`map_row`. HTML
catalogues use :class:`PaginatedHTMLSource`. Anything stranger overrides
:meth:`Source.fetch` directly and still gets resume/dedup/checkpoint for free.

Run one from the command line with :func:`run_cli`; the file's ``__main__``
block is a one-liner. ``python -m harvestkit <name>`` dispatches by
registry name (see :func:`register` / :func:`get_source`).
"""
from __future__ import annotations

import argparse
import inspect
import logging
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from harvestkit.checkpoint import (
    MissingDataError,
    Throttle,
    _ckpt_path,
    _jsonl_path,
    append_rows,
    count_rows,
    cut_repeated_page,
    dataset_size,
    default_output_dir,
    end_last_line,
    has_rows,
    is_damaged,
    load_checkpoint,
    load_existing_ids,
    save_checkpoint,
    set_aside,
    sync,
    tail_ids,
)
from harvestkit.credentials import _loggable, _redact_exception, _storable, redact
from harvestkit.manifest import (
    MAX_FAILED_IDS,
    _checkpoints,
    _manifest_path,
    cut_names,
    finish_refresh,
    mark_started,
    note_kept,
    read_manifest,
    report,
    report_lost,
    source_states,
    start_refresh,
    why_partial,
)

LOG = logging.getLogger("metadatarr.scrapers")


class ReplyError(RuntimeError):
    """A reply that does not have the list of rows: an error text or a block
    page, not the end of the catalogue."""


class MissingParameterError(RuntimeError):
    """The checkpoint left a credential out of the cursor and the source does
    not add it again."""


# A cursor is any JSON-serialisable position marker. None signals "done".
Cursor = Any
Row = Dict[str, Any]
Page = Tuple[List[Row], Cursor]


class Source(ABC):
    """Base class for a resumable bulk scraper.

    Subclasses set :attr:`name` and :attr:`id_field` and implement
    :meth:`fetch`. The engine (:meth:`run`) owns everything else: loading the
    saved cursor, deduplicating against already-written rows, appending,
    checkpointing after every page, throttling, and honouring ``limit``.
    """

    #: Scraper name — the checkpoint file and the CLI/registry key. Also the
    #: default output-dataset name.
    name: str = ""
    #: Output JSONL dataset name. Defaults to :attr:`name`; set it when several
    #: scrapers feed one shared dataset but keep independent checkpoints (e.g. a
    #: broad catalogue crawler topping up another scraper's dataset).
    dataset_name: str = ""
    #: Row key used to deduplicate across pages/restarts. Empty disables dedup;
    #: rows whose value for this key is empty/None are kept (no identity).
    id_field: str = ""
    #: Default seconds between requests; overridable via ``--delay``.
    default_delay: float = 1.0
    #: Go on when the dataset holds less than the checkpoint records.
    accept_gap: bool = False
    #: Keys sit in the URL path, so mask all that follows the host in the log,
    #: the errors and the checkpoint.
    private_url: bool = False
    #: Names of this source that hold a credential in a cursor, in addition to
    #: the default list. The checkpoint leaves them out.
    secret_params: Tuple[str, ...] = ()
    #: Names, without ``.jsonl``, of other JSONL files that :meth:`fetch`
    #: appends to in ``self._output_dir``. A run repairs their last line too.
    sidecars: Tuple[str, ...] = ()
    #: Names of the attributes that select which rows are collected, such as
    #: ``("start", "end")``. A refresh with the same values drops the rows that
    #: the catalogue lost. With other values, or with None, a refresh that drops
    #: rows keeps the old file.
    row_options: Optional[Tuple[str, ...]] = None

    def __init__(self, *, delay: Optional[float] = None) -> None:
        if not self.name:
            raise ValueError(f"{type(self).__name__} must set a class-level `name`")
        self.throttle = Throttle(min_delay=self.default_delay if delay is None else delay)
        self._failed: List[str] = []
        self._cut: List[str] = []

    # -- optional CLI hooks -------------------------------------------------
    @classmethod
    def add_cli_arguments(cls, parser: argparse.ArgumentParser) -> None:
        """Register scraper-specific CLI flags. Default: none.

        Override to add options (e.g. ``--enrich``); read them back in
        :meth:`configure`.
        """

    def configure(self, args: argparse.Namespace) -> None:
        """Apply parsed CLI args from :meth:`add_cli_arguments`. Default: no-op."""

    # -- to implement -------------------------------------------------------
    def initial_cursor(self) -> Cursor:
        """Cursor a fresh (checkpoint-less) run starts from. Default: ``0``."""
        return 0

    @abstractmethod
    def fetch(self, cursor: Cursor) -> Page:
        """Fetch one page at *cursor*.

        Return ``(rows, next_cursor)``. ``rows`` are already-mapped flat dicts.
        ``next_cursor`` is where the next page lives, or ``None`` when the
        harvest is complete. Implementations should call :meth:`Throttle.wait`
        (via ``self.throttle.wait()``) around the network hit, or let a
        :class:`PaginatedJSONSource`/:class:`PaginatedHTMLSource` do it.
        """
        raise NotImplementedError

    def restore_cursor(self, cursor: Cursor, omitted: List[str]) -> Cursor:
        """The checkpoint *cursor* with the *omitted* parameters again.

        The checkpoint keeps no credential. A source with a URL cursor that
        held one overrides this: it adds its own key, or returns *cursor* as it
        is if :meth:`fetch` passes the key with each request. The default stops
        the run, so that a shorter URL is never fetched.

        With :attr:`private_url` the position itself is left out. A source
        whose rows each have an id then starts again from its first page, and
        the rows that the dataset has are dropped.
        """
        dataset = self.dataset_name or self.name
        if "path" in omitted and self.private_url and self.id_field and (
                len(self._seen - {""}) == count_rows(dataset, self._output_dir)):
            LOG.warning("[%s] the checkpoint keeps no private URL, so the harvest starts "
                        "again from its first page", self.name)
            return self.initial_cursor()
        raise MissingParameterError(
            f"[{self.name}] the checkpoint has no value for {', '.join(omitted)}, "
            f"and {type(self).__name__}.restore_cursor does not add it")

    def sources_of_dataset(self) -> Iterable[str]:
        """The names under which this source writes its dataset, when they are
        more than one: a source that changes :attr:`name` for each query names
        them all here, so that a query that did not run shows in the manifest."""
        return ()

    def _feeding(self, dataset: str) -> set:
        """The registered sources of *dataset*."""
        return {name for name, cls in _REGISTRY.items()
                if (cls.dataset_name or name) == dataset}

    def item_failed(self, item_id: Any) -> None:
        """Call this in :meth:`fetch` for an item that it leaves out because it
        could not get it. The manifest then says ``partial`` and names the item."""
        self._failed.append(redact(str(item_id), self.private_url))

    def cut_short(self, name: Any) -> None:
        """Call this in :meth:`fetch` when the site ends the part *name* of the
        catalogue before all of it, and return no next cursor for that part. The
        manifest then says ``partial``, ``cut``, and a refresh still replaces
        the dataset."""
        self._cut.append(redact(str(name), self.private_url))

    def _for_checkpoint(self, state: Dict[str, Any]) -> Dict[str, Any]:
        """*state* with no credential in its cursor, and with the names of what
        is left out."""
        if "cursor" not in state:
            return state
        omitted = set(state.get("omitted", ()))
        cursor = _storable(state["cursor"], omitted, self.secret_params, self.private_url)
        state = {**state, "cursor": cursor}
        if omitted:
            state["omitted"] = sorted(omitted)
        return state

    def _for_log(self, cursor: Cursor) -> Any:
        stored = _storable(cursor, set(), self.secret_params, self.private_url)
        return _loggable(stored, self.private_url)

    # -- engine loop --------------------------------------------------------
    def run(self, output_dir: Optional[Path] = None, *, limit: int = 0,
            refresh: bool = False) -> int:
        """Harvest until exhausted (or ``limit`` new-or-existing rows reached).

        Returns the total row count in the dataset afterwards. Safe to
        interrupt and re-run: it resumes from the last checkpoint and skips
        rows whose :attr:`id_field` was already written. A complete harvest
        returns at once, with a warning that names the files to delete to
        harvest again. A dataset with less data than the checkpoint records
        raises :class:`MissingDataError`, unless :attr:`accept_gap` is set. With
        no :attr:`id_field`, rows that no checkpoint records are renamed to
        ``<file>.kept-N`` and the harvest starts from its first page.

        With *refresh* it collects all again into a folder of its own, and
        replaces the dataset only when that is complete. The next refresh
        continues one that stopped.
        """
        output_dir = Path(output_dir or default_output_dir())
        output_dir.mkdir(parents=True, exist_ok=True)
        dataset = self.dataset_name or self.name
        if refresh:
            return self._refresh(output_dir, lambda folder, expected: self._harvest(
                dataset, folder, limit, expected))
        # A stop while the files of a complete refresh were put in place.
        finish_refresh(dataset, output_dir, self.id_field, self._feeding(dataset))
        return self._harvest(dataset, output_dir, limit)

    def _refresh(self, output_dir: Path, collect: Callable[[Path, set], int],
                 own_run: bool = False) -> int:
        """Collect all again with *collect* in a folder of its own, and replace
        the dataset when each of its sources is complete."""
        dataset = self.dataset_name or self.name
        feeding = self._feeding(dataset)
        if finish_refresh(dataset, output_dir, self.id_field, feeding):
            LOG.info("[%s] the refresh was complete, its files are now in place", self.name)
            return count_rows(dataset, output_dir)
        expected = {*source_states(dataset, output_dir, feeding), *self.sources_of_dataset()}
        # A source with its own run() may write under other names only.
        if not own_run:
            expected.add(self.name)
        folder = start_refresh(dataset, self.name, expected, output_dir)
        try:
            total = collect(folder, expected)
        except Exception:
            if own_run and not any(folder.glob("*_checkpoint.json")):
                LOG.error("[%s] --refresh cannot use the run() of this source, and the "
                          "dataset is unchanged: run it without --refresh", self.name)
            raise
        self._output_dir = output_dir
        report(dataset, folder, feeding, expected, rows=count_rows(dataset, folder),
               carry=False)
        if finish_refresh(dataset, output_dir, self.id_field, feeding):
            LOG.info("[%s] the refresh replaced the dataset", self.name)
            sources = read_manifest(dataset, output_dir)["sources"]
            if any("cut" in entry for entry in sources.values()):
                LOG.warning("[%s] the dataset is partial: %s", self.name,
                            why_partial(dataset, output_dir))
        elif own_run and not any(folder.glob("*_checkpoint.json")):
            raise SystemExit(
                f"[{self.name}] the run() of this source writes no checkpoint, so "
                "--refresh cannot tell that it is complete. The dataset is unchanged: "
                "run it without --refresh")
        else:
            open_sources = [name for name, entry in
                            read_manifest(dataset, folder)["sources"].items()
                            if entry["state"] == "partial" and entry.get("reason") != "cut"]
            LOG.warning("[%s] the old dataset stays, because the refresh in %s is not "
                        "complete for: %s. For a source that was renamed or removed, "
                        "rename its file {name}_checkpoint.json in %s and in the "
                        "refresh folder, then refresh again", self.name, folder.resolve(),
                        ", ".join(open_sources) or "it has no rows", output_dir.resolve())
        return total

    def _set_aside_damaged(self, dataset: str, output_dir: Path) -> None:
        """Rename a damaged checkpoint, so that the source starts again. A
        dataset whose rows cannot be told apart by id is renamed too."""
        checkpoint = _ckpt_path(self.name, output_dir)
        if not is_damaged(checkpoint):
            return
        data = _jsonl_path(dataset, output_dir)
        if data.exists():
            end_last_line(dataset, output_dir)
            ids = (load_existing_ids(dataset, self.id_field, output_dir) - {""}
                   if self.id_field else set())
            if len(ids) != count_rows(dataset, output_dir):
                # Before the checkpoint: a stop here must not append each row again.
                LOG.warning("[%s] the dataset is now %s, and is collected again",
                            self.name, set_aside(data, "kept").name)
        LOG.warning("[%s] %s is damaged, it is now %s; the harvest starts again from "
                    "its first page", self.name, checkpoint.resolve(),
                    set_aside(checkpoint).name)

    def _set_aside_unrecorded(self, dataset: str, output_dir: Path,
                              feeding: Iterable[str]) -> None:
        """Rename a dataset whose rows have no id and that no checkpoint records.
        That of another source keeps it: this one then adds to a shared file."""
        # Rows first: another run saves its checkpoint before it writes one.
        if self.id_field or not has_rows(dataset, output_dir):
            return
        states = [load_checkpoint(self.name, output_dir),
                  *(ckpt for _, ckpt in _checkpoints(dataset, output_dir, feeding))]
        # A run saves its position before its first row. A checkpoint without
        # one is of a run that wrote none.
        if any("cursor" in ckpt or "size" in ckpt for ckpt in states):
            return
        data = _jsonl_path(dataset, output_dir)
        shown, kept = data.resolve(), set_aside(data, "kept").name
        note_kept(dataset, output_dir, kept)
        LOG.warning("[%s] %s has rows that no checkpoint records, it is now %s; the "
                    "harvest starts from its first page", self.name, shown, kept)

    def _harvest(self, dataset: str, output_dir: Path, limit: int,
                 expected: Iterable[str] = ()) -> int:
        # Exposed so fetch() can resolve sidecar paths (cached bulk downloads,
        # sibling datasets) without re-plumbing output_dir through the cursor.
        self._output_dir = output_dir
        self._failed.clear()
        self._cut.clear()
        self._set_aside_damaged(dataset, output_dir)
        feeding = self._feeding(dataset)
        self._set_aside_unrecorded(dataset, output_dir, feeding)
        expected = {*expected, *self.sources_of_dataset()}
        # Checkpoint is keyed by `name`; the JSONL dataset by `dataset`.
        mark_started(self.name, dataset, output_dir)
        ckpt = load_checkpoint(self.name, output_dir)
        cursor = ckpt.get("cursor", self.initial_cursor())
        for file in (dataset, *self.sidecars):
            end_last_line(file, output_dir)
        seen = (load_existing_ids(dataset, self.id_field, output_dir)
                if self.id_field else set())
        # Exposed for fetch() overrides that need the full persisted id set
        # (e.g. computing a probe range over everything ever harvested), not
        # just what this process has produced. Updated in place as rows land.
        self._seen = seen
        total = count_rows(dataset, output_dir)
        ckpt = self._check_gap(ckpt, dataset, total, output_dir)
        if not total:
            report_lost(dataset, self.name, output_dir, feeding)
            ckpt.pop("added", None)
        # A saved null cursor marks a complete harvest. A restart would append
        # every row again for a source with no id_field.
        if cursor is None and "cursor" in ckpt:
            report(dataset, output_dir, feeding, expected, rows=total)
            if "cut" in ckpt and not ("failed" in ckpt or "lost" in ckpt):
                shared = len(read_manifest(dataset, output_dir)["sources"]) > 1
                LOG.warning("[%s] the site cut %s short: %d rows, nothing fetched. "
                            "--refresh asks again%s", self.name, cut_names(ckpt["cut"]),
                            total, ", and replaces the dataset when its other sources "
                            "are refreshed too" if shared else
                            " and replaces the dataset")
                return total
            stale = [_ckpt_path(self.name, output_dir)]
            if not self.id_field:
                stale.append(_jsonl_path(dataset, output_dir))
            LOG.warning("[%s] already complete, %d rows, nothing fetched. To harvest "
                        "again, move away %s. --refresh collects all again and replaces "
                        "the dataset. To keep it and collect other rows, use --output "
                        "with another folder", self.name, total,
                        " and ".join(str(f.resolve()) for f in stale))
            return total
        LOG.info("[%s] resuming: cursor=%r, %d rows already collected",
                 self.name, self._for_log(cursor), total)
        if ckpt.get("omitted"):
            cursor = self.restore_cursor(cursor, ckpt["omitted"])
            if cursor == self.initial_cursor():  # the failed items come again
                ckpt.pop("failed", None)
                ckpt.pop("cut", None)

        # "partial" before the first fetch, so that no stop leaves "complete".
        report(dataset, output_dir, feeding, expected)
        try:
            ckpt, total = self._walk(dataset, output_dir, limit, ckpt, cursor, seen, total)
            report(dataset, output_dir, feeding, expected, rows=total)
        finally:
            sync(*(_jsonl_path(name, output_dir) for name in (dataset, *self.sidecars)),
                 _ckpt_path(self.name, output_dir), _manifest_path(dataset, output_dir))
        return total

    def _walk(self, dataset: str, output_dir: Path, limit: int, ckpt: Dict[str, Any],
              cursor: Cursor, seen: set, total: int) -> Tuple[Dict[str, Any], int]:
        """Fetch and write pages from *cursor* on."""
        options = (None if self.row_options is None else
                   {name: repr(getattr(self, name)) for name in self.row_options})
        # Rows of other options in the same harvest: it has no one selection.
        if "cursor" in ckpt and ckpt.get("options") != options:
            options = None
        ckpt = {**ckpt, "options": options}
        while True:
            rows, next_cursor = self.fetch(cursor)

            # What follows the recorded size may be this page, written by a
            # run that stopped before its checkpoint: cut that copy.
            if "size" in ckpt and dataset_size(dataset, output_dir) > ckpt["size"]:
                tail = (tail_ids(dataset, self.id_field, ckpt["size"], output_dir)
                        if self.id_field else set())
                if cut_repeated_page(dataset, self._fresh(rows, seen - tail),
                                     ckpt["size"], output_dir):
                    seen -= tail
                    total = count_rows(dataset, output_dir)
            fresh = self._fresh(rows, seen)
            if self.id_field:
                seen.update(str(r[self.id_field]) for r in fresh
                            if r.get(self.id_field) not in (None, ""))
            # Record where this page starts before it is written.
            save_checkpoint(self.name, self._for_checkpoint(
                {**ckpt, "dataset": dataset, "size": dataset_size(dataset, output_dir)}),
                output_dir)

            if fresh:
                total += append_rows(dataset, fresh, output_dir)
            # Checkpoint the *next* cursor so a restart doesn't re-fetch this page.
            ckpt = {**self._losses(ckpt), "cursor": next_cursor, "total": total,
                    "size": dataset_size(dataset, output_dir), "dataset": dataset,
                    "added": ckpt.get("added", 0) + len(fresh), "options": options}
            save_checkpoint(self.name, self._for_checkpoint(ckpt), output_dir)
            LOG.info("[%s] cursor=%r -> +%d rows (total=%d)",
                     self.name, self._for_log(cursor), len(fresh), total)

            if limit and total >= limit:
                LOG.info("[%s] limit %d reached", self.name, limit)
                return ckpt, total
            if next_cursor is None:
                LOG.info("[%s] reached the end — %d rows", self.name, total)
                return ckpt, total
            cursor = next_cursor

    def _check_gap(self, ckpt: Dict[str, Any], dataset: str, total: int,
                   output_dir: Path) -> Dict[str, Any]:
        """Stop when the dataset holds less than *ckpt* records, or record the gap."""
        size = dataset_size(dataset, output_dir)
        lost_rows = max(0, ckpt.get("total", 0) - total)
        lost_bytes = max(0, ckpt.get("size", 0) - size)
        if not (lost_rows or lost_bytes):
            return ckpt
        if not self.accept_gap:
            files = (f"{_jsonl_path(dataset, output_dir).resolve()} and "
                     f"{_ckpt_path(self.name, output_dir).resolve()}")
            raise MissingDataError(
                f"[{self.name}] the dataset lacks data that the checkpoint records: "
                f"{lost_rows} rows, {lost_bytes} bytes. To start again, move away "
                f"{files}. To go on with the gap, pass --accept-gap "
                "(in Python, set accept_gap = True).")
        LOG.warning("[%s] going on with a gap of %d rows, %d bytes",
                    self.name, lost_rows, lost_bytes)
        ckpt = {**ckpt, "total": total, "size": size,
                "lost": ckpt.get("lost", 0) + max(lost_rows, 1)}
        save_checkpoint(self.name, self._for_checkpoint(ckpt), output_dir)
        return ckpt

    def _losses(self, ckpt: Dict[str, Any]) -> Dict[str, Any]:
        """What the harvest lacks so far: the gap, and the failed items and cut
        parts with those of the page that was just fetched."""
        losses = {"lost": ckpt["lost"]} if "lost" in ckpt else {}
        cut = list(dict.fromkeys([*ckpt.get("cut", ()), *self._cut]))
        self._cut.clear()
        if cut:
            losses["cut"] = cut
        failed = ckpt.get("failed", {"count": 0, "ids": []})
        if self._failed:
            failed = {"count": failed["count"] + len(self._failed),
                      "ids": [*failed["ids"], *self._failed][:MAX_FAILED_IDS]}
            self._failed.clear()
        return {**losses, "failed": failed} if failed["count"] else losses

    def _fresh(self, rows: List[Row], seen: set) -> List[Row]:
        """The rows of a page whose id is not in *seen* or earlier in the page.

        A row with no id has no identity, so it is always kept.
        """
        if not self.id_field:
            return list(rows)
        known, fresh = set(), []
        for r in rows:
            val = r.get(self.id_field)
            if val is not None and val != "":
                if str(val) in seen or str(val) in known:
                    continue
                known.add(str(val))
            fresh.append(r)
        return fresh


# ---------------------------------------------------------------------------
# HTTP mixin — one shared session policy for every networked source.
# ---------------------------------------------------------------------------

class _HttpMixin:
    """Lazy shared HTTP session with a sensible default header set.

    ``requests_session_factory`` lets a source swap in an
    ``unblock_requests`` Cloudflare session (or a test double) without
    changing the fetch code.
    """

    user_agent: str = "harvestkit/1.0 (+https://github.com/LeMetadatarr/harvestkit)"
    accept: str = "application/json"
    timeout: int = 30
    #: Network retries per request before giving up. Backoff is linear:
    #: ``backoff_base * attempt`` seconds.
    max_retries: int = 4
    backoff_base: float = 10.0

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._session = None

    def session(self):
        if self._session is None:
            import requests
            s = requests.Session()
            s.headers.update({"User-Agent": self.user_agent, "Accept": self.accept})
            self._session = s
        return self._session

    def _request(self, url: str, params: Optional[Dict[str, Any]]):
        for attempt in range(1, self.max_retries + 1):
            self.throttle.wait()
            try:
                r = self.session().get(url, params=params, timeout=self.timeout)
                r.raise_for_status()
                return r
            except Exception as exc:  # network/HTTP error — retry with backoff
                _redact_exception(exc, self.private_url)
                if attempt == self.max_retries:
                    raise
                wait = self.backoff_base * attempt
                LOG.warning("[%s] %s (attempt %d/%d) — retrying in %.0fs",
                            self.name, exc, attempt, self.max_retries, wait)
                time.sleep(wait)

    def get_json(self, url: str, params: Optional[Dict[str, Any]] = None) -> Any:
        return self._request(url, params).json()

    def get_text(self, url: str, params: Optional[Dict[str, Any]] = None) -> str:
        return self._request(url, params).text


# ---------------------------------------------------------------------------
# Declarative JSON pagination — the common case.
# ---------------------------------------------------------------------------

def deep_get(obj: Any, path: str) -> Any:
    """Follow a dotted key path into nested dicts; return None on any miss."""
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


class PaginatedJSONSource(_HttpMixin, Source):
    """Offset-paginated JSON REST catalogue.

    Set :attr:`base`, :attr:`results_key` (dotted path to the record list),
    and :attr:`page_size`; implement :meth:`map_row`. The engine walks
    ``skip`` in ``page_size`` steps and stops when a short page arrives.
    Override :attr:`skip_param`/:attr:`limit_param`/:attr:`extra_params` for
    APIs that name things differently.
    """

    base: str = ""
    results_key: str = "results"
    page_size: int = 100
    skip_param: str = "skip"
    limit_param: str = "limit"
    extra_params: Dict[str, Any] = {}
    #: The API leaves :attr:`results_key` out of its empty last page.
    missing_key_is_end: bool = False

    def map_row(self, record: Dict[str, Any]) -> Optional[Row]:
        """Map one upstream record to a flat row. Return None to drop it."""
        return record

    def fetch(self, cursor: int) -> Page:
        skip = int(cursor or 0)
        rows, last = self._offset_page(skip, {})
        return rows, None if last else skip + self.page_size

    def _offset_page(self, skip: int, params: Dict[str, Any]) -> Tuple[List[Row], bool]:
        """The rows from *skip* on, and whether this is the last page."""
        data = self.get_json(self.base, {
            **self.extra_params, **params,
            self.limit_param: self.page_size, self.skip_param: skip})
        # An empty results_key: the reply is the list itself.
        records = deep_get(data, self.results_key) if self.results_key else data
        if records is None and self.missing_key_is_end:
            records = []
        if not isinstance(records, list):
            found = sorted(map(str, data)) if isinstance(data, dict) else type(data).__name__
            raise ReplyError(f"[{self.name}] the reply has no list at {self.results_key!r} "
                             f"(it has: {found}), so this is not the end of the catalogue")
        rows = [row for row in map(self.map_row, records) if row is not None]
        return rows, len(records) < self.page_size


class PartitionedJSONSource(PaginatedJSONSource):
    """Offset pagination repeated across a list of query *partitions*.

    Many catalogues cap how deep a single offset walk can go, so they are
    harvested as ``partitions × offset`` — Open Library iterates subject seeds,
    openFDA iterates date-range search strings, etc. Implement
    :meth:`partitions` to return one params-dict per seed; the engine walks
    each seed's offsets and moves to the next when a seed runs short. Global
    dedup by :attr:`id_field` (done in :meth:`Source.run`) removes overlap
    between seeds.

    The cursor is ``{"part": <index>, "skip": <offset>}``.
    """

    def partitions(self) -> List[Dict[str, Any]]:
        """Return one params-dict per partition (seed). Must be stable across
        runs so a saved ``part`` index still points at the same seed."""
        raise NotImplementedError

    def initial_cursor(self) -> Dict[str, int]:
        return {"part": 0, "skip": 0}

    def fetch(self, cursor: Dict[str, int]) -> Page:
        parts = self.partitions()
        part = int(cursor.get("part", 0))
        skip = int(cursor.get("skip", 0))
        if part >= len(parts):
            return [], None

        rows, last = self._offset_page(skip, parts[part])
        if last:
            # Seed exhausted — advance to the next, or finish.
            next_part = part + 1
            next_cursor = ({"part": next_part, "skip": 0}
                           if next_part < len(parts) else None)
        else:
            next_cursor = {"part": part, "skip": skip + self.page_size}
        return rows, next_cursor


class PaginatedHTMLSource(_HttpMixin, Source):
    """Page-numbered HTML catalogue parsed with BeautifulSoup.

    Set :attr:`url_template` (a ``str.format`` template taking ``page``) and
    implement :meth:`parse_page`, which receives the ``BeautifulSoup`` and
    returns this page's rows. A page without rows is the last page.

    A block page also has no rows. Set :attr:`list_selector` to tell them apart.
    Without it, only a first page without rows raises :class:`ReplyError`.
    """

    accept: str = "text/html,application/xhtml+xml"
    url_template: str = ""
    first_page: int = 1
    #: CSS selector of an element that each page of the catalogue has, the
    #: empty last page too. A page without rows and without it raises.
    list_selector: str = ""

    def initial_cursor(self) -> int:
        return self.first_page

    def parse_page(self, soup: Any, page: int) -> List[Row]:
        raise NotImplementedError

    def fetch(self, cursor: int) -> Page:
        from bs4 import BeautifulSoup

        page = int(cursor)
        html = self.get_text(self.url_template.format(page=page))
        soup = BeautifulSoup(html, "html.parser")
        rows = self.parse_page(soup, page)
        if not rows and (not soup.select_one(self.list_selector) if self.list_selector
                         else page == self.first_page):
            raise ReplyError(f"[{self.name}] page {page} has no rows and is not a page "
                             "of the catalogue: a block page or a changed layout")
        next_cursor = None if not rows else page + 1
        return rows, next_cursor


# ---------------------------------------------------------------------------
# Registry + CLI
# ---------------------------------------------------------------------------

_REGISTRY: Dict[str, type] = {}


def register(source_cls: type) -> type:
    """Register a Source subclass by its ``name`` for CLI dispatch. Usable as
    a decorator."""
    if not source_cls.name:
        raise ValueError(f"{source_cls.__name__} has no `name` to register")
    _REGISTRY[source_cls.name] = source_cls
    return source_cls


def get_source(name: str) -> type:
    if name not in _REGISTRY:
        raise KeyError(f"unknown scraper: {name!r}")
    return _REGISTRY[name]


def all_sources() -> Dict[str, type]:
    return dict(_REGISTRY)


def run_cli(source_cls: type, argv: Optional[List[str]] = None) -> int:
    """Standard ``argparse`` entry point for a single scraper module.

    Gives every scraper the same ``--output/--delay/--limit/--refresh`` flags so the
    ``__main__`` block of a scraper file is just ``run_cli(MySource)``.
    """
    ap = argparse.ArgumentParser(description=f"{source_cls.name} scraper")
    ap.add_argument("--output", default=str(default_output_dir()),
                    help="output directory for JSONL + checkpoint")
    ap.add_argument("--delay", type=float, default=None,
                    help="seconds between requests (default: source-specific)")
    ap.add_argument("--limit", type=int, default=0,
                    help="stop after the dataset reaches this many rows (0 = all)")
    ap.add_argument("--accept-gap", action="store_true",
                    help="go on when the dataset lacks rows that the checkpoint records")
    ap.add_argument("--refresh", action="store_true",
                    help="collect all again, and replace the dataset when that is complete")
    ap.add_argument("-v", "--verbose", action="store_true")
    source_cls.add_cli_arguments(ap)
    args = ap.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    if args.verbose:
        # not the root: the DEBUG lines of urllib3 and curl_cffi print full URLs
        package = source_cls.__module__.partition(".")[0]
        for name in (LOG.name, "harvestkit", package):
            logging.getLogger(name).setLevel(logging.DEBUG)
    source = source_cls(delay=args.delay)
    if args.accept_gap:
        source.accept_gap = True
    source.configure(args)
    output = Path(args.output)
    if not args.refresh:
        total = source.run(output, limit=args.limit)
    elif "refresh" in inspect.signature(source.run).parameters:
        total = source.run(output, limit=args.limit, refresh=True)
    else:  # its own run() gets the folder of the refresh as its output folder
        output.mkdir(parents=True, exist_ok=True)
        total = source._refresh(
            output, lambda folder, _: source.run(folder, limit=args.limit), own_run=True)
    LOG.info("[%s] finished with %d rows", source_cls.name, total)
    return 0
