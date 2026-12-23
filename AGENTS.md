# AGENTS.md

harvestkit collects catalogues into JSONL files that a later run can continue.

| Path | Content |
| :--- | :--- |
| `harvestkit/engine.py` | Source classes, the run loop and the command line |
| `harvestkit/checkpoint.py`, `manifest.py` | Files, resume, refresh |
| `harvestkit/credentials.py` | What the files and the log hide |
| `harvestkit/publish.py` | Hugging Face publisher |
| `harvestkit/testkit.py` | Client test kit |
| `tests/` | Tests |

Setup and tests:

```bash
uv venv
uv pip install --prerelease=allow -e ".[hf,test]"
.venv/bin/pytest
```

Rules:

- Only a complete refresh replaces rows. A run without it cuts off only a part of a row, or the copy of a page that it writes again.
- No credential goes to a checkpoint or a log.
- Never edit `harvestkit/version.py`.
