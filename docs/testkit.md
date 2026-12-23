# Client test kit

`harvestkit.testkit` checks that a client package follows the
[client contract](https://github.com/LeMetadatarr/.github/blob/dev/docs/client-contract.md).
It serves all requests from a local web server, so a client test needs no
network. The rule IDs in the messages are those of the contract.

## A client test

The client takes a session and a time limit. Give it the time limit of the
site, which is 0.2 seconds.

```py
import pytest
from harvestkit.testkit import FakeSite, check_empty, check_failures, check_no_secret

from example import Client, errors

KEY = "dummy-key-5f3a9c"

@pytest.fixture
def site():
    with FakeSite() as site:
        site.reply("/shows/1", {"id": 1, "name": "Severance"})
        site.reply("/search", [])
        yield site

def test_contract(site):
    client = Client(session=site.session(), timeout=site.time_limit, key=KEY)
    check_failures(lambda: client.get_show(1), errors, site)
    check_failures(lambda: client.search_shows("x"), errors, site, skip=("404",))
    check_empty(lambda: client.search_shows("x"), site)
    check_no_secret(lambda: client.get_show(1), KEY, site)
```

If a client takes no session, run the checks inside `with site.everywhere():`
and make the client there. The session and the adapters of the client run as
they are, so its retries, cache and rate limit run too.

## The fake site

| Call | Effect |
| :--- | :----- |
| `site.reply(path_or_regex, body, status=200, headers=None)` | Sets the good reply for a URL path. The newest match wins. A path without a match gives 404. |
| `site.fail(case, after=0)` | Each request fails as `case`, after `after` good requests. |
| `site.ok()` | Ends the failure. |
| `site.requests` | The requests: method, original URL and headers. A retry inside an adapter adds no entry. |
| `site.session()` | A session that sends each request to the site. `response.url` is the original URL. It does not use adapters that you mount on it. |
| `site.everywhere()` | Sends the requests of each `requests` `HTTPAdapter` to the site. A connection that leaves the machine raises `RealNetworkRefused`. |

## The failure cases

| Case | The service | The client raises |
| :--- | :---------- | :---------------- |
| `refused` | refuses the connection | `Unavailable` |
| `time limit` | does not answer in time | `Unavailable` |
| `429` | answers 429 with `Retry-After: 120` | `Unavailable` |
| `500` | answers 500 | `Unavailable` |
| `503` | answers 503 | `Unavailable` |
| `block 200` | sends a block page with status 200 | `Unavailable` |
| `block 403` | sends a block page with status 403 | `Unavailable` |
| `cut body` | declares a longer body than it sends | `Unavailable` |
| `half body` | sends half of the body, with no length, and closes | `UnreadableReply` or `Unavailable` |
| `401` | answers 401 | `AccessDenied` |
| `other layout` | sends an HTML page of another layout | `UnreadableReply` |
| `json list` | sends a list of strings | `UnreadableReply` |
| `json null` | sends `null` | `UnreadableReply` |
| `json object` | sends an object without the expected fields | `UnreadableReply` |
| `404` | answers 404 | `NotFound` |

The `429` case tests that the client raises, not that it waits: 120 seconds is
longer than a client may wait. The check takes the nearest contract class of an
error. So an `AccessDenied` that is a subclass of `Unavailable` does not pass
where `Unavailable` is due.

If the good reply of a path is JSON, an error status also has a JSON body.

The `404` row is for `get_*` calls. For other calls, pass `skip=("404",)`.
`cases=[...]` runs only the cases that you name. `skip` holds case names and
rule IDs, for example `skip=("404", "E4")`.

A reply matches the URL path, or the path with its query. So
`site.reply("/shows?page=2", ...)` sets the second page.

## The checks

`check_failures(call, errors, site)` runs `call` once for each case and lists
all breaks in one `AssertionError`. If `call` returns an iterator, the check
reads it to the end. `errors` is the errors module of the client. Each call
must send a request to the site, else the check raises `ValueError`.

| Rule | The break |
| :--- | :-------- |
| R1 | The call returns a result. |
| E1 | The call raises another class. Or `__cause__` is empty for `refused`, `time limit` or `cut body`, or when an error of `requests` was the reason. |
| E4 | `Unavailable` has no `status` or `retry_after`, or a wrong value. |
| Q1 | The call takes more than twice the time limit plus 0.3 seconds. |
| copy | The error changes, or raises, in `pickle`, `copy.copy` or `copy.deepcopy`. See [Errors that are copied](#errors-that-are-copied). |

A client that does not time out gets a Q1 break and no R1 break. In a strict
`xfail` test, add `raises=AssertionError`, so that an error in the setup of
the test does not count as the known fault.

Set the delay between requests of the client to 0, or Q1 counts it. A client
that keeps state between calls, such as a pause after a 429, must start each
call without that state. If `call` returns a lazy list that is not an
iterator, pass `lambda: list(...)`.

`check_search_stops(call, errors, site)` is for a call that reads several pages
(R3). It runs `call` once without a failure. Then it fails each request after
the first, once for each case but `404`. The call must raise. Make a new client in each
call: if a run does not reach the request that must fail, the check raises
`ValueError`.

`check_no_secret(call, secret, site, caplog_text=None, files=())` runs all
cases and then a good reply. The good reply needs a reply for each URL, and the
call must not raise then. It looks for `secret` in each traceback with its chained errors (E3).
It also looks in the log at DEBUG level, in `caplog_text` and in `files`
(Q5). The check does not read the log records of `urllib3`, which a client
cannot stop. A key in a query shows there at DEBUG level. Put the key in a
header to prevent this. The check records the log itself, so `caplog_text` is only for text that
you got at another time. Give the client the secret in a variable: a traceback
shows the source line of the call.

`check_empty(call, site)` expects an empty list for a reply without hits (R1,
R2). Set that reply with `site.reply` first. A URL without a reply raises
`ValueError`. A call that sends no request raises `ValueError` too, as in
`check_failures` and `check_no_secret`.

`check_export(make_source, output_dir, expected_rows)` runs a harvestkit
`Source` to the end. Then it runs it again in empty folders and stops it before
and after each append of rows and each save of the checkpoint. It runs the
source again and compares the rows with `expected_rows`, without their order
(X2). `make_source` returns a new `Source` each time. Set its delay to 0.
A source with a credential in its cursor declares it in `secret_params` and adds
it again in `restore_cursor` (see [dataset.md](dataset.md)). If it does not,
the check reports the `MissingParameterError` of the next run. The source must
write through the engine. If the run appends no rows or saves no checkpoint
there, the check raises `ValueError`.

## Errors that are copied

A process pool pickles an error to give it to the caller. To copy an exception,
Python calls its class again with `args`, and then restores its attributes. So
`args` must be a valid call of the class.

This class fails: the copy gets the finished message as `what`, and wraps it a
second time.

```py
class Unavailable(Exception):
    def __init__(self, what, status=None):
        super().__init__(f"{what}: no reply")
        self.status = status
```

This class passes:

```py
class Unavailable(Exception):
    def __init__(self, message, status=None, retry_after=None):
        super().__init__(message)
        self.status, self.retry_after = status, retry_after
```

An error of `requests` as the message fails too. `pickle` and `copy.deepcopy`
of a connection error lose the host name in the text of the `urllib3` error
inside it.

```py
raise Unavailable(exc) from exc                      # the copy loses text
raise Unavailable(f"get_show {number}: {exc}") from exc  # passes
```

`check_failures` and `check_search_stops` compare the class, `str`, `args`,
`status` and `retry_after` of the error and of each copy. `skip=("copy",)` turns
the rule off. The class of an error must be at the top level of its module,
where `pickle` can find it.

## What the kit does not check

- R3: a cap or a time limit that cuts a result short.
- R4, R5 and R6: missing values, return types, and argument checks in `iter_*`.
- E2: wrong arguments. E3: that the message names the operation and the item.
- E5: a call that asks several sources.
- Q2: the request rate. Q3, Q4 and Q6: the session, the import and threads.
- X1 and X3: resume code of the package, and the source address and licence of
  each row. X2: the partial mark, and the second try of a failed item.
- That the client sends the secret at all.
- The log records of `urllib3`.
- A secret that the client encodes, such as base64 or URL encoding.
- The log of a logger with `propagate=False`.
- A plain 403, without a block page.
- An adapter that opens its own connections and does not call
  `HTTPAdapter.send`. `site.everywhere()` refuses its connection.
- An adapter that is pinned to IPv6. It cannot reach the site.
- A transport that does not use `requests`, such as `curl_cffi`.
  `site.everywhere()` refuses a connection of the Python `socket` module only.
