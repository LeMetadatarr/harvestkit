"""A failed request keeps its credential out of the log and the exception."""
import json
import logging
import traceback

import pytest
import requests

from harvestkit.engine import PaginatedJSONSource, redact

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
    """Follows next-page URLs, which the service returns with the key."""

    name = "linked_probe"
    default_delay = 0.0
    asked: list

    def initial_cursor(self):
        return "https://api.example.org/x?page=1"

    def fetch(self, cursor):
        self.asked.append(cursor)
        page = len(self.asked)
        following = f"https://api.example.org/x?pageToken=t{page}&api_key={KEY}"
        return [{"n": page}], following if page < 3 else None


def test_the_checkpoint_and_log_hold_no_key(tmp_path, caplog):
    first = Linked()
    first.asked = []
    with caplog.at_level(logging.DEBUG):
        first.run(tmp_path, limit=2)
    saved = (tmp_path / "linked_probe_checkpoint.json").read_text()
    assert KEY not in saved + caplog.text
    assert json.loads(saved)["cursor"] == "https://api.example.org/x?pageToken=t2"


def test_an_old_checkpoint_with_a_key_resumes_and_is_cleaned(tmp_path, caplog):
    old = f"https://api.example.org/x?pageToken=t1&api_key={KEY}"
    path = tmp_path / "linked_probe_checkpoint.json"
    path.write_text(json.dumps({"cursor": old, "total": 0}))
    source = Linked()
    source.asked = []
    with caplog.at_level(logging.DEBUG):
        source.run(tmp_path, limit=1)
    assert source.asked == [old]
    assert KEY not in path.read_text() + caplog.text


@pytest.mark.parametrize("url", [
    "https://en.wikipedia.org/wiki/The_Two_Towers_(2002_film)",
    "https://www.discogs.com/release/249504-Rick-Astley-Never-Gonna-Give-You-Up",
    "https://github.com/LeMetadatarr/harvestkit/commit/3b23365b1f683b4287b9a99491cd81477f84a675",
    "https://musicbrainz.org/artist/f27ec8db-af05-4f36-916e-3d57f91ecf5e",
    "https://image.tmdb.org/t/p/w500/8UlWHLMpgZm9bx6QYh0NFoq67TZ.jpg",
])
def test_a_public_url_stays(url):
    assert redact(url) == url
