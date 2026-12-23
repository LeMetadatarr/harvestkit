# harvestkit

Resumable bulk-dataset harvesting engine — checkpoint, dedup, paginate,
throttle — for [LeMetadatarr](https://github.com/LeMetadatarr) source
clients. Extracted from [metadatarr](https://github.com/TigreGotico/metadatarr)'s
scraper engine into its own standalone package.

Every harvester walks the same skeleton: resume from a saved cursor, fetch a
page, map raw records to flat rows, dedup by an id field, append to JSONL,
checkpoint, throttle, repeat. `harvestkit` captures that skeleton once so a
concrete scraper only has to answer two questions:

- `Source.initial_cursor()` — where a fresh run starts.
- `Source.fetch(cursor)` — given a cursor, return `(rows, next_cursor)`; a
  `next_cursor` of `None` means the harvest is complete.

## Install

```bash
pip install harvestkit
# or, for the HuggingFace publisher:
pip install "harvestkit[hf]"
# or, for Cloudflare-guarded sources:
pip install "harvestkit[stealth]"
```

## Usage

Most JSON REST catalogues need nothing more than `PaginatedJSONSource`: set
`base`/`results_key`/`page_size` and implement `map_row`. HTML catalogues use
`PaginatedHTMLSource`. Anything stranger overrides `Source.fetch` directly and
still gets resume/dedup/checkpoint for free.

```python
from harvestkit import PaginatedJSONSource, register, run_cli

@register
class TVMazeShows(PaginatedJSONSource):
    name = "tvmaze_shows"
    id_field = "id"
    base = "https://api.tvmaze.com/shows"
    results_key = ""  # top-level list
    page_size = 250

    def map_row(self, record):
        return {"id": record["id"], "name": record["name"]}

if __name__ == "__main__":
    run_cli(TVMazeShows)
```

Run it:

```bash
python -m my_client tvmaze_shows --limit 1000
```

Or, once a client module has imported and registered its `Source` subclasses,
dispatch by name through harvestkit's own CLI:

```bash
python -m harvestkit --list
python -m harvestkit tvmaze_shows
```

`{name}_manifest.json` beside the dataset says whether it is `complete` or
`partial`, and `publish` warns about a partial one. `--refresh` collects all again
and replaces the dataset only when the new one is complete. See
[docs/dataset.md](docs/dataset.md).

harvestkit itself registers no sources — it's a library. `--list` prints
nothing until a client has imported its scrapers into the process.

## Publishing to HuggingFace

```python
from harvestkit import publish

publish(
    "tvmaze_shows",
    license="cc-by-sa-4.0",
    source_name="TVmaze",
    source_url="https://www.tvmaze.com",
    attribution="Data provided by TVmaze.com, licensed under CC BY-SA 4.0.",
    collection="media-metadata",
    org="LeData",
)
```

`license` is required to push, and harvestkit never chooses one: read the terms
of the source first. Use a
[Hugging Face licence id](https://huggingface.co/docs/hub/repositories-licenses).
For any other licence, pass `license="other"` with `license_name` and
`license_link`. The source and attribution arguments are optional, and they go
on a new dataset card. An existing card keeps its text, and only its licence
keys change; see [docs/dataset.md](docs/dataset.md) for the accepted forms. The
command takes the same values:

```bash
python -m harvestkit.publish --name tvmaze_shows --license cc-by-sa-4.0 \
    --source-name TVmaze --source-url https://www.tvmaze.com
```

`collection` is looked up in `harvestkit.publish.COLLECTIONS` (a plain dict
mapping collection keys to HF repo-id prefixes) to build
`{org}/{prefix}-{name}`. Pass `repo_id=...` to override entirely.

## Client test kit

`harvestkit.testkit` checks that a client package follows the client contract
of the org, against a local fake web server. See
[docs/testkit.md](docs/testkit.md).

## Checkpoint location

Datasets and checkpoints default to `~/.cache/metadatarr/scrapers` — kept
as-is for back-compat with existing metadatarr-era datasets on disk. Override
with `Source.run(output_dir=...)` or `--output`.

## License

Apache-2.0.
