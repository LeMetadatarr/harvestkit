# Dataset products

`harvestkit` is a resumable bulk-dataset harvesting engine. The repository does
not ship upstream scrapers; it provides the skeleton that source-specific
scraper clients use to produce JSONL datasets. The engine handles pagination,
checkpointing, deduplication, throttling and resumption, so each concrete
scraper only has to fetch a page and map raw records to flat rows.

## What this repo produces

A `harvestkit` run appends one JSON object per line to a `{name}.jsonl` file.
Each row is the output of the scraper's `map_row()` method, typically a flat
dictionary of primitive fields. A companion `{name}_checkpoint.json` stores the
cursor and total row count so the run can resume after interruption. The repo
also includes `harvestkit.publish`, which pushes the JSONL file to Hugging Face
Datasets.

A run of a complete harvest returns at once and fetches nothing. It logs a
warning with the full path of each file to delete to harvest again:
`{name}_checkpoint.json`, and for a source without an `id_field` also the
dataset file, because no deduplication stops a second copy of each row.

A crash can stop a run while it writes. The next run cuts off a part of a row
at the end of the dataset file and fetches its page again. Deduplication drops
the repeated rows. For a source without an `id_field`, the checkpoint records
where the page starts, and the run cuts off the copy of the page. A page that
the upstream changed in the meantime stays twice.

A dataset that holds fewer rows or bytes than its checkpoint records stops the
run with an error, also after a complete harvest. To start again, delete the
dataset file and the checkpoint. To go on with the gap, pass `--accept-gap`, or
set `accept_gap = True` on the source.

### Credentials in a cursor

The checkpoint leaves out these parts of a cursor, and names them in `omitted`:

- the userinfo of a URL
- a query parameter of a URL, or a key of a dict cursor at any depth, with one of
  these names: `apikey`, `accesskey`, `secretkey`, `privatekey`, `accesstoken`,
  `refreshtoken`, `authtoken`, `clientsecret`, `secret`, `password`, `passwd`,
  `authorization`, `jwt`, `sig`, `signature`. A URL query also loses `key`.
- with `private_url`, all that follows the host of a URL

Names are compared in lower case, without `-`, `_` and `$`. All other values are
stored as they are: **a key under another name in a cursor is stored unless the
source declares it** in `secret_params`, a tuple of names.

A source that needs the omitted parts at a resume adds them in
`restore_cursor()`. By default the run stops with `MissingParameterError`.

Log lines and request errors hide more: they mask each name and path segment
that can be a secret. A source that calls `requests` itself, not `get_json()` or
`get_text()`, must pass its error texts through `harvestkit.redact()`.

## Dataset format

Files are line-delimited JSON (JSONL). UTF-8 encoding. One row per upstream
record.

Core files written to the output directory:

| File | Purpose |
| ---- | ------- |
| `{name}.jsonl` | Dataset rows, one JSON object per line. |
| `{name}_checkpoint.json` | Resume cursor and row total. |

The row schema is defined by each `Source` subclass. A minimal row might look
like this:

```json
{"id": "12345", "title": "Example Show", "year": 2020}
```

When `harvestkit.publish` reads a JSONL file, it coerces types for consistency:

- Fields ending in `_year` are cast to integer when possible.
- Fields ending in `_id` (plus a fixed set such as `soundcloud_id`,
  `bandcamp_id`, `mb_id`, `wikidata_id`) are cast to string.
- A column of booleans is `bool`, a column of integers is `int64`, and a column
  with at least one float is `float64`.
- Columns that mix strings with numbers or booleans become strings.
- Columns that are lists in some rows and scalars in others become lists of
  strings.

## How to generate it

Subclass `PaginatedJSONSource` (or `Source` for non-standard pagination),
implement `map_row()`, register the class, and run it.

```python
from pathlib import Path
from harvestkit import PaginatedJSONSource, register, run_cli

@register
class TVMazeShows(PaginatedJSONSource):
    name = "tvmaze_shows"
    id_field = "id"
    base = "https://api.tvmaze.com/shows"
    results_key = ""
    page_size = 250

    def map_row(self, record):
        return {
            "id": record["id"],
            "name": record["name"],
            "language": record.get("language"),
            "premiered": record.get("premiered"),
        }

if __name__ == "__main__":
    run_cli(TVMazeShows)
```

`-v` of `run_cli` shows the debug lines of `harvestkit` and of your package only,
because those of `urllib3` and `curl_cffi` print each URL with its key. If you
set up logging without `run_cli`, keep those two loggers above `DEBUG`.

Run from the command line:

```bash
python -m my_client tvmaze_shows --limit 1000 --output ./datasets
```

Or dispatch through `harvestkit` after importing the scraper module:

```bash
python -m harvestkit tvmaze_shows --output ./datasets
```

Publish the resulting JSONL to Hugging Face:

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

A push needs a `license`, which depends on the terms of the source. Pass a
[Hugging Face licence id](https://huggingface.co/docs/hub/repositories-licenses),
or `license="other"` with `license_name` and `license_link`. Without a licence,
`publish` raises `ValueError` before any upload. A dry run needs no licence.

`license_name` is an id such as `my-license-1.0`, with lower-case letters and
digits joined by `-` or `.`. `license_link` is an `http(s)` URL without spaces,
or `LICENSE` or `LICENSE.md` for a file of that name in the dataset repo.

The push uploads the card before the data. When the repo has a card, `publish`
changes only its licence keys and keeps all else, so the text that a person
wrote stays. It reads the header as YAML before any upload, and raises when the
header does not parse or states another licence. The row count and the field
list in the text are not updated, and `source_name`, `source_url` and
`attribution` are not written: edit the card to change them.

## Worth publishing on Hugging Face?

Yes. `harvestkit` is the pipeline layer for the LeMetadatarr project, and its
JSONL output is designed to be pushed to Hugging Face Datasets. The publisher
creates a dataset card, resolves repo IDs from named collections, and casts
rows to a consistent Arrow schema. Datasets produced by downstream harvestkit
scrapers are published under the `LeData` namespace as part of themed
collections such as `media-metadata`.

## ML tasks served

- Entity linking and catalog reconciliation across media databases.
- Metadata enrichment for recommendation systems.
- Retrieval and RAG corpora for media questions.
- Dataset construction for training domain-specific scrapers and parsers.
