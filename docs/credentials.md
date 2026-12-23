# Credentials
<!-- agent-hint
covers: what the checkpoint and the log hide, private_url, restore_cursor, redact
source: harvestkit/credentials.py, harvestkit/engine.py
generated: no
verify: python ../.github/scripts/check_examples.py
see: write-a-source.md
-->

A cursor can be a URL or a dictionary that holds a key. The checkpoint leaves out these parts of it, and names them in `omitted`:

- the userinfo of a URL
- a query parameter of a URL, or a key of a dictionary cursor at any depth, with one of these names: `apikey`, `accesskey`, `secretkey`, `privatekey`, `accesstoken`, `refreshtoken`, `authtoken`, `clientsecret`, `secret`, `password`, `passwd`, `authorization`, `jwt`, `sig`, `signature`. A URL query also loses `key`
- with `private_url`, all that follows the host of a URL

Names are compared in lower case, without `-`, `_` and `$`. All other values are stored as they are. **A key under another name is stored unless the source declares it** in `secret_params`, a tuple of names.

A source that needs the omitted parts at a resume adds them in `restore_cursor(cursor, omitted)`. By default the run stops with `MissingParameterError`.

With `private_url` a URL cursor loses its position. When the source has an `id_field` and each row has an id, the run starts again from the first page and drops the rows that the dataset has. To continue at the exact page, use a cursor that is not a URL, for example the page number.

Log lines and request errors hide more: they mask each name and path segment that can be a secret. A source that calls `requests` itself, and not `get_json()` or `get_text()`, passes its error texts through `harvestkit.redact()`.

```python
from harvestkit import redact

print(redact("https://user:pass@api.example.com/list?api_key=abc123&page=2"))
```

```text
https://***@api.example.com/list?api_key=***&page=2
```

When you set up logging without `run_cli`, keep the loggers of `urllib3` and `curl_cffi` above `DEBUG`, because their debug lines print each URL.

---
[← Prev](publish.md) · [Home](index.md)
