# Publish
<!-- agent-hint
covers: publish, licence, card, collections, partial datasets
source: harvestkit/publish.py
generated: no
verify: python ../.github/scripts/check_examples.py
see: dataset.md
-->

`harvestkit.publish` pushes `{name}.jsonl` to a Hugging Face dataset. It needs the extra `hf`.

```bash
uv pip install --prerelease=allow "harvestkit[hf]"
python -m harvestkit.publish --name shows --output out --dry-run
python -m harvestkit.publish --name shows --output out --license cc-by-nc-sa-4.0 --source-name Example --source-url https://example.com
```

A dry run builds the dataset and uploads nothing. The function takes the same values. Three names differ: `output_dir` for `--output`, `repo_id` for `--repo`, and `private=False` for `--public`. `dry_run=True` and `require_complete=True` are the other switches.

```py
from pathlib import Path
from harvestkit import publish

publish("shows", license="cc-by-nc-sa-4.0", source_name="Example", source_url="https://example.com",
        output_dir=Path("out"))
```

| Option | Default | Effect |
| :--- | :--- | :--- |
| `--name` | | Name of the dataset file |
| `--output` | `~/.cache/metadatarr/scrapers` | Folder of the file |
| `--license` | | Hugging Face licence id. An upload needs it |
| `--license-name`, `--license-link` | | Name and link, for `--license other` only |
| `--source-name`, `--source-url`, `--attribution` | | Text of a card that does not exist yet |
| `--collection` | `media-metadata` | Also `drugs-and-substances` |
| `--org` | `LeData` | Namespace |
| `--repo` | `{org}/{collection}-{name}` | Repo id. `_` in the name becomes `-` |
| `--public` | private | Make a new repo public. The visibility of a repo that exists does not change, so a push to a public repo is public |
| `--token` | `HF_TOKEN`, or the saved login | Hugging Face token |
| `--require-complete` | off | Refuse a dataset that is partial, or whose state is unknown |

## Licence

harvestkit chooses no licence, because it depends on the terms of the source. Pass a [Hugging Face licence id](https://huggingface.co/docs/hub/repositories-licenses). For another licence, pass `other` with a name and a link. The name is an id such as `my-license-1.0`, with lower-case letters and digits joined by `-` or `.`. The link is an `http(s)` URL without spaces, or `LICENSE` or `LICENSE.md` for a file of the dataset repo. Without a licence, `publish` raises `ValueError` before any upload.

## Card

The card goes up before the data. When the repo has a card, `publish` changes only its licence keys and its state lines. A card without state lines gets them only when the dataset is partial or its state is unknown. The row count and the field list stay as they are, and the source options are not written: edit the card for those. A header that does not parse as YAML, or that still states another licence after the change, raises before any upload. A new card has the row count, the field list and the source.

A partial dataset is pushed with a warning, and the card says that it is partial. A file with fewer rows than the manifest records is partial also. Without a manifest, the checkpoints decide.

With no manifest and no checkpoint, nothing says whether the dataset is whole. `publish` then warns "state unknown", and the card says that the state is unknown. With `--require-complete` it raises before any request.

---
[← Prev](dataset.md) · [Home](index.md) · [Next →](credentials.md)
