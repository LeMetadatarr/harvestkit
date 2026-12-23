# harvestkit
<!-- agent-hint
covers: what harvestkit does, install, one example, links
source: harvestkit/engine.py, harvestkit/__init__.py, pyproject.toml
generated: no
verify: python ../.github/scripts/check_examples.py
see: docs/index.md
-->

harvestkit collects a catalogue into a JSONL file. It saves its position after each page, so a run that stops can continue. A source client writes only how to fetch one page.

## Install

Python 3.11 or later.

```bash
git clone https://github.com/LeMetadatarr/harvestkit
cd harvestkit
uv venv
source .venv/bin/activate
uv pip install --prerelease=allow .
```

The extra `hf` installs the Hugging Face publisher. The extra `stealth` installs `unblock_requests` for a source that needs it: `uv pip install --prerelease=allow ".[hf,stealth]"`.

## Example

The API and its two pages are made up.

```python
from pathlib import Path
from harvestkit import PaginatedJSONSource


class Shows(PaginatedJSONSource):
    name = "shows"
    id_field = "id"
    base = "https://api.example.com/shows"
    page_size = 2

    def map_row(self, record):
        return {"id": record["id"], "name": record["title"]}


print(Shows().run(Path("out")))
print(Path("out/shows.jsonl").read_text(), end="")
```

```text
3
{"id": 1, "name": "First Show"}
{"id": 2, "name": "Second Show"}
{"id": 3, "name": "Third Show"}
```

## Documentation

| Page | Content |
| :--- | :--- |
| [Index](docs/index.md) | The reading order |
| [Write a source](docs/write-a-source.md) | The source classes and the command line |
| [Run a harvest](docs/run.md) | Resume, gaps and refresh |
| [Dataset files](docs/dataset.md) | Rows, manifest, complete or partial |
| [Publish](docs/publish.md) | Push a dataset to Hugging Face |
| [Credentials](docs/credentials.md) | What the checkpoint and the log hide |
| [Client test kit](docs/testkit.md) | Check a client package against the client contract |

## Licence

Apache-2.0.
