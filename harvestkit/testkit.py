"""Checks that a client package follows the client contract.

The rule IDs in the messages (R1, E1, Q1, X2 ...) are those of the contract:
https://github.com/LeMetadatarr/.github/blob/dev/docs/client-contract.md
See docs/testkit.md for a complete client test.
"""
from __future__ import annotations

import copy
import json
import logging
import pickle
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

#: "refused", "time limit", "cut body" and "half body" have no body of their own.
#: An error "A|B" allows either class.
CASES: dict[str, Case] = {
    "refused": Case("Unavailable"),
    "time limit": Case("Unavailable"),
    "429": Case("Unavailable", 429, "Too Many Requests", {"Retry-After": "120"}),
    "500": Case("Unavailable", 500, "Internal Server Error"),
    "503": Case("Unavailable", 503, "Service Unavailable"),
    "block 200": Case("Unavailable", 200, _BLOCK, _BLOCK_HEADERS),
    "block 403": Case("Unavailable", 403, _BLOCK, _BLOCK_HEADERS),
    "cut body": Case("Unavailable"),
    "half body": Case("UnreadableReply|Unavailable"),
    "401": Case("AccessDenied", 401, "Unauthorized"),
    "other layout": Case("UnreadableReply", 200, _OTHER),
    "json list": Case("UnreadableReply", 200, '["unexpected"]', _JSON),
    "json null": Case("UnreadableReply", 200, "null", _JSON),
    "json object": Case("UnreadableReply", 200, '{"unexpected": true}', _JSON),
    "404": Case("NotFound", 404, "Not Found"),
}
_TRANSPORT = ("refused", "time limit", "cut body")
#: Cases that send the good reply, or a part of it.
_OWN_BODY = (*_TRANSPORT, "half body")
_CONTRACT = ("NotFound", "Unavailable", "AccessDenied", "UnreadableReply")
_RULES = ("R1", "R3", "E1", "E4", "Q1", "copy")
_COPIES = (("pickle", lambda exc: pickle.loads(pickle.dumps(exc))),
           ("copy.copy", copy.copy), ("copy.deepcopy", copy.deepcopy))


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
        """Set the good reply for a URL path, with or without its query.

        The newest match wins.
        """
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
        """Send the requests of every ``HTTPAdapter`` to this site.

        The session and the adapter of the client run as they are. Only the
        transport changes. Any other socket that leaves this machine raises
        RealNetworkRefused.
        """
        try:
            with _PATCHING:
                _SITES.append(self)
                if not _PATCHES:
                    _take_over()
            yield self
        finally:
            with _PATCHING:
                if self in _SITES:
                    _SITES.remove(self)
                while _PATCHES and not _SITES:
                    _PATCHES.pop().stop()

    def _find(self, url: str) -> list | None:
        """The status, headers and body of the newest reply that matches *url*."""
        parts = urlsplit(url)
        targets = (parts.path, urlunsplit(("", "", parts.path, parts.query, "")))
        return next(
            (reply for pattern, *reply in self._replies
             if pattern in targets
             or any(re.fullmatch(pattern, target) for target in targets)), None)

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


_SEND = HTTPAdapter.send
# The sites inside everywhere(), and the patches that they share.
_SITES: list[FakeSite] = []
_PATCHES: list = []
# Held while a block enters or ends, so that two threads do not both skip the patches.
_PATCHING = threading.Lock()


def _take_over() -> None:
    """Send HTTPAdapter requests to the newest site, and block other hosts."""
    connect, resolve = socket.socket.connect, socket.getaddrinfo

    def send(adapter, request, *args, **kwargs):
        return _deliver(_SITES[-1], adapter, request, *args, **kwargs)

    def local_connect(sock, address):
        if isinstance(address, tuple):
            _refuse_remote(address[0])
        return connect(sock, address)

    def local_resolve(host, *args, **kwargs):
        _refuse_remote(host)
        return resolve(host, *args, **kwargs)

    for patch in (mock.patch.object(HTTPAdapter, "send", send),
                  mock.patch.object(socket.socket, "connect", local_connect),
                  mock.patch.object(socket, "getaddrinfo", local_resolve)):
        patch.start()
        _PATCHES.append(patch)  # at once, so that an interrupt leaves none behind


def _deliver(site: FakeSite, adapter: HTTPAdapter,
             request: requests.PreparedRequest, stream=False, timeout=None,
             verify=True, cert=None, proxies=None) -> requests.Response:
    """Send *request* from *adapter* to the site in place of its host."""
    case = site._receive(request)
    target = (site._dead.getsockname() if case == "refused"
              else site._server.server_address)
    local = request.copy()
    parts = urlsplit(request.url)
    local.url = urlunsplit(
        ("http", "%s:%d" % target, parts.path, parts.query, ""))
    if case:
        local.headers["X-Testkit-Case"] = case
    response = _SEND(adapter, local, stream, timeout, verify, cert, {})
    response.url, response.request = request.url, request
    return response


class _Adapter(HTTPAdapter):
    def __init__(self, site: FakeSite) -> None:
        super().__init__()
        self.site = site

    def send(self, request, *args, **kwargs):
        return _deliver(self.site, self, request, *args, **kwargs)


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
        status, headers, body = site._find(self.path) or (404, {}, b"Not Found")
        if case and case not in _OWN_BODY:
            failure = CASES[case]
            json_service = headers.get("Content-Type") == _JSON["Content-Type"]
            status, headers = failure.status, failure.headers
            body = failure.body.encode()
            # A JSON service sends its errors as JSON too.
            if json_service and status >= 400 and failure.body != _BLOCK:
                headers = {**headers, **_JSON}
                body = json.dumps({"error": failure.body}).encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        # With no length, the closed connection is the end of the body.
        if case == "half body":
            body = body[:len(body) // 2]
        else:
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

    *errors* is the errors module of the client. *skip* holds case names and
    rule IDs. Skip "404" for a call that is not a ``get_*``.
    """
    breaks = []
    for name in _names(CASES if cases is None else cases, skip):
        site.fail(name)
        start, sent = time.monotonic(), len(site.requests)
        try:
            result = _result(call)
        except Exception as exc:
            _need_request(site, sent, exc)
            breaks += _wrong_error(name, name, exc, errors)
        else:
            _need_request(site, sent, result)
            if name == "time limit":
                breaks.append(_no_time_out(name, reprlib.repr(result), site))
                continue
            breaks.append(f"R1 [{name}]: returned {reprlib.repr(result)} "
                          f"instead of raising {_due(name)}")
        finally:
            site.ok()
        took = time.monotonic() - start
        if took > site.allowed:
            breaks.append(f"Q1 [{name}]: took {took:.1f} s. Give the client "
                          f"site.time_limit ({site.time_limit} s), and do not "
                          "wait or retry past it")
    _report([b for b in breaks if b.split()[0] not in skip])


def check_search_stops(call: Callable[[], Any], errors: Any, site: FakeSite, *,
                       cases: list[str] | None = None, skip: tuple = ()) -> None:
    """Fail each request of a listing after the first, and expect an error.

    *call* reads several pages. The default cases are all but "404".
    """
    site.ok()
    seen = len(site.requests)
    whole = _result(call)
    count = len(site.requests) - seen
    if count < 2:
        raise ValueError(f"the call sent {count} request(s): set replies that "
                         "make it read a second page")
    breaks = []
    for name in _names([n for n in CASES if n != "404"] if cases is None else cases,
                       skip):
        for after in range(1, count):
            label = f"{name} after {after}"
            seen, error, result = len(site.requests), None, None
            site.fail(name, after)
            try:
                result = _result(call)
            except Exception as exc:
                error = exc
            finally:
                site.ok()
            sent = len(site.requests) - seen
            if sent <= after:
                raise ValueError(
                    f"the call sent {sent} request(s), so none failed after "
                    f"{after}: make a new client in each call, with site.session()")
            if error:
                breaks += _wrong_error(name, label, error, errors)
                continue
            got = (f"{len(result)} of {len(whole)} items"
                   if isinstance(result, list) else reprlib.repr(result))
            breaks.append(_no_time_out(label, got, site) if name == "time limit"
                          else f"R3 [{label}]: returned {got} "
                               f"instead of raising {_due(name)}")
    _report([b for b in breaks if b.split()[0] not in skip])


def _need_request(site: FakeSite, sent: int, outcome: Any) -> None:
    """A call that sends nothing tests nothing, whatever rules it skips."""
    if len(site.requests) == sent:
        raise ValueError(
            f"the call sent no request to the site, and gave {outcome!r}: make "
            "a new client in each call, with site.session()")


def _need_replies(site: FakeSite, sent: int) -> None:
    for request in site.requests[sent:]:
        if site._find(request.url) is None:
            raise ValueError(f"no reply is set for {request.url}: set a reply "
                             "with site.reply()")


def _no_time_out(label: str, got: str, site: FakeSite) -> str:
    return (f"Q1 [{label}]: did not time out, and returned {got}. Give the "
            f"client site.time_limit ({site.time_limit} s)")


def _names(cases: Any, skip: tuple) -> list[str]:
    unknown = set(skip) - set(CASES) - set(_RULES)
    if unknown:
        raise KeyError(f"unknown case or rule: {unknown}")
    return [name for name in cases if name not in skip]


def _due(name: str) -> str:
    return CASES[name].error.replace("|", " or ")


def _contract_names(exc: Exception, errors: Any) -> set[str]:
    """The names of the nearest contract class of *exc*.

    An AccessDenied can be a subclass of Unavailable and is not one here.
    """
    # A test can give only the classes that its cases need.
    classes = {name: getattr(errors, name, ()) for name in _CONTRACT}
    for kind in type(exc).__mro__:
        names = {name for name, wanted in classes.items()
                 if kind in (wanted if isinstance(wanted, tuple) else (wanted,))}
        if names:
            return names
    return set()


def _plain(value: Any) -> str:
    """*value* as text, without memory addresses and the order of a set."""
    if isinstance(value, (set, frozenset)):
        return f"set{{{', '.join(sorted(map(_plain, value)))}}}"
    if isinstance(value, (tuple, list)):
        return f"{type(value).__name__}({', '.join(map(_plain, value))})"
    if isinstance(value, dict):
        return f"dict({', '.join(f'{_plain(k)}: {_plain(v)}' for k, v in value.items())})"
    return re.sub(r" at 0x[0-9a-f]+", "", repr(value))


def _facts(exc: BaseException) -> dict[str, str]:
    """What a copy of an error must keep."""
    args = _plain(exc.args)
    text = re.sub(r" at 0x[0-9a-f]+", "", str(exc))
    return {"class": _plain(type(exc)),
            # a set in the arguments can print in another order
            "str": "".join(sorted(text)) if "set{" in args else text,
            "args": args,
            "status": _plain(getattr(exc, "status", "absent")),
            "retry_after": _plain(getattr(exc, "retry_after", "absent"))}


def _copy_breaks(label: str, exc: Exception) -> list[str]:
    before, found = _facts(exc), {}
    for how, make in _COPIES:
        try:
            after = _facts(make(exc))
        except Exception as error:
            text = engine.redact(str(error))[:120]
            what = f"raises {type(error).__name__} ({text}) in"
        else:
            changed = [key for key in before if before[key] != after[key]]
            if not changed:
                continue
            what = f"loses {', '.join(changed)} after"
        found.setdefault(what, []).append(how)
    raised = type(exc).__name__
    return [f"copy [{label}]: {raised} {what} {', '.join(hows)}"
            for what, hows in found.items()]


def _wrong_error(name: str, label: str, exc: Exception, errors: Any) -> list[str]:
    case = CASES[name]
    due = case.error.split("|")
    raised = type(exc).__name__
    if not _contract_names(exc, errors).intersection(due):
        text = engine.redact(str(exc))[:120]
        return [f"E1 [{label}]: raised {raised} instead of {_due(name)}: {text!r}"]
    breaks = _copy_breaks(label, exc)
    # An error of requests that reaches the caller is the reason itself. A class
    # of the client that inherits one (E6) is not.
    wrapped = not type(exc).__module__.startswith("requests")
    from_requests = isinstance(exc.__context__, requests.RequestException)
    if wrapped and exc.__cause__ is None and (name in _TRANSPORT or from_requests):
        breaks.append(f"E1 [{label}]: {raised} has no __cause__")
    if "Unavailable" not in due or not isinstance(exc, errors.Unavailable):
        return breaks
    expected = {"status": case.status,
                "retry_after": float(case.headers["Retry-After"])
                if "Retry-After" in case.headers else None}
    for attribute, value in expected.items():
        if not hasattr(exc, attribute):
            breaks.append(f"E4 [{label}]: {raised} has no {attribute}")
        # The status of a part of a body can be that of its headers, or None.
        elif name in ("cut body", "half body") and attribute == "status":
            continue
        elif getattr(exc, attribute) != value:
            breaks.append(f"E4 [{label}]: {attribute} is "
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
    """Run every failure case and a good reply, and look for *secret*.

    The client must hold *secret* as its key. The check reads the tracebacks,
    the log at DEBUG level, *caplog_text* and *files*.
    """
    breaks = []
    for name in (*CASES, None):
        site.ok()
        if name:
            site.fail(name)
        label = name or "good reply"
        sent = len(site.requests)
        with _debug_log() as lines:
            try:
                outcome = _result(call)
            except Exception as exc:
                outcome = exc
                if secret in "".join(traceback.format_exception(
                        type(exc), exc, exc.__traceback__)):
                    breaks.append(f"E3 [{label}]: the secret is in the exception")
            finally:
                site.ok()
        _need_request(site, sent, outcome)
        if not name:
            _need_replies(site, sent)
            if isinstance(outcome, Exception):
                raise ValueError(
                    f"the good reply raised {type(outcome).__name__}: set a "
                    "reply that the call can read, with site.reply()")
        if any(secret in line for line in lines):
            breaks.append(f"Q5 [{label}]: the secret is in the log")
    if secret in (caplog_text or ""):
        breaks.append("Q5: the secret is in caplog_text")
    breaks += [f"Q5: the secret is in the file {path}" for path in map(Path, files)
               if path.exists() and secret.encode() in path.read_bytes()]
    _report(breaks)


def check_empty(call: Callable[[], Any], site: FakeSite) -> None:
    """A good reply with no hits gives an empty list.

    Each URL that the call reads must have a reply.
    """
    site.ok()
    sent = len(site.requests)
    result = error = None
    try:
        result = _result(call)
    except Exception as exc:
        error = exc
    _need_request(site, sent, error or result)
    _need_replies(site, sent)
    if error:
        _report([f"R1 [empty]: raised {type(error).__name__} for an empty result"])
    elif not isinstance(result, list) or result:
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
    if not appends or not saves:
        raise ValueError(
            f"the check can run no stop: the export made {len(appends)} "
            f"append(s) and {len(saves)} checkpoint save(s) through the engine")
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
