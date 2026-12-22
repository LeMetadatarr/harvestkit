"""A failed request keeps its credential out of the log and the exception."""
import logging
import traceback

import pytest
import requests

from harvestkit.engine import PaginatedJSONSource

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
