# Run a harvest
<!-- agent-hint
covers: resume, crash repair, gaps, damaged files, refresh
source: harvestkit/engine.py, harvestkit/checkpoint.py, harvestkit/manifest.py
generated: no
verify: python ../.github/scripts/check_examples.py
see: dataset.md
-->

A run continues from the checkpoint. This page tells what happens after a stop, and how to collect all again.

## Refresh

`--refresh`, or `run(refresh=True)`, collects all again in the folder `{name}.refresh`. The dataset stays as it is until the collection is complete. Then its files replace the old ones.

```python
# squares.py
from pathlib import Path
from harvestkit import Source, read_manifest


class Squares(Source):
    name = "squares"
    default_delay = 0  # this source sends no request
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

```text
partial
complete
{"n": 2, "value": 4}
{"n": 2, "value": 8}
```

- When a refresh stops, the next `--refresh` continues it. A run without the option goes on with the old dataset.
- A dataset with several sources is replaced when each of them was refreshed.
- A refresh that ends with failed items, or with no rows, does not replace the dataset. Its files stay in the folder, and the next `--refresh` starts again.
- A source that the site cut short, see [A site that cuts the catalogue short](write-a-source.md#a-site-that-cuts-the-catalogue-short), does not stop the replacement. The manifest stays `partial` with the reason `cut`, and `publish` treats the dataset as partial. The old file stays when the new one lacks some of its rows, also when the `row_options` are equal. With an `id_field`, only a missing id counts. So each refresh of a cut source that lacks old rows keeps one more full copy of the dataset. In a shared dataset, a cut source keeps what it has collected while another source is still to be refreshed. harvestkit 0.4.1a1 and older reads a cut dataset as complete.
- The files that a source keeps in `self._output_dir` are collected again, and an old file that the refresh does not write stays.
- For a source that was renamed or removed, rename its file `{source}_checkpoint.json`, in the dataset folder and in `{name}.refresh`, for example to `{source}_checkpoint.json.removed`. Otherwise the refresh waits for it.
- A refresh replaces the rows of its sources. When the new dataset lacks rows of the old one, the old file stays as `{name}.jsonl.kept-1`, or the next free number, with a warning. See [Options that select rows](#options-that-select-rows).
- The exception is a dataset with rows that no checkpoint accounts for, such as those of a removed source or of a harvest by an older version. With an `id_field`, the old rows that the refresh did not collect are then added, and the manifest counts them in `kept_rows`. Without an `id_field`, or when an old row with an empty one was not collected again, the old file stays as `{name}.jsonl.kept-1`, or the next free number.
- `--refresh` also works for a source with its own `run()`, when that `run()` uses the harvest of the engine. Another one ends with a message, and the dataset is unchanged.

## Options that select rows

A source names the attributes that select which rows it collects. The checkpoint
records their values.

```py
class Albums(Source):
    row_options = ("start", "end")
```

When the old and the new harvest have the same values, a row that the new one
lacks is gone from the catalogue, and the refresh drops it. The old file stays
in all other cases: a source was cut short, the values differ, the source has `row_options = None` (the
default), the checkpoint records no values, or a harvest went on with other
values. A source that has no such option sets `row_options = ()`. A source
without an `id_field` compares whole rows, so a changed row counts as lost.

With an `id_field`, only the id counts: a row whose values changed is not lost,
and its old values are not kept. The same rule covers each other JSONL file that
the refresh replaces, such as a sidecar. There a whole row counts.

The warning names the kept file and its size, and the manifest lists it in
`kept_files`. harvestkit deletes no kept file. A source without `row_options`
keeps one at each refresh in which the catalogue removed a row, so delete the
files that you do not need.

## Resume

A run of a complete harvest fetches nothing and logs a warning. To harvest again, use `--refresh`, or move away the files that the warning names. A refresh replaces the dataset. To keep it and collect other rows, such as a higher range of ids, use `--output` with another folder.

A crash can stop a run while it writes. The next run cuts off a part of a row at the end of the dataset file and fetches its page again. This cut never removes a whole row. Deduplication drops the repeated rows. For a source without an `id_field`, the checkpoint records where the page starts, and the run cuts off the copy of the page. A page that the site changed in the meantime stays two times. This repair is for the dataset only, so such a stop can double rows of a sidecar.

The checkpoint and the manifest are each replaced in one step. A run flushes its writes to the operating system, so a killed process loses nothing. It puts the files on the disk at its end, and before a refresh replaces a dataset.

## Lost and damaged files

A dataset that holds fewer rows or bytes than its checkpoint records stops the run with `MissingDataError`, also after a complete harvest. To start again, move away the dataset file and the checkpoint. To go on with the gap, pass `--accept-gap`. Or set `accept_gap = True` on the source. It works with `run()` and on the command line.

For a source without an `id_field`, rows that no checkpoint records are renamed to `{name}.jsonl.kept-1`, or the next free number, with a warning, and the harvest starts from its first page. This applies when the checkpoint is gone, and to rows that you put in the file before the first run. A checkpoint of a run that stopped before its first page records no rows. To add rows to such a dataset, do not move its checkpoint. A checkpoint of another source that records rows keeps the file, and the run adds its rows. The exception is a checkpoint of harvestkit 0.1.x from a source that is not registered: it names no dataset, so it does not keep the file. A source with an `id_field` keeps the file and drops the rows that it has.

The manifest names the kept file in `kept_files`. If the run then stops before its first page, the old rows are only in the `.kept-N` file. To get them back, rename that file to `{name}.jsonl`. The next run renames it again unless you also put back its checkpoint.

If the dataset file is a link, the link is renamed. The file that it points to does not change, and the new dataset is a plain file in the output folder.

A damaged checkpoint or manifest does not stop a run. The file is renamed to `<file>.damaged-1`, with a warning. For a damaged checkpoint the source starts again from its first page and drops the rows that the dataset has. When the rows cannot be told apart by id, the dataset is renamed to `{name}.jsonl.kept-1` and is collected again. A damaged manifest is written again from the checkpoints. No row is deleted.

---
[← Prev](write-a-source.md) · [Home](index.md) · [Next →](dataset.md)
