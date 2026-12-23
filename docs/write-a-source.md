# Write a source
<!-- agent-hint
covers: Source, PaginatedJSONSource, PartitionedJSONSource, PaginatedHTMLSource, HTTP settings, the command line
source: harvestkit/engine.py, harvestkit/__main__.py
generated: no
verify: python ../.github/scripts/check_examples.py
see: run.md
-->

A source is a class that says where a harvest starts and how to fetch one page. This page shows a source of your own and the ready classes.

## Example

`Source.fetch(cursor)` returns the rows of one page and the next cursor. A next cursor of `None` ends the harvest.

```python
from pathlib import Path
from harvestkit import Source


class Squares(Source):
    name = "squares"
    default_delay = 0  # this source sends no request

    def fetch(self, cursor):
        rows = [{"n": n, "value": n * n} for n in range(cursor, cursor + 2)]
        return rows, cursor + 2 if cursor < 2 else None


print(Squares().run(Path("out")))
```

```text
4
```

The first cursor is `0`. Override `initial_cursor()` for another one. A cursor is any value that JSON can hold.

## Attributes of a source

| Attribute | Meaning |
| :--- | :--- |
| `name` | Name of the source, of its checkpoint and of the dataset |
| `dataset_name` | Name of the dataset, when several sources write one |
| `id_field` | Row key that removes repeated rows. A row with an empty value is kept |
| `default_delay` | Seconds between requests, 1.0 by default. `--delay` replaces it. The HTTP classes wait it. A `fetch()` of your own calls `self.throttle.wait()` before each request |
| `sidecars` | Names of other JSONL files that `fetch()` appends to in `self._output_dir`. A run repairs their last line too |

`fetch()` calls `self.item_failed(item_id)` for an item that it could not get. The dataset is then partial.

## A site that cuts the catalogue short

Some sites answer only the first part of a long list. `fetch()` then calls
`self.cut_short(name)` with a name of the part, and gives no next cursor for it.
The dataset is partial, and a refresh still replaces it.

```python
# capped.py
from pathlib import Path
from harvestkit import Source, read_manifest


class Capped(Source):
    name = "capped"
    default_delay = 0  # this source sends no request

    def fetch(self, cursor):
        if cursor == 2:  # the site answers no more than two entries
            self.cut_short("films")
            return [], None
        return [{"n": cursor}], cursor + 1


folder = Path("capped-data")
Capped().run(folder)
manifest = read_manifest("capped", folder)
print(manifest["state"], manifest["sources"]["capped"])
```

```text
partial {'state': 'partial', 'reason': 'cut', 'cut': ['films']}
```

A run of the complete harvest fetches nothing. `--refresh` asks the site again.

## Ready classes

| Class | Set | Write |
| :--- | :--- | :--- |
| `PaginatedJSONSource` | `base`, `results_key` (default `results`), `page_size` (default 100), `skip_param`, `limit_param`, `extra_params` | `map_row(record)`, which returns a row or `None` to drop it |
| `PartitionedJSONSource` | As above | `map_row` and `partitions()`, a stable list of query parameter sets |
| `PaginatedHTMLSource` | `url_template` with `{page}`, `first_page`, `list_selector` | `parse_page(soup, page)`, which returns rows |

`PaginatedJSONSource` reads the end from a list shorter than `page_size` at `results_key`. An empty `results_key` means that the reply is the list. A reply without a list there raises `ReplyError`. For an API that leaves the key out of its last page, set `missing_key_is_end = True`.

`PaginatedHTMLSource` reads the end from a page without rows. A block page has no rows also. Set `list_selector` to a CSS selector that each page of the catalogue has: a page without rows and without it raises `ReplyError`. Without a selector, only a first page without rows raises.

The HTTP classes send the `User-Agent` of `user_agent`, wait 30 seconds (`timeout`) for a reply, and try a request 4 times (`max_retries`). The wait between tries grows by 10 seconds (`backoff_base`). Override `session()` to use another `requests.Session`.

## Command line

`register` gives the class a name for the command line. `run_cli` reads the options.

```py
from harvestkit import register, run_cli

register(Shows)

if __name__ == "__main__":
    run_cli(Shows)
```

With the `Shows` class of the [README](../README.md) and the lines above in `shows.py`, run `python shows.py --output out --limit 1000`. harvestkit registers no source, so `harvestkit --list` prints nothing on its own. A program that imports several sources calls `harvestkit.__main__.main(["shows", "--output", "out"])` to run one by its name.

| Option | Effect |
| :--- | :--- |
| `--output DIR` | Folder of the files. The default is `~/.cache/metadatarr/scrapers` |
| `--delay SECONDS` | Time between requests |
| `--limit N` | Stop after the page that brings the dataset to `N` rows |
| `--accept-gap` | Go on when the dataset lost rows |
| `--refresh` | Collect all again |
| `-v` | Debug lines of harvestkit and of your package |

Override `add_cli_arguments(parser)` and `configure(args)` for options of your own.

---
[← Prev](index.md) · [Home](index.md) · [Next →](run.md)
