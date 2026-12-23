"""Checks that a client package follows the client contract.

The rule IDs in the messages (R1, E1, Q1, X2 ...) are those of the contract:
https://github.com/LeMetadatarr/.github/blob/dev/docs/client-contract.md
See docs/testkit.md for a complete client test.
"""
from __future__ import annotations

import json
import logging
import re
import reprlib
import socket
import threading
import time
import traceback
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NamedTuple
from unittest import mock
from urllib.parse import urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter

from harvestkit import engine


@dataclass(frozen=True)
class Case:
    """One way for a service to fail, and the error that a client must raise."""

    error: str
    status: int | None = None
    body: str = ""
    headers: Mapping[str, str] = field(default_factory=dict)


_BLOCK = ("<html><head><title>Just a moment...</title></head><body>"
          "<div id='challenge-form'>Checking your browser</div></body></html>")
_BLOCK_HEADERS = {"Server": "cloudflare", "cf-mitigated": "challenge"}
_OTHER = "<html><head><title>Welcome</title></head><body><p>Hello</p></body></html>"
_JSON = {"Content-Type": "application/json"}

#: "refused", "time limit" and "cut body" have no status and no body of their own.
CASES: dict[str, Case] = {
    "refused": Case("Unavailable"),
    "time limit": Case("Unavailable"),
    "429": Case("Unavailable", 429, "Too Many Requests", {"Retry-After": "30"}),
    "500": Case("Unavailable", 500, "Internal Server Error"),
    "503": Case("Unavailable", 503, "Service Unavailable"),
    "block 200": Case("Unavailable", 200, _BLOCK, _BLOCK_HEADERS),
    "block 403": Case("Unavailable", 403, _BLOCK, _BLOCK_HEADERS),
    "cut body": Case("Unavailable"),
    "401": Case("AccessDenied", 401, "Unauthorized"),
    "other layout": Case("UnreadableReply", 200, _OTHER),
    "json list": Case("UnreadableReply", 200, '["unexpected"]', _JSON),
    "json null": Case("UnreadableReply", 200, "null", _JSON),
    "404": Case("NotFound", 404, "Not Found"),
}
_TRANSPORT = ("refused", "time limit", "cut body")


class Received(NamedTuple):
    method: str
    url: str
    headers: Mapping[str, str]


class RealNetworkRefused(BaseException):
    """A connection that would leave this machine.

    Not an ``Exception``, so that a client cannot turn it into its own error.
    """


class FakeSite:
    """A local web server that stands for every host that a client calls.

    ``time_limit`` is the limit, in seconds, that the test gives to the client.
    """

    def __init__(self, time_limit: float = 0.2) -> None:
        self.time_limit = time_limit
        self.requests: list[Received] = []
        self._replies: list = []
        self._case: str | None = None
        self._passes = 0
        self._lock = threading.Lock()
        self._closing = threading.Event()

    @property
    def allowed(self) -> float:
        """The longest time that one call can take."""
        return 2 * self.time_limit + 0.3

    def __enter__(self) -> FakeSite:
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.site = self
        # Bound and never listening: a connection to it is refused.
        self._dead = socket.socket()
        self._dead.bind(("127.0.0.1", 0))
        threading.Thread(target=self._server.serve_forever, args=(0.02,),
                         daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._closing.set()
        self._server.shutdown()
        self._server.server_close()
        self._dead.close()

    def reply(self, path_or_regex: str, body: Any, status: int = 200,
              headers: Mapping[str, str] | None = None) -> None:
        """Set the good reply for a URL path. The newest match wins."""
        kind = "text/html; charset=utf-8"
        if isinstance(body, str):
            body = body.encode()
        elif not isinstance(body, bytes):
            body, kind = json.dumps(body).encode(), _JSON["Content-Type"]
        self._replies.insert(
            0, (path_or_regex, status, {"Content-Type": kind, **(headers or {})}, body))

    def fail(self, case: str, after: int = 0) -> None:
        """Make each request fail as ``CASES[case]``, after *after* good ones."""
        if case not in CASES:
            raise KeyError(f"unknown case: {case!r}")
        self._case, self._passes = case, after

    def ok(self) -> None:
        self._case = None

    def session(self) -> requests.Session:
        return _SiteSession(self)

    @contextmanager
    def everywhere(self):
        """Send the requests of every ``requests.Session`` to this site.

        Any other socket that leaves this machine raises RealNetworkRefused.
        """
        session, send = self.session(), requests.Session.send
        connect, resolve = socket.socket.connect, socket.getaddrinfo

        def local_connect(sock, address):
            if isinstance(address, tuple):
                _refuse_remote(address[0])
            return connect(sock, address)

        def local_resolve(host, *args, **kwargs):
            _refuse_remote(host)
            return resolve(host, *args, **kwargs)

        with mock.patch.object(requests.Session, "send",
                               lambda _, request, **kw: send(session, request, **kw)), \
                mock.patch.object(socket.socket, "connect", local_connect), \
                mock.patch.object(socket, "getaddrinfo", local_resolve):
            yield self

    def _receive(self, request: requests.PreparedRequest) -> str | None:
        """Record a request and give the case that applies to it."""
        with self._lock:
            self.requests.append(
                Received(request.method, request.url, request.headers.copy()))
            if self._case and self._passes:
                self._passes -= 1
                return None
            return self._case


def _refuse_remote(host: Any) -> None:
    if host not in (None, "localhost", "::1") and not str(host).startswith("127."):
        raise RealNetworkRefused(f"the test tried to connect to {host}")


class _Adapter(HTTPAdapter):
    def __init__(self, site: FakeSite) -> None:
        super().__init__()
        self.site = site

    def send(self, request, **kwargs):
        case = self.site._receive(request)
        target = (self.site._dead.getsockname() if case == "refused"
                  else self.site._server.server_address)
        local = request.copy()
        parts = urlsplit(request.url)
        local.url = urlunsplit(
            ("http", "%s:%d" % target, parts.path, parts.query, ""))
        if case:
            local.headers["X-Testkit-Case"] = case
        response = super().send(local, **{**kwargs, "proxies": {}})
        response.url, response.request = request.url, request
        return response


class _SiteSession(requests.Session):
    def __init__(self, site: FakeSite) -> None:
        super().__init__()
        self._adapter = _Adapter(site)

    def get_adapter(self, url):
        return self._adapter


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    site: FakeSite

    def handle_error(self, request, client_address):
        """A client that gives up closes the socket: that is not an error."""


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, *args):
        pass

    def _answer(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        site = self.server.site
        case = self.headers.get("X-Testkit-Case")
        if case == "time limit":
            site._closing.wait(site.allowed + 0.3)
        path = urlsplit(self.path).path
        status, headers, body = next(
            (reply for pattern, *reply in site._replies
             if pattern == path or re.fullmatch(pattern, path)),
            (404, {}, b"Not Found"))
        if case and case not in _TRANSPORT:
            failure = CASES[case]
            status, headers = failure.status, failure.headers
            body = failure.body.encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        missing = 100 if case == "cut body" else 0
        self.send_header("Content-Length", str(len(body) + missing))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = _answer


def _result(call: Callable[[], Any]) -> Any:
    result = call()
    return list(result) if isinstance(result, Iterator) else result


def _report(breaks: list[str]) -> None:
    if breaks:
        raise AssertionError("the client breaks the contract:\n" + "\n".join(breaks))


def check_failures(call: Callable[[], Any], errors: Any, site: FakeSite, *,
                   cases: list[str] | None = None, skip: tuple = ()) -> None:
    """Run *call* once for each failure case and list every break.

    *errors* is the errors module of the client. Skip "404" for a call that is
    not a ``get_*``.
    """
    names = list(CASES) if cases is None else list(cases)
    unknown = set(skip) - set(CASES)
    if unknown:
        raise KeyError(f"unknown case: {unknown}")
    breaks = []
    for name in (n for n in names if n not in skip):
        site.fail(name)
        start = time.monotonic()
        try:
            result = _result(call)
        except Exception as exc:
            breaks += _wrong_error(name, exc, errors)
        else:
            breaks.append(f"R1 [{name}]: returned {reprlib.repr(result)} "
                          f"instead of raising {CASES[name].error}")
        finally:
            site.ok()
        took = time.monotonic() - start
        if took > site.allowed:
            breaks.append(f"Q1 [{name}]: took {took:.1f} s, "
                          f"the time limit is {site.time_limit} s")
    _report(breaks)


def _wrong_error(name: str, exc: Exception, errors: Any) -> list[str]:
    case = CASES[name]
    if not isinstance(exc, getattr(errors, case.error)):
        return [f"E1 [{name}]: raised {type(exc).__name__} instead of {case.error}"]
    breaks = []
    from_requests = isinstance(exc.__context__, requests.RequestException)
    if exc.__cause__ is None and (name in _TRANSPORT or from_requests):
        breaks.append(f"E1 [{name}]: {case.error} has no __cause__")
    if case.error != "Unavailable":
        return breaks
    expected = {"status": case.status,
                "retry_after": float(case.headers["Retry-After"])
                if "Retry-After" in case.headers else None}
    for attribute, value in expected.items():
        if not hasattr(exc, attribute):
            breaks.append(f"E4 [{name}]: Unavailable has no {attribute}")
        # The status of a cut body can be that of its headers, or None.
        elif name != "cut body" and getattr(exc, attribute) != value:
            breaks.append(f"E4 [{name}]: {attribute} is "
                          f"{getattr(exc, attribute)!r}, not {value!r}")
    return breaks


class _LogText(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record):
        # urllib3 logs each URL itself, and a client cannot stop that.
        if not record.name.startswith("urllib3"):
            self.lines.append(self.format(record))


@contextmanager
def _debug_log():
    root, handler = logging.getLogger(), _LogText()
    level, disabled = root.level, root.manager.disable
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    logging.disable(logging.NOTSET)
    try:
        yield handler.lines
    finally:
        root.removeHandler(handler)
        root.setLevel(level)
        logging.disable(disabled)


def check_no_secret(call: Callable[[], Any], secret: str, site: FakeSite,
                    caplog_text: str | None = None, files: tuple = ()) -> None:
    """Run every failure case and look for *secret* in all that comes out.

    The client must hold *secret* as its key. The check reads the tracebacks,
    the log at DEBUG level, *caplog_text* and *files*.
    """
    breaks = []
    for name in CASES:
        site.fail(name)
        with _debug_log() as lines:
            try:
                _result(call)
            except Exception as exc:
                if secret in "".join(traceback.format_exception(
                        type(exc), exc, exc.__traceback__)):
                    breaks.append(f"E3 [{name}]: the secret is in the exception")
            finally:
                site.ok()
        if any(secret in line for line in lines):
            breaks.append(f"Q5 [{name}]: the secret is in the log")
    if secret in (caplog_text or ""):
        breaks.append("Q5: the secret is in caplog_text")
    breaks += [f"Q5: the secret is in the file {path}" for path in map(Path, files)
               if path.exists() and secret.encode() in path.read_bytes()]
    _report(breaks)


def check_empty(call: Callable[[], Any], site: FakeSite) -> None:
    """A good reply with no hits gives an empty list."""
    site.ok()
    try:
        result = _result(call)
    except Exception as exc:
        _report([f"R1 [empty]: raised {type(exc).__name__} for an empty result"])
    else:
        if not isinstance(result, list) or result:
            returned = reprlib.repr(result)
            _report([f"R2 [empty]: returned {returned} instead of an empty list"])


class _Stop(BaseException):
    """A simulated stop of the process, which no ``except Exception`` catches."""


@contextmanager
def _writes(step: str, stop_at: int = 0, after: bool = False):
    """Count the calls of one write function of the engine, and stop at one."""
    real = getattr(engine, step)
    calls: list = []

    def write(*args):
        calls.append(args)
        if len(calls) == stop_at and not after:
            raise _Stop
        result = real(*args)
        if len(calls) == stop_at:
            raise _Stop
        return result

    with mock.patch.object(engine, step, write):
        yield calls


def check_export(make_source: Callable[[], engine.Source], output_dir: Path,
                 expected_rows: list[dict]) -> None:
    """Stop an export at each write, run it again, and compare the rows.

    *make_source* gives a new Source each time. *output_dir* must be empty.
    """
    output_dir = Path(output_dir)
    steps = ("append_rows", "save_checkpoint")
    folder = output_dir / "no-stop"
    with _writes(steps[0]) as appends, _writes(steps[1]) as saves:
        make_source().run(folder)
    breaks = _differences("no stop", make_source(), folder, expected_rows)
    for step, count in zip(steps, (len(appends), len(saves))):
        for number in range(1, count + 1):
            for after in (False, True):
                when = "after" if after else "before"
                label = f"stop {when} {step} {number}"
                folder = output_dir / label.replace(" ", "-")
                try:
                    with _writes(step, number, after):
                        make_source().run(folder)
                except _Stop:
                    pass
                try:
                    make_source().run(folder)
                except Exception as exc:
                    breaks.append(f"X2 [{label}]: the next run raised "
                                  f"{type(exc).__name__}: {engine.redact(str(exc))}")
                    continue
                breaks += _differences(label, make_source(), folder, expected_rows)
    _report(breaks)


def _differences(label: str, source: engine.Source, folder: Path,
                 expected_rows: list[dict]) -> list[str]:
    path = folder / f"{source.dataset_name or source.name}.jsonl"
    lines = path.read_text(encoding="utf-8").split("\n") if path.exists() else []
    found = Counter(json.dumps(json.loads(line), sort_keys=True)
                    for line in lines if line)
    expected = Counter(json.dumps(row, sort_keys=True) for row in expected_rows)
    lost, extra = expected - found, found - expected
    if not lost and not extra:
        return []
    return [(f"X2 [{label}]: {sum(lost.values())} rows lost, "
             f"{sum(extra.values())} rows twice or unexpected")]
