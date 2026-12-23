"""The test kit, against one good client and one bad client for each break."""
from __future__ import annotations

import json
import logging
import socket
import threading
import time
import urllib.request
from types import SimpleNamespace
from unittest import mock

import pytest
import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

from harvestkit import Source, engine, testkit
from harvestkit.testkit import (
    CASES,
    FakeSite,
    RealNetworkRefused,
    check_empty,
    check_export,
    check_failures,
    check_no_secret,
    check_search_stops,
)

LOG = logging.getLogger("showclient")
SECRET = "dummy-key-5f3a9c"
SHOW = {"id": 1, "name": "Severance"}


class ShowError(Exception):
    pass


class NotFound(ShowError):
    pass


class Unavailable(ShowError):
    def __init__(self, message, status=None, retry_after=None):
        super().__init__(message)
        self.status, self.retry_after = status, retry_after


class AccessDenied(ShowError):
    pass


class UnreadableReply(ShowError):
    pass


errors = SimpleNamespace(NotFound=NotFound, Unavailable=Unavailable,
                         AccessDenied=AccessDenied, UnreadableReply=UnreadableReply)


class Client:
    def __init__(self, session=None, timeout=0.2, key=SECRET):
        self.session = session or requests.Session()
        self.timeout, self.key = timeout, key

    def _send(self, path, what):
        try:
            return self.session.get(f"https://api.example.com{path}",
                                    headers={"X-Key": self.key}, timeout=self.timeout)
        except requests.RequestException as exc:
            raise Unavailable(f"{what}: no reply") from exc

    def _json(self, path, what):
        reply = self._send(path, what)
        status, blocked = reply.status_code, "Just a moment" in reply.text
        if status == 404:
            raise NotFound(what)
        if status in (401, 403) and not blocked:
            raise AccessDenied(what)
        if blocked or status == 429 or status >= 500:
            wait = reply.headers.get("Retry-After")
            raise Unavailable(what, status, float(wait) if wait else None)
        try:
            return reply.json()
        except ValueError as exc:
            raise UnreadableReply(what) from exc

    def get_show(self, number):
        show = self._json(f"/shows/{number}", f"get_show {number}")
        if not isinstance(show, dict) or "name" not in show:
            raise UnreadableReply(f"get_show {number}")
        return SimpleNamespace(**show)

    def search_shows(self, text):
        hits = self._json("/search", f"search_shows {text}")
        if not isinstance(hits, list) or not all(isinstance(h, dict) for h in hits):
            raise UnreadableReply(f"search_shows {text}")
        return [SimpleNamespace(**hit) for hit in hits]


@pytest.fixture
def site():
    with FakeSite() as fake:
        fake.reply("/shows/1", SHOW)
        fake.reply("/search", [SHOW])
        yield fake


def breaks(call, site, **kwargs):
    with pytest.raises(AssertionError) as caught:
        check_failures(call, errors, site, **kwargs)
    return str(caught.value).split("\n")[1:]


def test_good_client_passes_every_check(site):
    client = Client(site.session())
    assert client.get_show(1).name == "Severance"
    check_failures(lambda: client.get_show(1), errors, site)
    check_failures(lambda: client.search_shows("sev"), errors, site, skip=("404",))
    check_no_secret(lambda: client.get_show(1), SECRET, site)
    site.reply("/search", [])
    check_empty(lambda: client.search_shows("nothing"), site)


def test_an_iterator_is_exhausted(site):
    def iterate():
        yield Client(site.session()).get_show(1)

    check_failures(iterate, errors, site)


class Empty500(Client):
    def search_shows(self, text):
        try:
            return super().search_shows(text)
        except Unavailable as exc:
            if exc.status == 500:
                return []
            raise


def test_empty_result_on_a_server_error(site):
    client = Empty500(site.session())
    assert breaks(lambda: client.search_shows("x"), site, skip=("404",)) == [
        "R1 [500]: returned [] instead of raising Unavailable"]


class WrongClass(Client):
    def get_show(self, number):
        try:
            return super().get_show(number)
        except Unavailable as exc:
            if exc.status == 503:
                raise UnreadableReply("get_show") from exc
            raise


def test_wrong_class(site):
    client = WrongClass(site.session())
    assert breaks(lambda: client.get_show(1), site) == [
        "E1 [503]: raised UnreadableReply instead of Unavailable: 'get_show'"]


class NoCause(Client):
    def _send(self, path, what):
        try:
            return super()._send(path, what)
        except Unavailable:
            raise Unavailable(what) from None


def test_no_cause(site):
    client = NoCause(site.session())
    assert breaks(lambda: client.get_show(1), site) == [
        "E1 [refused]: Unavailable has no __cause__",
        "E1 [time limit]: Unavailable has no __cause__",
        "E1 [cut body]: Unavailable has no __cause__"]


class HiddenHTTPError(Client):
    def _send(self, path, what):
        reply = super()._send(path, what)
        try:
            reply.raise_for_status()
        except requests.HTTPError:
            if reply.status_code == 500:
                raise Unavailable(what, 500) from None
        return reply


def test_no_cause_for_an_http_error(site):
    client = HiddenHTTPError(site.session())
    assert breaks(lambda: client.get_show(1), site, cases=["500"]) == [
        "E1 [500]: Unavailable has no __cause__"]


class NoRetryAfter(Client):
    def get_show(self, number):
        try:
            return super().get_show(number)
        except Unavailable as exc:
            exc.retry_after = None
            raise


def test_ignores_retry_after(site):
    client = NoRetryAfter(site.session())
    assert breaks(lambda: client.get_show(1), site) == [
        "E4 [429]: retry_after is None, not 120.0"]


class Refused(Unavailable):
    """An AccessDenied that is a kind of Unavailable, as E6 permits."""


class RateLimited(Unavailable):
    pass


class RaisesSubclass(Client):
    kind = Refused

    def get_show(self, number):
        try:
            return super().get_show(number)
        except Unavailable as exc:
            raise self.kind(f"get_show {number}", exc.status, exc.retry_after) from exc.__cause__


def test_a_subclass_that_is_another_contract_class_is_the_wrong_class(site):
    refined = SimpleNamespace(**{**vars(errors), "AccessDenied": Refused})
    client = RaisesSubclass(site.session())
    with pytest.raises(AssertionError) as caught:
        check_failures(lambda: client.get_show(1), refined, site,
                       cases=["429", "500", "block 403"])
    assert str(caught.value).split("\n")[1:] == [
        f"E1 [{case}]: raised Refused instead of Unavailable: 'get_show 1'"
        for case in ("429", "500", "block 403")]


def test_a_subclass_of_the_due_class_passes(site):
    client = RaisesSubclass(site.session())
    client.kind = RateLimited
    check_failures(lambda: client.get_show(1), errors, site,
                   cases=["429", "500", "block 403"])


class OldAndNew(Unavailable, requests.ConnectionError):
    """A contract class that still is what a caller caught before (E6)."""


class NoCauseE6(Client):
    def _send(self, path, what):
        try:
            return super()._send(path, what)
        except Unavailable:
            raise OldAndNew(what) from None


def test_no_cause_of_a_class_that_is_also_a_requests_error(site):
    client = NoCauseE6(site.session())
    assert breaks(lambda: client.get_show(1), site, cases=["refused"]) == [
        "E1 [refused]: OldAndNew has no __cause__"]


def test_an_interrupted_enter_leaves_the_next_block_working(site, monkeypatch):
    real = mock.patch.object

    class Interrupted:
        def start(self):
            raise KeyboardInterrupt

    def patch_object(target, name, new):
        return Interrupted() if name == "connect" else real(target, name, new)

    send = HTTPAdapter.send
    monkeypatch.setattr(HTTPAdapter, "send", send)  # undone if the test fails
    monkeypatch.setattr(testkit, "_SITES", [])
    monkeypatch.setattr(testkit, "_PATCHES", [])
    with monkeypatch.context() as broken:
        broken.setattr(mock.patch, "object", patch_object)
        with pytest.raises(KeyboardInterrupt), site.everywhere():
            pass
    assert HTTPAdapter.send is send
    with site.everywhere():
        assert HTTPAdapter.send is not send
    assert HTTPAdapter.send is send


def test_no_status_attribute(site):
    class Bare(ShowError):
        pass

    def call():
        site.session().get("https://api.example.com/shows/1")
        raise Bare("get_show 1")

    with pytest.raises(AssertionError) as caught:
        check_failures(call, SimpleNamespace(Unavailable=Bare), site, cases=["500"])
    assert "E4 [500]: Bare has no status" in str(caught.value)
    assert "E4 [500]: Bare has no retry_after" in str(caught.value)


def test_no_time_limit(site):
    client = Client(site.session(), timeout=None)
    found = breaks(lambda: client.get_show(1), site, cases=["time limit"])
    assert len(found) == 1
    assert found[0].startswith(
        "Q1 [time limit]: did not time out, and returned namespace(")


class CutBody(Client):
    def _send(self, path, what):
        with self.session.get(f"https://api.example.com{path}", stream=True,
                              timeout=self.timeout) as reply:
            data = b""
            try:
                for chunk in reply.iter_content(1):
                    data += chunk
            except requests.exceptions.ChunkedEncodingError:
                pass
            reply._content = data
            return reply


def test_accepts_a_cut_body(site):
    client = CutBody(site.session())
    found = breaks(lambda: client.get_show(1), site, cases=["cut body"])
    assert len(found) == 1
    assert found[0].startswith("R1 [cut body]: returned namespace(")


class NoneForLayout(Client):
    def get_show(self, number):
        reply = self._send(f"/shows/{number}", "get_show")
        if "Welcome" in reply.text:
            return None
        return super().get_show(number)


def test_none_for_an_unknown_layout(site):
    client = NoneForLayout(site.session())
    assert breaks(lambda: client.get_show(1), site) == [
        "R1 [other layout]: returned None instead of raising UnreadableReply"]


class KeyInMessage(Client):
    def _json(self, path, what):
        return super()._json(path, f"{what} with key {self.key}")


class KeyInCause(Client):
    def _send(self, path, what):
        try:
            return super()._send(path, what)
        except Unavailable as exc:
            raise Unavailable(what) from ValueError(f"key={self.key}: {exc}")


class KeyInLog(Client):
    def _send(self, path, what):
        LOG.debug("%s with key %s", what, self.key)
        return super()._send(path, what)


@pytest.mark.parametrize("bad, expected", [
    (KeyInMessage, "E3 [500]: the secret is in the exception"),
    (KeyInCause, "E3 [refused]: the secret is in the exception"),
    (KeyInLog, "Q5 [500]: the secret is in the log"),
])
def test_secret_leaks(site, bad, expected):
    client = bad(site.session())
    with pytest.raises(AssertionError) as caught:
        check_no_secret(lambda: client.get_show(1), SECRET, site)
    assert expected in str(caught.value).split("\n")


def test_secret_in_a_file_or_in_captured_text(site, tmp_path):
    cache = tmp_path / "cache.json"
    cache.write_text(f'{{"key": "{SECRET}"}}')
    client = Client(site.session())
    with pytest.raises(AssertionError) as caught:
        check_no_secret(lambda: client.get_show(1), SECRET, site,
                        caplog_text=f"key {SECRET}",
                        files=(cache, tmp_path / "absent"))
    assert str(caught.value).split("\n")[1:] == [
        "Q5: the secret is in caplog_text",
        f"Q5: the secret is in the file {cache}"]


@pytest.mark.parametrize("answer, expected", [
    (lambda: None, "R2 [empty]: returned None instead of an empty list"),
    (lambda: [SHOW], "R2 [empty]: returned [{'id': 1, 'name': 'Severance'}]"),
    (lambda: {}["hits"], "R1 [empty]: raised KeyError for an empty result"),
])
def test_bad_empty_results(site, answer, expected):
    def call():
        site.session().get("https://api.example.com/search")
        return answer()

    with pytest.raises(AssertionError) as caught:
        check_empty(call, site)
    assert expected in str(caught.value)


@pytest.mark.parametrize("check", [
    lambda call, site: check_no_secret(call, SECRET, site),
    check_empty,
])
def test_a_secret_or_empty_check_needs_a_request(site, check):
    client = Client(site.session())
    with pytest.raises(ValueError, match="sent no request"):
        check(lambda: client.get_sho(1), site)


class NoHitsFor404(Client):
    def genres(self):
        try:
            return self._json("/genres", "genres")
        except NotFound:
            return []


def test_an_empty_list_needs_a_reply(site):
    client = NoHitsFor404(site.session())
    with pytest.raises(ValueError, match="no reply is set for .*/genres"):
        check_empty(client.genres, site)
    site.reply("/genres", "none", status=404)
    check_empty(client.genres, site)


class KeyInLogAfterSuccess(Client):
    def get_show(self, number):
        show = super().get_show(number)
        LOG.debug("loaded with key %s", self.key)
        return show


def test_a_secret_in_the_log_of_a_good_reply(site):
    client = KeyInLogAfterSuccess(site.session())
    with pytest.raises(AssertionError) as caught:
        check_no_secret(lambda: client.get_show(1), SECRET, site)
    assert str(caught.value).split("\n")[1:] == [
        "Q5 [good reply]: the secret is in the log"]


def test_a_secret_check_needs_a_good_reply_that_does_not_raise(site):
    client = KeyInLogAfterSuccess(site.session())
    with pytest.raises(ValueError, match="set a reply"):
        check_no_secret(lambda: client.get_show(2), SECRET, site)


def test_a_secret_check_needs_a_reply_for_each_url(site):
    client = NoHitsFor404(site.session())
    with pytest.raises(ValueError, match="set a reply"):
        check_no_secret(client.genres, SECRET, site)


def test_overlapping_everywhere_blocks_leave_no_patch(site, monkeypatch):
    patched = [(HTTPAdapter, "send"), (socket.socket, "connect"),
               (socket, "getaddrinfo")]
    before = [getattr(*target) for target in patched]
    for target, value in zip(patched, before):
        monkeypatch.setattr(*target, value)  # undone if the test fails
    with FakeSite() as other:
        first, second = site.everywhere(), other.everywhere()
        first.__enter__()
        second.__enter__()
        first.__exit__(None, None, None)
        requests.get("https://api.example.com/", timeout=1)
        second.__exit__(None, None, None)
    assert len(other.requests) == 1
    assert [getattr(*target) for target in patched] == before


def test_a_secret_in_the_cache_file_of_a_good_reply(site, tmp_path):
    cache = tmp_path / "cache.json"
    client = Client(site.session())

    def call():
        client.get_show(1)
        cache.write_text(client.key)

    with pytest.raises(AssertionError) as caught:
        check_no_secret(call, SECRET, site, files=(cache,))
    assert str(caught.value).split("\n")[1:] == [
        f"Q5: the secret is in the file {cache}"]


def test_everywhere_runs_the_retries_of_the_client(site):
    with site.everywhere():
        client = Client()
        client.session.mount("https://", HTTPAdapter(max_retries=Retry(
            3, backoff_factor=1, status_forcelist=[500, 503])))
        found = breaks(lambda: client.get_show(1), site, cases=["503"])
    assert found[-1].startswith("Q1 [503]: took ")


def test_everywhere_runs_the_adapter_of_the_client(site, tmp_path):
    dump = tmp_path / "request.txt"

    class Dumps(HTTPAdapter):
        def send(self, request, **kwargs):
            dump.write_text(f"{request.url} {request.headers['X-Key']}")
            return super().send(request, **kwargs)

    send = HTTPAdapter.send
    with site.everywhere():
        client = Client()
        client.session.mount("https://", Dumps())
        with pytest.raises(AssertionError, match="in the file"):
            check_no_secret(lambda: client.get_show(1), SECRET, site, files=(dump,))
    assert dump.read_text().startswith("https://api.example.com/shows/1 ")
    assert HTTPAdapter.send is send


def test_everywhere_keeps_cookies_in_the_session_of_the_client(site):
    site.reply("/shows/1", SHOW, headers={"Set-Cookie": "token=a1"})
    with site.everywhere():
        session = requests.Session()
        session.get("https://api.example.com/shows/1")
        session.get("https://api.example.com/shows/1")
    assert session.cookies.get("token") == "a1"
    assert site.requests[-1].headers["Cookie"] == "token=a1"


def test_requests_and_replies(site):
    site.reply(r"/shows/\d+", "<p>any</p>", status=201, headers={"X-A": "b"})
    session = site.session()
    site.fail("503", after=1)
    first = session.get("https://one.example/shows/7?q=1")
    second = session.get("http://two.example/shows/7")
    site.ok()
    assert (first.status_code, first.text, first.headers["X-A"]) == (201, "<p>any</p>", "b")
    assert first.url == "https://one.example/shows/7?q=1"
    assert second.status_code == 503
    assert [(r.method, r.url) for r in site.requests] == [
        ("GET", "https://one.example/shows/7?q=1"), ("GET", "http://two.example/shows/7")]


def test_an_unknown_case_is_an_error(site):
    with pytest.raises(KeyError):
        site.fail("502")
    with pytest.raises(KeyError):
        check_failures(lambda: None, errors, site, skip=("40",))
    assert len(CASES) == 15


def test_everywhere_takes_over_sessions_and_refuses_the_network(site):
    send, connect = requests.Session.send, socket.socket.connect
    with site.everywhere():
        client = Client()
        assert client.get_show(1).name == "Severance"
        check_failures(lambda: client.get_show(1), errors, site)
        with pytest.raises(RealNetworkRefused):
            urllib.request.urlopen("http://api.example.com/", timeout=1)
        with pytest.raises(RealNetworkRefused), socket.socket() as sock:
            sock.connect(("192.0.2.1", 80))
    assert (requests.Session.send, socket.socket.connect) == (send, connect)


def test_two_threads_that_enter_everywhere_together_are_patched(monkeypatch):
    class SlowList(list):
        def append(self, site):  # the other thread gets here before the count
            super().append(site)
            time.sleep(0.05)

    send = HTTPAdapter.send
    monkeypatch.setattr(HTTPAdapter, "send", send)  # undone if the test fails
    monkeypatch.setattr(testkit, "_SITES", SlowList())
    start, inside = threading.Barrier(2, timeout=5), threading.Barrier(2, timeout=5)
    patched = []

    def enter():
        with FakeSite() as site:
            start.wait()
            with site.everywhere():
                patched.append(HTTPAdapter.send is not send)
                inside.wait()

    threads = [threading.Thread(target=enter) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert patched == [True, True]
    assert HTTPAdapter.send is send


class Paged(Client):
    """Reads pages until one says that no other page follows."""

    def all_shows(self):
        found, page = [], 1
        while page:
            data = self._json(f"/pages?n={page}", "all_shows")
            if not isinstance(data, dict) or "shows" not in data:
                raise UnreadableReply("all_shows")
            found += data["shows"]
            page = data["next"]
        return found


class StopsQuietly(Paged):
    def all_shows(self):
        found = self._json("/pages?n=1", "all_shows")["shows"]
        try:
            return found + self._json("/pages?n=2", "all_shows")["shows"]
        except (Unavailable, UnreadableReply):
            return found


def two_pages(site):
    site.reply("/pages?n=1", {"shows": [1, 2], "next": 2})
    site.reply("/pages?n=2", {"shows": [3, 4], "next": None})


def test_a_listing_that_raises_on_a_later_page(site):
    two_pages(site)
    check_search_stops(Paged(site.session()).all_shows, errors, site)


def test_a_listing_that_is_cut_short(site):
    two_pages(site)
    with pytest.raises(AssertionError) as caught:
        check_search_stops(StopsQuietly(site.session()).all_shows, errors, site,
                           cases=["500"])
    assert str(caught.value).split("\n")[1:] == [
        "R3 [500 after 1]: returned 2 of 4 items instead of raising Unavailable"]


def test_a_call_with_one_page_is_not_a_listing(site):
    with pytest.raises(ValueError, match="sent 1 request"):
        check_search_stops(lambda: Client(site.session()).get_show(1), errors, site)


class Cached(Paged):
    def __init__(self, session):
        super().__init__(session)
        self.cache = {}

    def _json(self, path, what):
        if path not in self.cache:
            self.cache[path] = super()._json(path, what)
        return self.cache[path]


def test_a_listing_needs_a_new_client_in_each_call(site):
    two_pages(site)
    client = Cached(site.session())
    with pytest.raises(ValueError, match="new client in each call"):
        check_search_stops(client.all_shows, errors, site)


class TakesHalf(Client):
    def _json(self, path, what):
        reply = self._send(path, what)
        try:
            return reply.json()
        except ValueError:
            return {"name": reply.text}


def test_half_a_body_is_an_error(site):
    client = TakesHalf(site.session())
    found = breaks(lambda: client.get_show(1), site, cases=["half body"])
    assert found[0].startswith("R1 [half body]: returned namespace(")
    assert found[0].endswith("instead of raising UnreadableReply or Unavailable")


def test_a_call_that_sends_nothing_is_an_error(site):
    with pytest.raises(ValueError, match="sent no request"):
        check_failures(lambda: {}["client"], errors, site, skip=("E1",))


def test_a_json_service_fails_with_a_json_body(site):
    session = site.session()
    site.fail("500")
    assert session.get("https://api.example.com/search").json() == {
        "error": "Internal Server Error"}
    site.fail("block 403")
    assert "Just a moment" in session.get("https://api.example.com/search").text


class LosesText(Unavailable):
    """Its class is called again with the text, which it wraps a second time."""

    def __init__(self, what, status=None, retry_after=None):
        super().__init__(f"{what} failed", status, retry_after)


class NeedsStatus(Unavailable):
    def __init__(self, message, status, *, retry_after):
        super().__init__(message, status, retry_after)


class ForgetsStatus(Unavailable):
    def __reduce__(self):
        return type(self), self.args


class Holds:
    pass


class HoldsAnObject(Unavailable):
    """Its arguments are equal after a copy, but are other objects."""

    def __init__(self, message, status=None, retry_after=None, held=None):
        super().__init__(message, status, retry_after)
        self.args = (message, status, retry_after, held or Holds())

    def __str__(self):
        return f"{self.args[0]} {self.args[3]!r}"


def raising(site, kind, **extra):
    """A call that fails with *kind* after a request."""
    def call():
        reply = site.session().get("https://api.example.com/shows/1")
        raise kind("get_show 1", reply.status_code, **extra)

    return call


def copy_breaks(site, call):
    return breaks(call, site, cases=["500"], skip=("E1",))


@pytest.mark.parametrize("kind, extra, lost", [
    (LosesText, {}, "str, args after pickle, copy.copy, copy.deepcopy"),
    (ForgetsStatus, {}, "status after pickle, copy.copy, copy.deepcopy"),
])
def test_an_error_that_a_copy_changes(site, kind, extra, lost):
    assert copy_breaks(site, raising(site, kind, **extra)) == [
        f"copy [500]: {kind.__name__} loses {lost}"]


def test_an_error_that_cannot_be_copied(site):
    [line] = copy_breaks(site, raising(site, NeedsStatus, retry_after=None))
    assert line.startswith("copy [500]: NeedsStatus raises TypeError (")
    assert line.endswith(") in pickle, copy.copy, copy.deepcopy")


def test_an_error_with_an_object_among_its_arguments_passes(site):
    check_failures(raising(site, HoldsAnObject), errors, site, cases=["500"])


class HoldsASet(Unavailable):
    """A set can print in another order after a copy."""

    def __init__(self, message, status=None, retry_after=None, ids=None):
        super().__init__(message, status, retry_after)
        if ids is None:
            ids = set(range(38))
            for number in range(1, 37):  # one by one: the table stays large
                ids.discard(number)
            ids |= {0, 8, 16}
        self.args = (message, status, retry_after, ids)


def test_an_error_with_a_set_among_its_arguments_passes(site):
    check_failures(raising(site, HoldsASet), errors, site, cases=["500"])


@pytest.mark.parametrize("wrap, lost", [
    (lambda exc: Unavailable(exc), True),
    (lambda exc: Unavailable(f"get_show 1: {exc}"), False),
], ids=["the error", "its text"])
def test_an_error_of_requests_as_the_message(site, wrap, lost):
    def call():
        try:
            return site.session().get("https://api.example.com/shows/1", timeout=1)
        except requests.ConnectionError as exc:
            raise wrap(exc) from exc

    if not lost:
        return check_failures(call, errors, site, cases=["refused"])
    found = breaks(call, site, cases=["refused"])
    assert [line.startswith("copy [refused]: Unavailable loses str") for line in found
            ] == [True]


def test_the_copy_rule_can_be_skipped(site):
    check_failures(raising(site, LosesText), errors, site, cases=["500"],
                   skip=("copy",))


def test_a_listing_checks_the_copy_of_its_errors(site):
    two_pages(site)

    def all_shows():
        try:
            return Paged(site.session()).all_shows()
        except Unavailable as exc:
            raise LosesText("all_shows", exc.status) from exc

    with pytest.raises(AssertionError) as caught:
        check_search_stops(all_shows, errors, site, cases=["500"])
    assert str(caught.value).split("\n")[1:] == [
        "copy [500 after 1]: LosesText loses str, args after "
        "pickle, copy.copy, copy.deepcopy"]


def test_a_rule_can_be_skipped(site):
    client = NoRetryAfter(site.session())
    check_failures(lambda: client.get_show(1), errors, site, skip=("E4",))


ROWS = [{"id": str(n)} for n in range(6)]


class Pages(Source):
    name = "pages"
    id_field = "id"
    default_delay = 0.0

    def fetch(self, cursor):
        return ROWS[cursor:cursor + 2], cursor + 2 if cursor < 4 else None


class PagesWithoutId(Pages):
    id_field = ""


@pytest.mark.parametrize("source", [Pages, PagesWithoutId])
def test_the_engine_survives_every_stop(tmp_path, source):
    check_export(source, tmp_path, ROWS)
    # three pages: two sides of 3 appends and of 6 checkpoint saves
    assert len(list(tmp_path.iterdir())) == 1 + 2 * (3 + 6)


def test_a_source_with_its_own_resume_state_loses_rows(tmp_path):
    class OwnState(Pages):
        def fetch(self, cursor):
            done = self._output_dir / "done"
            start = int(done.read_text()) if done.exists() else 0
            done.write_text(str(start + 2))
            return ROWS[start:start + 2], start + 2 if start < 4 else None

    with pytest.raises(AssertionError) as caught:
        check_export(OwnState, tmp_path, ROWS)
    assert ("X2 [stop before append_rows 1]: 2 rows lost, 0 rows twice or unexpected"
            in str(caught.value).split("\n"))


class OwnWriter(Pages):
    """Writes its file itself, so the check has no write to stop at."""

    def run(self, output_dir=None, *, limit=0):
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "pages.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in ROWS))
        return len(ROWS)


class NoSaves(Pages):
    def run(self, output_dir=None, *, limit=0):
        return engine.append_rows("pages", ROWS, output_dir)


@pytest.mark.parametrize("source", [OwnWriter, NoSaves])
def test_an_export_with_no_write_to_stop_is_an_error(tmp_path, source):
    with pytest.raises(ValueError, match="no stop"):
        check_export(source, tmp_path, ROWS)


class SecretCursor(Pages):
    """A URL cursor with a key that the checkpoint leaves out."""

    secret_params = ("ticket",)

    def initial_cursor(self):
        return f"https://api.example.com/p?at=0&ticket={SECRET}"

    def fetch(self, cursor):
        assert f"ticket={SECRET}" in cursor
        at = int(cursor.split("at=")[1].split("&")[0])
        following = f"https://api.example.com/p?at={at + 2}&ticket={SECRET}"
        return ROWS[at:at + 2], following if at < 4 else None

    def restore_cursor(self, cursor, omitted):
        return f"{cursor}&ticket={SECRET}"


def test_an_export_with_a_secret_cursor_survives_every_stop(tmp_path):
    check_export(SecretCursor, tmp_path, ROWS)
    assert not [p for p in tmp_path.rglob("*.json") if SECRET in p.read_text()]


def test_a_source_that_cannot_restore_its_cursor(tmp_path):
    class Lost(SecretCursor):
        restore_cursor = Source.restore_cursor

    with pytest.raises(AssertionError) as caught:
        check_export(Lost, tmp_path, ROWS)
    assert ("X2 [stop after save_checkpoint 2]: the next run raised "
            "MissingParameterError: ") in str(caught.value)


def test_an_export_with_a_private_url_cursor_survives_every_stop(tmp_path):
    class Private(Pages):
        private_url = True

        def initial_cursor(self):
            return f"https://api.example.com/{SECRET}/0"

        def fetch(self, cursor):
            at = int(cursor.rsplit("/", 1)[1])
            following = f"https://api.example.com/{SECRET}/{at + 2}"
            return ROWS[at:at + 2], following if at < 4 else None

    check_export(Private, tmp_path, ROWS)
