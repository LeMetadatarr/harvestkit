"""A failed request keeps its credential out of the log and the exception."""
import json
import logging
import os
import subprocess
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import requests
from urllib.parse import quote, unquote_plus

from harvestkit.credentials import _storable
from harvestkit.engine import MissingParameterError, PaginatedJSONSource, redact

KEY = "DUMMYSECRET123"


class Source(PaginatedJSONSource):
    name = "redact_probe"
    default_delay = 0.0
    backoff_base = 0.0


class Refuse(requests.adapters.BaseAdapter):
    def __init__(self, status):
        super().__init__()
        self.status = status

    def send(self, request, **kwargs):
        if self.status is None:
            try:
                raise OSError(f"cannot reach {request.url}")
            except OSError as e:
                raise requests.ConnectionError(f"Max retries exceeded with url: {request.url}",
                                               request=request) from e
        response = requests.Response()
        response.status_code, response.url, response.request = self.status, request.url, request
        response.headers["Set-Cookie"] = f"session={KEY}"
        return response

    def close(self):
        pass


@pytest.mark.parametrize("status", [401, None])
@pytest.mark.parametrize("name", ["key", "api_key", "apiKey", "access_token", "Password", "sig"])
def test_no_credential_in_log_or_exception(caplog, status, name):
    source = Source()
    source.session().mount("https://", Refuse(status))
    source.session().headers["X-Api-Key"] = KEY
    with caplog.at_level(logging.DEBUG), pytest.raises(requests.RequestException) as info:
        source.get_json(f"https://user:{KEY}@api.example.org/games", {name: KEY, "page": 1})
    exc = info.value
    text = [caplog.text, str(exc), repr(exc.args), "".join(traceback.format_exception(exc)),
            exc.request.url, repr(dict(exc.request.headers))]
    if exc.response is not None:
        text += [exc.response.url, repr(dict(exc.response.headers))]
    assert not [t for t in text if KEY in t]
    assert "page=1" in str(exc) and "retrying" in caplog.text


SECRET_NAMES = [
    "api_key", "apikey", "apiKey", "APIKey", "key", "access_key", "app_key", "auth_key",
    "consumer_key", "token", "access_token", "access_token[]", "data[api.key]", "secret",
    "client_secret", "password", "passwd", "pwd", "auth", "oauth", "credential",
    "credentials", "jwt", "sig", "signature", "X-Amz-Signature", "session", "sid",
    "session_id", "sessionid", "jsessionid", "X-Api-Key", "pass", "passphrase",
    "bearer", "APIkey", "XAPIkey", "user_pass",
]
PLAIN_NAMES = ["page", "monkey", "keyboard", "donkey_id", "author", "design", "q", "offset",
               "passenger", "compass", "bypass"]


@pytest.mark.parametrize("name", SECRET_NAMES)
@pytest.mark.parametrize("template", ["?{}=", "?a=1;{}=", "#{}=", "/x;{}="])
def test_a_secret_name_is_masked(name, template):
    text = redact("https://api.example.org/x" + template.format(name) + KEY)
    assert KEY not in text and "***" in text


@pytest.mark.parametrize("name", PLAIN_NAMES)
def test_a_plain_name_stays(name):
    url = f"https://api.example.org/x?{name}=value"
    assert redact(url) == url


@pytest.mark.parametrize("path, token", [
    ("/v1/9f8B7c6D5e4F3a2B1c0D9e8Fq/feed", "9f8B7c6D5e4F3a2B1c0D9e8Fq"),
    ("/u/AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw/getMe", "AAHdqTcvCH1vG"),
    ("/s/Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MA==", "Zm9vYmFyYmF6"),
])
def test_a_token_in_the_path_is_masked(path, token):
    assert token not in redact("GET https://api.example.org" + path + " failed")


def test_a_private_url_shows_only_the_host(caplog):
    source = Source()
    source.private_url = True
    source.session().mount("https://", Refuse(401))
    with pytest.raises(requests.HTTPError) as info:
        source.get_json("https://api.example.org/u/hunter2")
    assert "hunter2" not in str(info.value) + caplog.text


def test_an_os_error_with_two_arguments(monkeypatch, caplog):
    source = Source()

    def get(url, **kwargs):
        raise OSError(5, f"cannot read {url}?api_key={KEY}")

    monkeypatch.setattr(source.session(), "get", get)
    with pytest.raises(OSError) as info:
        source.get_json("https://api.example.org/x")
    assert KEY not in str(info.value) + caplog.text


class Linked(PaginatedJSONSource):
    """Follows the next URL that the site gives."""

    name = "linked_probe"
    default_delay = 0.0
    following: str

    def initial_cursor(self):
        return "https://api.example.org/x?page=1"

    def fetch(self, cursor):
        self.asked.append(cursor)
        return [{"n": len(self.asked)}], self.following

    def __init__(self, following=None):
        super().__init__()
        self.following = following
        self.asked = []


class Keyed(Linked):
    def restore_cursor(self, cursor, omitted):
        return f"{cursor}{'&' if '?' in cursor else '?'}" + "&".join(
            f"{name}={KEY}" for name in omitted)


def checkpoint(path):
    return json.loads((path / "linked_probe_checkpoint.json").read_text())


@pytest.mark.parametrize("url", [
    "https://api.example.org/x?sort_key=name&page=2",
    "https://api.example.org/x?session=2024&page=2",
    "https://api.example.org/x?pageToken=CAUQAA0123&page=2",
    "https://api.example.org/x#section",
])
def test_ordinary_parameters_stay_and_resume(tmp_path, url):
    Linked(url).run(tmp_path, limit=1)
    assert checkpoint(tmp_path)["cursor"] == url and "omitted" not in checkpoint(tmp_path)
    again = Linked(url)
    again.run(tmp_path, limit=2)
    assert again.asked == [url]


SECRET_URLS = [
    ("https://api.example.org/x?page=2&api_key=" + KEY,
     "https://api.example.org/x?page=2", "api_key"),
    ("https://api.example.org/x?api_key=" + KEY + "&page=2",
     "https://api.example.org/x?page=2", "api_key"),
    ("https://user:" + KEY + "@api.example.org/x", "https://api.example.org/x", "userinfo"),
    ("https://" + KEY + "@api.example.org/x?page=2",
     "https://api.example.org/x?page=2", "userinfo"),
    ("https://api.example.org/x#auth_token=" + KEY, "https://api.example.org/x", "auth_token"),
    ("https://api.example.org/x?page=2#access_token=" + KEY,
     "https://api.example.org/x?page=2", "access_token"),
]


@pytest.mark.parametrize("url, stored, name", SECRET_URLS)
def test_a_secret_stays_out_of_the_checkpoint_and_the_log(tmp_path, caplog, url, stored, name):
    source = Linked(url)
    with caplog.at_level(logging.DEBUG):
        source.run(tmp_path, limit=2)
    # within the run the cursor is fetched exactly as the site gave it
    assert source.asked[1] == url
    assert checkpoint(tmp_path)["cursor"] == stored
    assert checkpoint(tmp_path)["omitted"] == [name]
    assert KEY not in json.dumps(checkpoint(tmp_path)) + caplog.text


@pytest.mark.parametrize("url, stored, name", SECRET_URLS)
def test_a_resume_without_the_parameter_stops(tmp_path, url, stored, name):
    Linked(url).run(tmp_path, limit=1)
    again = Linked(url)
    with pytest.raises(MissingParameterError, match=name):
        again.run(tmp_path)
    assert not again.asked
    assert checkpoint(tmp_path)["omitted"] == [name]


@pytest.mark.parametrize("url, stored, name", SECRET_URLS)
def test_a_resume_of_a_source_that_adds_the_parameter(tmp_path, url, stored, name):
    Keyed(url).run(tmp_path, limit=1)
    again = Keyed(url)
    again.run(tmp_path, limit=2)
    assert again.asked == [again.restore_cursor(stored, [name])]
    assert KEY not in json.dumps(checkpoint(tmp_path))


def test_an_old_checkpoint_with_a_key_resumes_and_is_cleaned(tmp_path, caplog):
    old = f"https://api.example.org/x?pageToken=t1&api_key={KEY}"
    path = tmp_path / "linked_probe_checkpoint.json"
    path.write_text(json.dumps({"cursor": old, "total": 0}))
    source = Linked(None)
    with caplog.at_level(logging.DEBUG):
        source.run(tmp_path, limit=1)
    assert source.asked == [old]
    assert KEY not in path.read_text() + caplog.text


VERBOSE_CLIENT = """
import logging, sys
from harvestkit import PaginatedJSONSource, run_cli


class Client(PaginatedJSONSource):
    name = "verbose_probe"
    default_delay = 0.0

    def initial_cursor(self):
        return sys.argv[1]

    def fetch(self, cursor):
        logging.getLogger(__name__).debug("client debug line")
        return [self.get_json(cursor)], None


run_cli(Client, ["-v", "--output", sys.argv[2]])
"""


def test_verbose_does_not_print_the_url_of_urllib3(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    script = tmp_path / "client.py"
    script.write_text(VERBOSE_CLIENT)
    url = f"http://127.0.0.1:{server.server_port}/x?api_key={KEY}"
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1]), "NO_PROXY": "*"}
    try:
        done = subprocess.run([sys.executable, str(script), url, str(tmp_path)], env=env,
                              capture_output=True, text=True, timeout=60, check=True)
    finally:
        server.shutdown()
    assert "client debug line" in done.stderr
    assert KEY not in done.stdout + done.stderr


TOKEN = "9f8B7c6D5e4F3a2B1c0D9e8Fq"


@pytest.mark.parametrize("url, stored", [
    ("https://api.example.org/u/hunter2?page=2", "https://api.example.org/***"),
    ("/u/hunter2", "/***"),
])
def test_a_private_url_cursor_keeps_only_the_host(tmp_path, caplog, url, stored):
    source = Linked(url)
    source.private_url = True
    with caplog.at_level(logging.DEBUG):
        source.run(tmp_path, limit=2)
    assert source.asked[1] == url
    assert checkpoint(tmp_path)["cursor"] == stored
    assert checkpoint(tmp_path)["omitted"] == ["path"]
    assert "hunter2" not in caplog.text
    again = Linked(url)
    again.private_url = True
    with pytest.raises(MissingParameterError, match="path"):
        again.run(tmp_path)


KEPT, OUT = True, False
NAMES = [(name, OUT, OUT) for name in [
    "api_key", "apikey", "apiKey", "API-KEY", "access_key", "secret_key", "private_key",
    "access_token", "refresh_token", "auth_token", "client_secret", "secret", "$secret",
    "password", "passwd", "Authorization", "jwt", "sig", "signature"]]
# name, kept in a URL query, kept in a dict cursor
NAMES += [("key", OUT, KEPT), ("Key", OUT, KEPT)]
NAMES += [(name, KEPT, KEPT) for name in [
    "resumptionToken", "$skiptoken", "pagination_token", "next_page_key", "pageToken",
    "token", "session", "sid", "auth", "pwd", "pass", "sort_key", "consumer_key", "app_key",
    "X-Amz-Signature", "monkey", "q"]]


@pytest.mark.parametrize("value", ["hunter", "12345678901", KEY])
@pytest.mark.parametrize("name, in_query, in_dict", NAMES)
def test_the_checkpoint_leaves_out_listed_names_only(name, in_query, in_dict, value):
    base = "https://api.example.org/x?page=2"
    for url, without in [(f"{base}&{name}={value}", base), (f"/x?{name}={value}&p=1", "/x?p=1")]:
        omitted = set()
        assert _storable(url, omitted) == (url if in_query else without)
        assert omitted == (set() if in_query else {name})
    for cursor, without in [({name: value, "p": 1}, {"p": 1}),
                            ([{"n": ({name: value},)}], [{"n": [{}]}])]:
        omitted = set()
        stored = _storable(cursor, omitted)
        assert stored == (json.loads(json.dumps(cursor)) if in_dict else without)
        assert omitted == (set() if in_dict else {name})


BASE64 = "/9j4AAQSkZJRgABAQ+Ab/9f8B7c6D5e4F3a2B1c0D9e8Fq=="


@pytest.mark.parametrize("cursor", [
    BASE64, "//" + BASE64, f"/v1/{TOKEN}/feed", TOKEN, f"opaque/{TOKEN}", "a&b;c#d",
    "https://api.example.org", "https://api.example.org/x?api_key=&page=2",
    "https://api.example.org/x?next=" + quote("https://api.example.org/y?api_key=1", safe=""),
    [BASE64, 12345678901, None],
])
def test_any_other_value_is_stored_exactly(cursor):
    omitted = set()
    assert _storable(cursor, omitted) == cursor and not omitted


@pytest.mark.parametrize("cursor", [
    "https://api.example.org/x?resumptionToken=" + KEY,
    "https://api.example.org/x?$skiptoken=" + KEY,
    "https://api.example.org/x?pagination_token=hunter",
    "https://api.example.org/x?next_page_key=" + KEY,
    "https://api.example.org/x?pageToken=CAUQAA0123",
    {"resumptionToken": KEY, "next_page_key": "hunter", "key": "k1"},
    BASE64,
])
def test_a_stopped_harvest_resumes_at_the_exact_cursor(tmp_path, cursor):
    Linked(cursor).run(tmp_path, limit=1)
    again = Linked(cursor)
    again.run(tmp_path, limit=2)
    assert again.asked == [cursor]
    assert "omitted" not in checkpoint(tmp_path)


class Declaring(Linked):
    secret_params = ("X-Amz-Signature", "t")


@pytest.mark.parametrize("cursor, stored, omitted", [
    ("https://api.example.org/x?T=hunter&page=2", "https://api.example.org/x?page=2", "T"),
    ({"x_amz_signature": "hunter", "page": 2}, {"page": 2}, "x_amz_signature"),
])
def test_a_source_declares_its_own_secret_names(tmp_path, caplog, cursor, stored, omitted):
    with caplog.at_level(logging.DEBUG):
        Declaring(cursor).run(tmp_path, limit=2)
    assert checkpoint(tmp_path)["cursor"] == stored
    assert checkpoint(tmp_path)["omitted"] == [omitted]
    assert "hunter" not in caplog.text


@pytest.mark.parametrize("cursor", [
    "https://api.example.org/x?token=hunter", {"session": "hunter"},
    [{"consumer_key": "hunter"}], f"https://api.example.org/v1/{TOKEN}/feed",
])
def test_the_log_hides_more_than_the_checkpoint(tmp_path, caplog, cursor):
    with caplog.at_level(logging.DEBUG):
        Linked(cursor).run(tmp_path, limit=2)
    assert checkpoint(tmp_path)["cursor"] == cursor
    assert "hunter" not in caplog.text and TOKEN not in caplog.text


VALUES = ["hunter", "12345678901", KEY]
KEY_NAMES = ["key", "api_key", "apiKey", "consumer_key", "app_key", "user_key", "client_key",
             "subscription-key", "license_key", "licenseKey", "access_key", "private_key"]
SECRET_CASES = [f"https://api.example.org/x?page=2&{name}={value}"
                for name in KEY_NAMES + ["token", "password", "sig"] for value in VALUES]
SECRET_CASES += [f"https://api.example.org/x?session={KEY}",
                 f"https://api.example.org/v1/{TOKEN}/feed", f"/v1/{TOKEN}/feed",
                 f"https://user:hunter@api.example.org/x", "//user:hunter@api.example.org/x",
                 "//hunter@api.example.org/x?page=2",
                 f"https://api.example.org/x#access_token=hunter"]
INNER = "https://api.example.org/y?page=3&api_key=hunter"
for depth in range(1, 13):
    INNER = quote(INNER, safe="")
    SECRET_CASES.append(f"https://api.example.org/x?next={INNER}")
SECRET_CASES.append("https://api.example.org/x?q=" + quote("page=2&password=hunter", safe=""))
SECRETS = ["hunter", "12345678901", KEY, TOKEN]


def _exposed(text):
    for _ in range(8):
        if any(secret in text for secret in SECRETS):
            return True
        text = unquote_plus(text)
    return False


@pytest.mark.parametrize("url", SECRET_CASES)
def test_every_secret_case_is_gone_from_the_error_text(url):
    assert not _exposed(redact(f"401 for url: {url}" if "://" in url else f"'{url}'"))


@pytest.mark.parametrize("url", [
    "https://api.example.org/x?next=" + quote("https://api.example.org/y?page=3", safe=""),
    "https://api.example.org/x?cursor=CAUQAA%3D%3D", "https://api.example.org/x?filter=a%3D1",
])
def test_an_ordinary_value_stays_in_the_error_text(url):
    assert redact(url) == url
