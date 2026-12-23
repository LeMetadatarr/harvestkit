# Dataset files
<!-- agent-hint
covers: files, rows, complete or partial, the manifest, column types
source: harvestkit/manifest.py, harvestkit/checkpoint.py, harvestkit/publish.py
generated: no
verify: python ../.github/scripts/check_examples.py
see: publish.md
-->

A harvest writes three files to the output folder.

| File | Content |
| :--- | :--- |
| `{name}.jsonl` | One JSON object on each line, in UTF-8 |
| `{name}_checkpoint.json` | Cursor and number of rows |
| `{name}_manifest.json` | `complete` or `partial`, and why |
| `{name}.jsonl.kept-N` | An old dataset that a refresh or a run did not fully take over. See [run.md](run.md) |

The rows have the keys that the source gives them, for example `{"id": "12345", "title": "Example Show", "year": 2020}`.

## Complete or partial

The manifest is `partial` before the first fetch. It is `complete` when each source of the dataset reached its end and left nothing out. The sources of a dataset are those with a checkpoint for it. A checkpoint of an older version names no dataset. When its source has another name than the dataset, it counts only when the module of that source is imported.

A source that writes under several names, one for each query, returns all of them from `sources_of_dataset()`. A query that did not run then shows in the manifest.

```json
{
  "dataset": "shows",
  "sources": {
    "shows": {"state": "partial", "reason": "failed items", "failed": {"count": 2, "ids": ["17", "93"]}}
  },
  "state": "partial",
  "rows": 71250
}
```

| `reason` | Meaning |
| :--- | :--- |
| `stopped` | The source did not reach its end. Run it again |
| `failed items` | `fetch()` called `item_failed`. `failed` has the count and the first 20 ids. Collect again with `--refresh` |
| `lost rows` | The run went on with `--accept-gap`, or the dataset file of a shared dataset was gone |
| `not started` | A source of `sources_of_dataset()`, or of a refresh, did not run yet |

`rows` is absent while a run writes. `harvestkit.read_manifest(name, folder)` gives the manifest. Do not run two sources of one dataset at the same time.

## Credentials in a cursor

The checkpoint keeps no credential. [Credentials](credentials.md) says which parts of a cursor it leaves out, and what `restore_cursor()` adds again.

## Column types in a published dataset

- The key `year`, and a key that ends in `_year`, becomes an integer. A value that is not a number becomes null.
- A key that ends in `_id` becomes a string.
- A column of booleans is `bool`, of integers `int64`, and with at least one float `float64`.
- A column that mixes strings with numbers or booleans is `string`.
- A column that is a list in some rows and a single value in others is a list of strings.

---
[← Prev](run.md) · [Home](index.md) · [Next →](publish.md)
