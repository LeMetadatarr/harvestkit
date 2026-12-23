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
import logging
import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, unquote_plus

from harvestkit.checkpoint import (
    Throttle,
    _ckpt_path,
    _jsonl_path,
    append_rows,
    count_rows,
    cut_repeated_page,
    dataset_size,
    default_output_dir,
    end_last_line,
    load_checkpoint,
    load_existing_ids,
    save_checkpoint,
    tail_ids,
)

LOG = logging.getLogger("metadatarr.scrapers")

_SECRET_HEADER = re.compile(r"auth|cookie|key|token|secret|passw|session", re.IGNORECASE)
_SECRET_WORDS = frozenset("""key keys apikey accesskey secretkey appkey authkey consumerkey
privatekey clientkey userkey token tokens secret secrets password passwd pwd passkey auth
authorization oauth credential credentials jwt sig signature session sid cookie pass passphrase
bearer""".split())
_SECRET_ENDINGS = ("apikey", "token", "secret", "password", "passwd", "signature",
                   "sessionid", "sessid")
_WORD = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+")
# the other reading of a run of capitals: APIkey is API + key
_CAPS_WORD = re.compile(r"[A-Z]+(?=[a-z])|[a-z]+|[A-Z]+")
_TOKEN = re.compile(r"[A-Za-z0-9]{24,}={0,2}")
_HEX = re.compile(r"[0-9A-Fa-f]+")


def _secret_name(name: str | bytes) -> bool:
    """Whether a parameter, header or field called *name* holds a credential.
    The name is split into words at punctuation, digits and capitals."""
    if isinstance(name, bytes):
        name = name.decode("latin-1")
    return any(
        w in _SECRET_WORDS or w.endswith(_SECRET_ENDINGS)
        for w in (word.lower() for word in _WORD.findall(name) + _CAPS_WORD.findall(name)))


def _random_token(text: str) -> bool:
    """Whether *text* looks like a generated token. The guess is narrow, so that
    titles, slugs, file names and hashes are not taken for one: 24 or more
    letters and digits with no separator, with small and capital letters and
    digits, and not only hex."""
    return bool(_TOKEN.fullmatch(text) and not _HEX.fullmatch(text)
                and re.search("[a-z]", text) and re.search("[A-Z]", text)
                and re.search("[0-9]", text))


# what comes before "key" when the key is a position in a listing
_PAGING_KEYS = frozenset("""sort order group partition start last next end first prev previous
page cursor after before from to range row continuation resume scroll sync primary""".split())
# userinfo, also in a URL without a scheme
_USERINFO = r"(://|(?<![\w/:])//)[^/?#\s'\"]+@"
# how deep a URL inside a parameter of a URL is read
_DEPTH = 3
_DECODINGS = 8
# parameters that name a position in a listing, not a credential
_PAGING = frozenset({"page", "next", "continuation", "cursor", "scroll", "resume", "sync"})
# names that say "secret"; the other secret words only may mean one
_SAYS_SECRET = frozenset("""token tokens secret secrets secretkey password passwd pwd passkey
pass passphrase auth authorization oauth bearer credential credentials jwt sig
signature""".split())
_SAYS_SECRET_ENDINGS = ("apikey", "accesskey", "privatekey", "token", "secret",
                        "password", "passwd", "signature")


def _says_secret(name: str) -> bool:
    """Whether the name alone says that its value is a secret."""
    if name.lower() == "key":
        return True
    for split in (_WORD, _CAPS_WORD):
        words = [w.lower() for w in split.findall(name)]
        # "api_key" is the pair "api" "key"
        words += [a + b for a, b in zip(words, words[1:])]
        if any(w in _SAYS_SECRET or w.endswith(_SAYS_SECRET_ENDINGS) for w in words):
            return True
    return False


def _mask_path(url: str, private: bool) -> str:
    """*url* (no query) with the credentials of its path masked."""
    if url.startswith("//"):
        return _mask_path("h:" + url, private)[2:]
    if url.startswith("/"):
        return _mask_path("h://h" + url, private)[5:]
    if private:
        return re.sub(r"(://[^/?#\s'\"]+|url: )[/?#][^\s'\"]*", r"\1/***", url)
    return re.sub(r"(?<=[^/]/)[^/?#;\s'\"()]+",
                  lambda m: "***" if _random_token(unquote(m[0])) else m[0], url)


def _inner_url(value: str) -> Optional[str]:
    """The URL or query string that a parameter value holds, decoded; ``""``
    for a value that is encoded too many times to be read."""
    decoded = value
    for _ in range(_DECODINGS):
        once = unquote_plus(decoded)
        if once == decoded:
            break
        decoded = once
    else:
        return ""
    if "://" in decoded or decoded.startswith(("/", "?")):
        return decoded
    return "?" + decoded if decoded != value and "=" in decoded else None


def redact(text: str, private: bool = False, depth: int = 0) -> str:
    """*text* with the credentials of the URLs in it masked: userinfo, secret
    parameters and token-like path segments. *private* masks all that follows
    the host."""
    def param(m: re.Match) -> str:
        secret = _secret_name(unquote_plus(m[2])) or _random_token(m[3])
        inner = _inner_url(m[3])
        if inner is not None:
            secret = (secret or not inner or depth >= _DEPTH
                      or redact(inner, False, depth + 1) != inner)
        return f"{m[1]}{m[2]}=***" if secret and m[3] else m[0]

    text = re.sub(_USERINFO, r"\1***@", text)
    if not private:
        text = re.sub(r"([?&;#])([^=&;#?/\s'\"]+)=([^&;#\s'\"]*)", param, text)
    return _mask_path(text, private)


def _may_be_secret(value: str) -> bool:
    """Whether *value* can be a secret: not short, not a number, and not one
    plain word such as ``name``."""
    return len(value) >= 8 and not value.isdigit() and not re.fullmatch("[a-z]+", value)


def _left_out(name: str, value: str) -> bool:
    """Whether the checkpoint leaves out the parameter *name*."""
    if not value or not _secret_name(name):
        return False
    words = [w.lower() for w in _WORD.findall(name)]
    if len(words) > 1 and words[-1] in ("key", "keys"):
        return words[-2] not in _PAGING_KEYS
    paging = _PAGING.intersection(w.lower() for w in _WORD.findall(name))
    if paging:  # "pageToken" is a position, "page_password" is not
        rest = "_".join(w for w in _WORD.findall(name)
                        if w.lower() not in paging | {"token"})
        return _says_secret(rest)
    return _says_secret(name) or _may_be_secret(value)


def _storable(cursor: Any, omitted: set, private: bool = False, depth: int = 0) -> Any:
    """A copy of *cursor* for the checkpoint and the log, without the
    credentials of its URLs. The names of what is left out go into *omitted*."""
    if isinstance(cursor, dict):
        kept = {}
        for name, value in cursor.items():
            scalar = not isinstance(value, (dict, list, tuple))
            if (isinstance(name, str) and value is not None
                    and (_says_secret(name) if not scalar else _left_out(name, str(value)))):
                omitted.add(name)
            else:
                kept[name] = _storable(value, omitted, private, depth)
        return kept
    if isinstance(cursor, (list, tuple)):
        return [_storable(v, omitted, private, depth) for v in cursor]
    if not isinstance(cursor, str):
        return cursor
    url, userinfo = re.subn(_USERINFO, r"\1", cursor)
    if userinfo:
        omitted.add("userinfo")
    # query and fragment pieces, each after its separator
    path, *pieces = re.split("([?#&;])", url)
    head = path
    if "://" in path or path.startswith("/"):
        head = _mask_path(url if private else path, private)
        if private:  # all that follows the host is masked, or nothing is there
            if head != url:
                omitted.add("path")
            return head
        if head != path:
            omitted.add("path")
    for separator, piece in zip(pieces[::2], pieces[1::2]):
        name, equals, value = piece.partition("=")
        if _left_out(unquote_plus(name), unquote_plus(value)):
            omitted.add(unquote_plus(name))
            continue
        inner = _inner_url(value)
        if inner is not None:
            if not inner or depth >= _DEPTH:
                omitted.add(unquote_plus(name))
                continue
            found: set = set()
            clean = _storable(inner, found, False, depth + 1)
            if found:
                omitted |= found
                if not unquote_plus(value).startswith("?"):
                    clean = clean.removeprefix("?")
                piece = f"{name}{equals}{quote(clean, safe='')}"
        # the first parameter kept after "?" takes its place
        if separator in "&;" and not re.search("[?#]", head):
            separator = "?"
        head += separator + piece
    return head


class MissingParameterError(RuntimeError):
    """The checkpoint left a credential out of the cursor and the source does
    not add it again."""


def _for_checkpoint(state: Dict[str, Any], private: bool = False) -> Dict[str, Any]:
    """*state* with no credential in its cursor, and with the names of the
    parameters that are left out."""
    if "cursor" not in state:
        return state
    omitted = set(state.get("omitted", ()))
    state = {**state, "cursor": _storable(state["cursor"], omitted, private)}
    if omitted:
        state["omitted"] = sorted(omitted)
    return state


def _redact_exception(exc: Exception, private: bool = False) -> None:
    """Remove credentials from *exc* itself, so that its text, its traceback and
    its ``request`` and ``response`` are safe to log."""
    exc.args = (redact(str(exc), private),)
    if isinstance(exc, OSError) and exc.strerror is not None:
        # it prints these instead of args
        del exc.errno, exc.strerror, exc.filename, exc.filename2
    # the chained transport errors quote the URL too
    exc.__cause__ = exc.__context__ = None
    response = getattr(exc, "response", None)
    requests_sent = [getattr(exc, "request", None), getattr(response, "request", None)]
    for resp in [response, *getattr(response, "history", [])]:
        if resp is None:
            continue
        resp.url = redact(resp.url or "", private)
        for name in list(resp.headers):
            if name.lower() == "location":
                resp.headers[name] = redact(resp.headers[name], private)
            elif _secret_name(name) or _SECRET_HEADER.search(name):
                resp.headers[name] = "***"
        requests_sent.append(resp.request)
    for req in requests_sent:
        if req is None:
            continue
        req.url = redact(req.url or "", private)
        for name in list(req.headers):
            if _secret_name(name) or _SECRET_HEADER.search(name):
                req.headers[name] = "***"
        req._cookies = None

# A cursor is any JSON-serialisable position marker. None signals "done".
Cursor = Any
Row = Dict[str, Any]
Page = Tuple[List[Row], Cursor]


class MissingDataError(RuntimeError):
    """The dataset holds less than its checkpoint records."""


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

    def __init__(self, *, delay: Optional[float] = None) -> None:
        if not self.name:
            raise ValueError(f"{type(self).__name__} must set a class-level `name`")
        self.throttle = Throttle(min_delay=self.default_delay if delay is None else delay)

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
        """
        raise MissingParameterError(
            f"[{self.name}] the checkpoint has no value for {', '.join(omitted)}, "
            f"and {type(self).__name__}.restore_cursor does not add it")

    # -- engine loop --------------------------------------------------------
    def run(self, output_dir: Optional[Path] = None, *, limit: int = 0) -> int:
        """Harvest until exhausted (or ``limit`` new-or-existing rows reached).

        Returns the total row count in the dataset afterwards. Safe to
        interrupt and re-run: it resumes from the last checkpoint and skips
        rows whose :attr:`id_field` was already written. A complete harvest
        returns at once, with a warning that names the files to delete to
        harvest again. A dataset with less data than the checkpoint records
        raises :class:`MissingDataError`, unless :attr:`accept_gap` is set.
        """
        output_dir = output_dir or default_output_dir()
        output_dir.mkdir(parents=True, exist_ok=True)
        # Exposed so fetch() can resolve sidecar paths (cached bulk downloads,
        # sibling datasets) without re-plumbing output_dir through the cursor.
        self._output_dir = output_dir
        dataset = self.dataset_name or self.name

        # Checkpoint is keyed by `name`; the JSONL dataset by `dataset`.
        ckpt = load_checkpoint(self.name, output_dir)
        cursor = ckpt.get("cursor", self.initial_cursor())
        end_last_line(dataset, output_dir)
        seen = (load_existing_ids(dataset, self.id_field, output_dir)
                if self.id_field else set())
        # Exposed for fetch() overrides that need the full persisted id set
        # (e.g. computing a probe range over everything ever harvested), not
        # just what this process has produced. Updated in place as rows land.
        self._seen = seen
        total = count_rows(dataset, output_dir)
        lost_rows = max(0, ckpt.get("total", 0) - total)
        lost_bytes = max(0, ckpt.get("size", 0) - dataset_size(dataset, output_dir))
        if lost_rows or lost_bytes:
            files = (f"{_jsonl_path(dataset, output_dir).resolve()} and "
                     f"{_ckpt_path(self.name, output_dir).resolve()}")
            if not self.accept_gap:
                raise MissingDataError(
                    f"[{self.name}] the dataset lacks data that the checkpoint records: "
                    f"{lost_rows} rows, {lost_bytes} bytes. To start again, delete "
                    f"{files}. To go on with the gap, pass --accept-gap "
                    "(in Python, set accept_gap = True).")
            LOG.warning("[%s] going on with a gap of %d rows, %d bytes",
                        self.name, lost_rows, lost_bytes)
            ckpt = {**ckpt, "total": total, "size": dataset_size(dataset, output_dir)}
            save_checkpoint(self.name, _for_checkpoint(ckpt, self.private_url), output_dir)
        # A saved null cursor marks a complete harvest. A restart would append
        # every row again for a source with no id_field.
        if cursor is None and "cursor" in ckpt:
            stale = [_ckpt_path(self.name, output_dir)]
            if not self.id_field:
                stale.append(_jsonl_path(dataset, output_dir))
            LOG.warning("[%s] already complete, %d rows, nothing fetched. To harvest "
                        "again, delete %s", self.name, total,
                        " and ".join(str(f.resolve()) for f in stale))
            return total
        LOG.info("[%s] resuming: cursor=%r, %d rows already collected",
                 self.name, _storable(cursor, set(), self.private_url), total)
        if ckpt.get("omitted"):
            cursor = self.restore_cursor(cursor, ckpt["omitted"])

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
            save_checkpoint(self.name, _for_checkpoint(
                {**ckpt, "size": dataset_size(dataset, output_dir)}, self.private_url),
                output_dir)

            if fresh:
                total += append_rows(dataset, fresh, output_dir)
            # Checkpoint the *next* cursor so a restart doesn't re-fetch this page.
            ckpt = {"cursor": next_cursor, "total": total,
                    "size": dataset_size(dataset, output_dir)}
            save_checkpoint(self.name, _for_checkpoint(ckpt, self.private_url), output_dir)
            LOG.info("[%s] cursor=%r -> +%d rows (total=%d)",
                     self.name, _storable(cursor, set(), self.private_url), len(fresh), total)

            if limit and total >= limit:
                LOG.info("[%s] limit %d reached", self.name, limit)
                break
            if next_cursor is None:
                LOG.info("[%s] complete — %d rows", self.name, total)
                break
            cursor = next_cursor

        return total

    def _fresh(self, rows: List[Row], seen: set) -> List[Row]:
        """The rows of a page whose id is not in *seen* or earlier in the page.

        A row with no id has no identity, so it is always kept.
        """
        if not self.id_field:
            return list(rows)
        known, fresh = set(seen), []
        for r in rows:
            val = r.get(self.id_field)
            if val is not None and val != "":
                if str(val) in known:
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
    #: Set when the key is part of the path and does not look random: errors
    #: then show only the host.
    private_url: bool = False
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
        import time

        last_exc: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            self.throttle.wait()  # type: ignore[attr-defined]
            try:
                r = self.session().get(url, params=params, timeout=self.timeout)
                r.raise_for_status()
                return r
            except Exception as exc:  # network/HTTP error — retry with backoff
                _redact_exception(exc, self.private_url)
                last_exc = exc
                if attempt < self.max_retries:
                    wait = self.backoff_base * attempt
                    LOG.warning("[%s] %s (attempt %d/%d) — retrying in %.0fs",
                                getattr(self, "name", "?"), exc, attempt,
                                self.max_retries, wait)
                    time.sleep(wait)
        raise last_exc  # type: ignore[misc]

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

    def initial_cursor(self) -> int:
        return 0

    def map_row(self, record: Dict[str, Any]) -> Optional[Row]:
        """Map one upstream record to a flat row. Return None to drop it."""
        return record

    def fetch(self, cursor: int) -> Page:
        skip = int(cursor or 0)
        params = dict(self.extra_params)
        params[self.limit_param] = self.page_size
        params[self.skip_param] = skip
        data = self.get_json(self.base, params)
        records = deep_get(data, self.results_key) or []
        rows = []
        for rec in records:
            row = self.map_row(rec)
            if row is not None:
                rows.append(row)
        next_cursor = None if len(records) < self.page_size else skip + self.page_size
        return rows, next_cursor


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

        params = dict(self.extra_params)
        params.update(parts[part])
        params[self.limit_param] = self.page_size
        params[self.skip_param] = skip
        data = self.get_json(self.base, params)
        records = deep_get(data, self.results_key) or []
        rows = []
        for rec in records:
            row = self.map_row(rec)
            if row is not None:
                rows.append(row)

        if len(records) < self.page_size:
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
    returns this page's rows. Return an empty list to signal the last page.
    """

    accept: str = "text/html,application/xhtml+xml"
    url_template: str = ""
    first_page: int = 1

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
        next_cursor = None if not rows else page + 1
        return rows, next_cursor


# ---------------------------------------------------------------------------
# Registry + CLI
# ---------------------------------------------------------------------------

_REGISTRY: Dict[str, type] = {}


def register(source_cls: type) -> type:
    """Register a Source subclass by its ``name`` for CLI dispatch. Usable as
    a decorator."""
    name = getattr(source_cls, "name", "")
    if not name:
        raise ValueError(f"{source_cls.__name__} has no `name` to register")
    _REGISTRY[name] = source_cls
    return source_cls


def get_source(name: str) -> type:
    if name not in _REGISTRY:
        raise KeyError(f"unknown scraper: {name!r}")
    return _REGISTRY[name]


def all_sources() -> Dict[str, type]:
    return dict(_REGISTRY)


def run_cli(source_cls: type, argv: Optional[List[str]] = None) -> int:
    """Standard ``argparse`` entry point for a single scraper module.

    Gives every scraper the same ``--output/--delay/--limit`` flags so the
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
    source.accept_gap = args.accept_gap
    source.configure(args)
    total = source.run(Path(args.output), limit=args.limit)
    LOG.info("[%s] finished with %d rows", source_cls.name, total)
    return 0
