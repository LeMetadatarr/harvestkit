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
warning. To harvest again, use [`--refresh`](#refresh), or delete the files that
the warning names:
`{name}_checkpoint.json`, and for a source without an `id_field` also the
dataset file, because no deduplication stops a second copy of each row.

A crash can stop a run while it writes. The next run cuts off a part of a row
at the end of the dataset file and fetches its page again. It never removes a
whole row. A source that appends to other JSONL files in `self._output_dir`
names them in `sidecars`, and the run repairs their last line too. Deduplication drops
the repeated rows. For a source without an `id_field`, the checkpoint records
where the page starts, and the run cuts off the copy of the page. A page that
the upstream changed in the meantime stays twice.

A dataset that holds fewer rows or bytes than its checkpoint records stops the
run with an error, also after a complete harvest. To start again, move the
dataset file and the checkpoint away. To go on with the gap, pass
`--accept-gap`, or set `accept_gap = True` on the source.

The checkpoint and the manifest are each replaced in one step. A run flushes its
writes to the operating system, so a killed process loses nothing. It puts the
files on the disk at its end, and before a refresh replaces a dataset.

A damaged checkpoint or manifest does not stop a run. The file is renamed to
`<file>.damaged-1`, with a warning. For a damaged checkpoint the source starts
again from its first page and drops the rows that the dataset has. When the rows
cannot be told apart by id, the dataset is renamed to `{name}.jsonl.kept-1` and
is collected again. A damaged manifest is written again from the checkpoints. No
row is deleted.

### The end of a catalogue

`PaginatedJSONSource` reads the end from a short list or an empty list at
`results_key`. A reply without a list there, such as an error text, raises
`ReplyError`. For an API that leaves the key out of its empty last page, set
`missing_key_is_end = True`. An empty `results_key` means that the reply is the
list itself.

`PaginatedHTMLSource` reads the end from a page without rows. A block page has
no rows also. Set `list_selector` to a CSS selector that each page of the
catalogue has: a page without rows and without it raises `ReplyError`. Without a
selector, only a first page without rows raises.

### Complete or partial

`{name}_manifest.json` says whether the dataset is `complete` or `partial`. It
is `partial` before the first fetch. It is `complete` when each source of the
dataset reached its end and left nothing out. The sources of a dataset are those
with a checkpoint for it. A checkpoint of an older version names no dataset, so a
second source of an old folder shows only when its module is imported.

A source that writes under several names, one for each query, returns all of
them from `sources_of_dataset()`. A query that did not run then shows in the
manifest.

```json
{
  "dataset": "tvmaze_shows",
  "sources": {
    "tvmaze_shows": {
      "state": "partial",
      "reason": "failed items",
      "failed": {"count": 2, "ids": ["17", "93"]}
    }
  },
  "state": "partial",
  "rows": 71250
}
```

| `reason` | Meaning |
| -------- | ------- |
| `stopped` | The source did not reach its end. Run it again. |
| `failed items` | `fetch()` called `self.item_failed(item_id)` for items that it could not get. `failed` has their count and the first 20 ids. |
| `lost rows` | The run went on with `--accept-gap`, or the dataset file of a shared dataset was gone. |
| `not started` | A source of `sources_of_dataset()`, or of a refresh, did not run yet. |

`rows` is absent while a run writes. In Python, `harvestkit.read_manifest(name,
folder)` gives the manifest. Do not run two sources of one shared dataset at the
same time.

`publish` pushes a `partial` dataset with a warning, and the dataset card says
that it is partial. `require_complete=True` (`--require-complete`) refuses it.
A file with fewer rows than the `rows` of its manifest is partial also.
Without a manifest, the checkpoints decide.

### Refresh

`--refresh`, or `run(refresh=True)`, collects all again in the folder
`{name}.refresh`. The dataset stays as it is until the new one is complete. Then
the new files replace the old ones. When a refresh stops, the next `--refresh`
continues it, and a run without the flag goes on with the old dataset.

```python
# squares.py
from pathlib import Path
from harvestkit import Source, read_manifest

class Squares(Source):
    name = "squares"
    default_delay = 0
    power = 2

    def fetch(self, cursor):
        rows = [{"n": n, "value": n ** self.power} for n in range(cursor, cursor + 2)]
        return rows, cursor + 2 if cursor < 4 else None

folder = Path("datasets")
Squares().run(folder, limit=2)
print(read_manifest("squares", folder)["state"])
Squares().run(folder)
print(read_manifest("squares", folder)["state"])

cubes = Squares()
cubes.power = 3
cubes.run(folder, refresh=True, limit=2)
print((folder / "squares.jsonl").read_text().splitlines()[2])
cubes.run(folder, refresh=True)
print((folder / "squares.jsonl").read_text().splitlines()[2])
```

It prints:

```text
partial
complete
{"n": 2, "value": 4}
{"n": 2, "value": 8}
```

A dataset with several sources is replaced when each of them was refreshed. A
refresh that ends with failed items, or with no rows, does not replace the
dataset: its files stay in the folder, and the next `--refresh` starts again.
The files that a source keeps in `self._output_dir` are collected again too, and
an old file that the refresh does not write stays.

For a source that was renamed or removed, rename its file
`{source}_checkpoint.json`, in the dataset folder and in `{name}.refresh`, for
example to `{source}_checkpoint.json.removed`. The next `--refresh` then does not
wait for it.

A refresh keeps the rows that no checkpoint accounts for, such as the rows of
such a source, or of a harvest by an older version. With an `id_field`, the old
rows that the refresh did not collect are added to the new dataset, and the
manifest counts them in `kept_rows`. Without an `id_field`, the old file stays
beside the new one as `{name}.jsonl.kept-1`. A row with an empty `id_field`
cannot be matched: when the refresh does not collect the same row, it is not
added, and the old file stays as `{name}.jsonl.kept-1` in the same way.

On the command line, `--refresh` also works for a source with its own `run()`,
when that `run()` uses the harvest of the engine. Another one ends with a message,
and the dataset is unchanged.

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

With `private_url` a URL cursor loses its position. When the source has an
`id_field` and each row has an id, a run that continues starts again from the
first page and drops the rows that the dataset has. To continue at the exact
page, use a cursor that is not a URL, for example the page number, and build the
URL in `fetch()`.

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
| `{name}_manifest.json` | `complete` or `partial`, and why. |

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
