# Pyrates production trace export

Exports Pyrates interaction traces from the production MySQL database to
Parquet files, for later analysis in Python.

The traces of the two versions of the game are exported separately and must
never be mixed:

| | Export V4.5 | Export V6 |
|---|---|---|
| View (setting) | `V4_5_VIEW` | `V6_VIEW` |
| Rows | `id` up to 33,055,807 (last V4.5 trace) | `server_date` is set |
| Date column | `date`: clock of the student's computer, the only one available | `server_date`: server clock, UTC |
| Default range | 2024-11-18 00:00:00 to 2026-11-18 23:59:59 | from 2026-11-30 23:00:00 (1 Dec 2026, 00:00 in Paris: start of the stable data), no end |
| One file per | month | day, in Paris time |
| Output | `data/traces_v4_5/` | `data/traces_v6/` |
| Documentation | doc_traces_V4.5 | doc_traces_V6 |

Rows whose `game_id` is NULL or empty are excluded from both exports.

### Stable V6 traces

| | |
|---|---|
| Start | 2026-12-01 00:00 in Paris (`server_date` 2026-11-30 23:00:00 UTC) |
| Game version | tag `v2026.11.54` (commit 759d25b) or later |
| Later versions | `v2026.12.1`: some `error_message` texts clearer, types of error unchanged; `v2026.12.2`: About panel only, traces unchanged |

From this start, the recording of the traces (actions, objects, reasons, columns,
types of error) does not change; a version which changed it would get a new start
here and in doc_traces_V6.

The V6 export does not filter the games. For the analysis, keep the games whose first
trace is at or after the start and whose sessions all have a `version` `v2026.11.54`
or later in the `context` of their start (doc_traces_V6). A range starting on that
date is not enough: it also holds the traces of games started before, and those of
pages of an older version kept open.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

Then edit `.env`. The `.env` file is git-ignored; none of its values must be
written anywhere else.

### Access to the database

MySQL is not reached from the Internet. The export opens an SSH tunnel to
the server with your own SSH configuration and key, and connects to MySQL
through it:

- `SSH_HOST`: SSH host or alias from `~/.ssh/config`. `ssh <SSH_HOST>` must
  work without a password prompt (key or agent).
- `MYSQL_HOST` / `MYSQL_PORT`: MySQL as seen from the server, usually
  `localhost` and `3306`.
- `MYSQL_DATABASE`, `MYSQL_USER`, `MYSQL_PASSWORD`: use a read-only MySQL
  user, distinct from the game's, with only the `SELECT` and `SHOW VIEW`
  privileges (`SHOW VIEW` is needed by `inspect` to print the query plan).
  Where the hosting allows per-view grants, restrict them to the two views.

With `SSH_HOST` empty, the export connects directly to
`MYSQL_HOST:MYSQL_PORT`, for example to a tunnel opened by hand:

```bash
ssh -N -L 3307:localhost:3306 <ssh-host>
```

then `MYSQL_HOST=127.0.0.1` and `MYSQL_PORT=3307`.

### Export settings

For each export, `<PREFIX>_VIEW` (view name, case-sensitive),
`<PREFIX>_START`, `<PREFIX>_END`, `<PREFIX>_OUT_DIR` and `<PREFIX>_PERIOD`
(`day`, `week` or `month`), with `<PREFIX>` = `V4_5` or `V6`.

Dates are written `YYYY-MM-DD` or `YYYY-MM-DD HH:MM:SS`, in the time of the
export's date column: the student's computer for V4.5, UTC for V6. Both ends
are inclusive: a date alone covers the whole day, a time covers the whole
second. An empty end means up to the end of yesterday (Paris time for V6),
so that no day is exported while it is still being written.

## Usage

Every command takes the export as first argument: `v4_5` or `v6`.

### 1. Check the access

```bash
pyrates-export inspect v6
```

Prints the server version, the columns of the view, the id bounds of the
configured period and the query plan of one slice. Nothing is exported and
every query reads only a few rows.

### 2. Export the traces

```bash
pyrates-export export v4_5
pyrates-export export v6
```

The range comes from `.env` and can be overridden:

```bash
pyrates-export export v6 --start "2026-12-01" --end "2026-12-05"
pyrates-export export v6 --period week
```

To try the pipeline on a small amount of data, export a single day into a
separate directory:

```bash
pyrates-export export v6 --start "2026-12-01" --end "2026-12-01" --out-dir data/smoke_v6
```

How it works:

- The trace table has no index on its dates: a query on a date reads the
  whole table (more than 36 million rows) and weighs on the shared server.
  The export therefore never filters on a date. It turns the dates of the
  period into id bounds by binary search on `id` (the primary key, which
  grows with time), each step reading about a hundred rows by primary key;
  about 25 steps per bound.
- Each file is then read by id slices of `SLICE_SIZE` ids (100,000 by
  default): `WHERE id >= a AND id < b` plus the fixed filter of the export.
  Rows are streamed and written in chunks, so memory use stays flat.
- Each query is light (a primary-key range read, no sort), but the server
  is shared with the game in production. The export pauses `SLICE_PAUSE`
  seconds (1 by default) between two slices so that the load comes in short
  bursts instead of a continuous read. `--pause 0` disables it.
- Each file is written to a `.tmp` file that is renamed only when it is
  complete. An interrupted run never leaves a partial file behind.
- The export is resumable: a file that already covers its period is skipped.
  A file that covers only part of its period (for example the last month of
  an earlier run) is exported again when the range is extended. Use `--force`
  to re-export everything.
- A lost connection is retried up to three times per file; the SSH tunnel is
  reopened if it dropped.
- Row counts per file are logged to the console and to `logs/export.log`.

Orders of magnitude, measured through the tunnel without pause: a V4.5 month
(1.3 million traces, 13 slices) takes about 15 s and 35 MB; a V6 day of
classes (0.5 to 0.9 million traces, about 8 slices) about 10 s and 35 MB.
The default pause adds one second per slice: about 30 s for a V4.5 month,
11 minutes for the two years of V4.5 traces.

### 3. Get a single file

```bash
pyrates-export merge v6
```

Concatenates the files of one export, in chronological order, into one
Parquet file named after the covered periods, for example
`data/traces_v6_2026-11-27_2026-12-18.parquet`. The copy is streamed, so
memory use stays flat. The per-period files are kept: they are what makes
the export resumable. Merging refuses a directory that mixes V4.5 and V6
files.

`pyrates-export export v6 --merge` runs the export and the merge in one go.

### 4. List the level event combinations (V4.5)

```bash
pyrates-export combinations
```

Reads the exported V4.5 files (not the database) and lists every distinct
`(level_id, action_name, object_name)` combination with its number of rows,
number of distinct games and first/last date seen. The table is printed and
written to `data/analysis/level_event_combinations.csv`.

## What is in the files

- All columns of the view are exported, including any column added to the
  view later. The columns each export cannot do without are checked: a view
  that lacks one is refused.
- Rows are sorted by `id` inside each file. Sort by the date column when the
  chronological order matters.
- Files are defined by id ranges, which follow one another without gap or
  overlap. Since dates are not strictly ordered by id, a few rows of a file
  carry a date of the neighbouring period: about 70 out of 800,000 for a V6
  day (late sends), and about 0.07% of a V4.5 month (students' clocks set
  to another date). Filter on the date column after reading if a strict
  calendar cut matters; no row is lost or duplicated between two files.
- `server_date` (V6) is stored as a UTC timestamp. `date` is stored without
  a time zone, as written by the student's computer.
- `level_id` is an identifier, not the number shown to the player: use
  `level_position` for the order of the game. In the current `level` table,
  positions skip 3: the former levels 3 to 8 are at positions 4 to 9, in the
  V4.5 traces as well.
- Text columns are stored as-is. `code` keeps its newlines, tabs and
  trailing whitespace exactly; characters outside latin1 were written by the
  game as `\u{XXXX}` and are left that way. `level_config` and `context`
  (V6) are JSON stored as text.
- Each file records what it covers in its Parquet metadata: `profile`,
  `period`, `label`, `date_column`, `range_start` (inclusive), `range_end`
  (exclusive), `id_start` (inclusive) and `id_end` (exclusive).

## About the Parquet format

Parquet is an open file format (an Apache project) for storing tables of
data. It plays the same role as CSV, but it is binary and designed for
analysis. pandas, DuckDB, R, Spark and most data tools read it natively.

How it differs from CSV:

- **Typed**: each column has a type stored in the file (integer, date,
  text...). When read back, a date is a date and an empty value is a real
  NULL; nothing has to be re-parsed.
- **Columnar**: data is stored column by column rather than row by row. A tool
  can read only `game_id` and `level_id` without loading the `code` column,
  which is much faster on tens of millions of rows.
- **Compressed** (Snappy): a Parquet file is typically 5 to 10 times smaller
  than the equivalent CSV.
- **No text ambiguity**: there is no separator or quoting to escape, so the
  newlines in the `code` column are preserved exactly.

The trade-off is that a Parquet file cannot be opened in a text editor or
directly in Excel. To get a CSV for another tool, convert it with pandas
(install pandas first with `pip install pandas`):

```python
import pandas as pd

traces = pd.read_parquet("data/traces_v6/traces_2026-12-01.parquet")
traces.to_csv("traces_2026-12-01.csv", index=False)
```

## Reading the data

The examples below need pandas (`pip install pandas`) or DuckDB (already
installed with this project).

```python
import pandas as pd

traces = pd.read_parquet("data/traces_v4_5/traces_2025-01.parquet")
```

```python
import duckdb

duckdb.sql("SELECT COUNT(*) FROM 'data/traces_v6/traces_*.parquet'")
```

## Tests

```bash
pytest
```

The tests use a fake database connection and need no credentials.

## Data and repository

`data/`, `logs/`, `.env` and all `*.parquet` / `*.csv` files are git-ignored.
Data files must not be committed (size limit and privacy).
