"""Keeps credentials out of the log, the errors and the checkpoint."""
from __future__ import annotations

import re
from typing import Any, Optional, Tuple
from urllib.parse import unquote, unquote_plus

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


# userinfo, also in a URL without a scheme
_USERINFO = r"(://|(?<![\w/:])//)[^/?#\s'\"]+@"
# how deep a URL inside a parameter of a URL is read
_DEPTH = 3
_DECODINGS = 8
# The checkpoint leaves out these names only: lower case, without "-", "_" and "$".
# What is not listed is stored as it is, so that a stopped harvest can resume.
_CURSOR_SECRETS = frozenset("""apikey accesskey secretkey privatekey accesstoken refreshtoken
authtoken clientsecret secret password passwd authorization jwt sig signature""".split())
_CURSOR_USERINFO = re.compile(r"^((?:[a-z][a-z0-9+.-]*:)?//)[^/?#\s]*@", re.IGNORECASE)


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


def _plain_name(name: str) -> str:
    return re.sub(r"[-_$]", "", name.lower())


def _storable(cursor: Any, omitted: set, declared: Tuple[str, ...] = (),
              private: bool = False) -> Any:
    """*cursor* without the credentials that it names: URL userinfo, and the
    query parameters and dict keys in ``_CURSOR_SECRETS`` or *declared*. A URL
    query loses ``key`` too. *private* masks all that follows the host of a URL.
    The names of what is left out go into *omitted*."""
    names = _CURSOR_SECRETS.union(map(_plain_name, declared))
    if isinstance(cursor, dict):
        kept = {}
        for name, value in cursor.items():
            if isinstance(name, str) and _plain_name(name) in names and value not in (None, ""):
                omitted.add(name)
            else:
                kept[name] = _storable(value, omitted, declared, private)
        return kept
    if isinstance(cursor, (list, tuple)):
        return [_storable(v, omitted, declared, private) for v in cursor]
    if not isinstance(cursor, str):
        return cursor
    url = _CURSOR_USERINFO.sub(r"\1", cursor)
    if url != cursor:
        omitted.add("userinfo")
    # query and fragment pieces, each after its separator
    head, *pieces = re.split("([?#&;])", url)
    if private and ("://" in head or head.startswith("/")):
        masked = _mask_path(url, True)
        if masked != url:
            omitted.add("path")
        return masked
    dropped = False
    for separator, piece in zip(pieces[::2], pieces[1::2]):
        name, _, value = piece.partition("=")
        name = unquote_plus(name)
        if value and _plain_name(name) in names | {"key"}:
            omitted.add(name)
            dropped = True
            continue
        # the first parameter kept after a dropped "?" takes its place
        if dropped and separator in "&;" and not re.search("[?#]", head):
            separator = "?"
        head += separator + piece
    return head


def _loggable(cursor: Any, private: bool) -> Any:
    """*cursor* for a log line, with the wide guess of :func:`redact`: a log
    that hides too much loses nothing."""
    if isinstance(cursor, dict):
        return {name: "***" if _secret_name(str(name)) else _loggable(value, private)
                for name, value in cursor.items()}
    if isinstance(cursor, (list, tuple)):
        return [_loggable(v, private) for v in cursor]
    return redact(cursor, private) if isinstance(cursor, str) else cursor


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
