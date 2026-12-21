# Pyrates production trace export

Exports Pyrates interaction traces from the production MySQL database to
Parquet files, for later analysis in Python, and builds from them the
pseudonymised dataset given to the research team.

In short:

1. `pyrates-export export v6` copies the V6 traces of the database into one
   Parquet file per day (`data/traces_v6/`). These raw files stay on the
   computer of the owner of the data.
2. `pyrates-export share` builds from these files, without reading the
   database, the dataset for the research team (`data/share_v6/`): new games
   of stable versions only, `game_id` and `class_id` pseudonymised, games with
   personal data in their code left out.
3. Only the dataset file of `data/share_v6/` is sent to the team: never the
   raw files, the key or the review file of the personal data.

The traces of the two versions of the game are exported separately and must
never be mixed:

| | Export V4.5 | Export V6 |
|---|---|---|
| View (setting) | `V4_5_VIEW` | `V6_VIEW` |
| Rows | `id` up to 33,055,807 (last V4.5 trace) | `server_date` is set |
| Date column | `date`: clock of the student's computer, the only one available | `server_date`: server clock, UTC |
| Default range | 2024-11-18 00:00:00 to 2026-11-18 23:59:59 | from 2026-12-01 23:00:00 (2 Dec 2026, 00:00 in Paris: start of the stable data), no end |
| One file per | month | day, in Paris time |
| Output | `data/traces_v4_5/` | `data/traces_v6/` |
| Documentation | doc_traces_V4.5 (not online) | [doc_traces_V6](https://py-rates.fr/docs/traces/V6/en/) ([French](https://py-rates.fr/docs/traces/V6/fr/)) |

Rows whose `game_id` is NULL or empty are excluded from both exports.

The documentation of the V6 traces (doc_traces_V6) is online, in English and in
French: <https://py-rates.fr/docs/traces/V6/en/> and
<https://py-rates.fr/docs/traces/V6/fr/> (index: <https://py-rates.fr/docs/traces/>).
It describes every trace, every column of the view and the changes since V4.5.
Its sources are in the repository of the game (`documentation/traces/V6/`).

### Stable V6 traces

| | |
|---|---|
| Start | 2026-12-02 00:00 in Paris (`server_date` 2026-12-01 23:00:00 UTC) |
| Game version | tag `v2026.12.1` (commit 5d2d705) or later |
| Later versions | `v2026.12.2`: About panel only, traces unchanged |

This game version is the default `--min-version` of `share` (constant
`DEFAULT_MIN_VERSION` of `src/pyrates_export/share.py`, or `V6_MIN_VERSION` in
`.env`). A new start of the stable traces changes this table, the constant and
doc_traces_V6 together.

From this start, the recording of the traces (actions, objects, reasons, columns,
types and texts of the errors) does not change; a version which changed it would get a new start
here and in doc_traces_V6.

The V6 export does not filter the games. For the analysis, keep the games whose first
trace is at or after the start and whose sessions all have a `version` `v2026.12.1`
or later in the `context` of their start (doc_traces_V6). A range starting on that
date is not enough: it also holds the traces of games started before, and those of
pages of an older version kept open. The `share` command (below) applies these filters.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

Then edit `.env`. The `.env` file is git-ignored; none of its values must be
written anywhere else.

For the dataset of the research team, two more settings (see
[Settings of the dataset for the research team](#settings-of-the-dataset-for-the-research-team)):

```bash
# Secret key of the pseudonymisation, generated once (not shown on screen)
echo "PSEUDONYM_KEY=$(python3 -c 'import secrets; print(secrets.token_hex(32))')" >> .env
```

and `NAMES_FILE`, the file of first names of INSEE, downloaded into `data/`.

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

### Settings of the dataset for the research team

- `PSEUDONYM_KEY`: secret key of the pseudonymisation of `game_id` and
  `class_id`, at least 32 characters, generated once (command above). The
  same key gives the same codes from one dataset to the next: keep it (a
  copy in a password manager), never change it once a dataset was sent, and
  never send it with the data. Whoever has the key and the database can go
  back from a code to the game; without the key, nobody can.
- `NAMES_FILE`: file of first names used to search the code for personal
  data. The national file of first names of INSEE (insee.fr, "Fichier des
  prénoms", national file in CSV, `prenoms-<year>-nat_csv.zip`, unzipped)
  is read as is, in the format of 2025 (`sexe;prenom;periode;valeur;rang`)
  or of the former editions (`sexe;preusuel;annais;nombre`); any other file
  holds one first name per line. Keep it under `data/`, for example
  `data/prenoms_insee/prenoms-2025-nat.csv`.
- `NAMES_EXCEPTIONS_FILE` (optional): first names that are also common words
  and must not be counted, one per line (`#` starts a comment). It completes
  the list written in `src/pyrates_export/personal.py`.

## Usage

The commands `inspect`, `export` and `merge` take the export as first
argument: `v4_5` or `v6`. The command `share` only works on V6 traces.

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

### 4. Build the dataset for the research team (V6)

```bash
pyrates-export export v6
pyrates-export share
```

`share` reads the exported V6 files of the range (nothing is read from the
database) and writes one Parquet file to `data/share_v6/`, named after the
first and last days of the range in Paris time, for example
`data/share_v6/traces_v6_share_2026-12-02_2026-12-18.parquet`. The range
defaults to `V6_START` and `V6_END` (no end: up to the end of yesterday), in
UTC as for the export, and can be chosen:

```bash
pyrates-export share --start "2026-12-01 23:00:00" --end "2026-12-18 22:59:59"
```

This range is 2 to 18 December 2026 in Paris time: dates are in UTC, and a
day in Paris (winter) runs from 23:00 the day before to 22:59:59 UTC.

The two steps can run in one command: `export v6 --share` exports the range,
then builds the dataset from the files (`--share-out`, `--min-version`,
`--min-name-count` and `--keep-personal-data` as for `share`). The key and
the file of first names are checked before the export starts.

```bash
pyrates-export export v6 --start "2026-12-01 23:00:00" --end "2026-12-18 22:59:59" --share
```

They stay two steps underneath: the database is read only by `export`, and
`share` can be run again alone, in seconds, after a change of the exceptions,
the range or the minimum version.

The exported files must cover the whole range: otherwise `share` stops and
gives the `export` command to run first.

Options:

| Option | Default | Meaning |
|---|---|---|
| `--start`, `--end` | `V6_START`, `V6_END` | range on `server_date` (UTC), both ends inclusive |
| `--min-version` | `V6_MIN_VERSION`, else `v2026.12.1` | oldest game version accepted for every visit of a game |
| `--min-name-count` | `500` | with the INSEE file, first names given at least this many times since 1900 |
| `--keep-personal-data` | off | do not search the code for personal data |
| `--traces-dir` | `V6_OUT_DIR` | directory of the exported V6 files |
| `--out` | `data/share_v6/traces_v6_share_<first day>_<last day>.parquet` (Paris time) | dataset file |

#### Games kept

A game is kept when all of the following hold, otherwise it is left out as a
whole (never cut):

- **New game.** Its first visit (`session_id` 1) starts in the range. A free
  game starts with `STARTED` on the level of position 1. A class game,
  created beforehand by the teacher, is resumed by the student with its id:
  its first visit starts with `RESUMED` on the level of position 1, with
  `game_time` and `progression` at 0. The games started before the range are
  left out, even when they go on in it.
- **Stable game version.** Every visit of the game in the range has a
  `version` at or after `--min-version` in the `context` of its start
  (`SESSION` `STARTED`). Versions are compared as numbers
  (`v2026.12.14` is after `v2026.12.9`). A visit of an older version (a page
  kept open), a visit without a readable version or a trace without a visit
  number leaves the game out.
- **No personal data in its code** (see below).

#### Pseudonymisation

`game_id` and `class_id` are replaced by codes computed with the secret key
`PSEUDONYM_KEY` (HMAC-SHA256):

| | Code | Example |
|---|---|---|
| Game | `G_` and 10 characters | `G_3K7QF2M9XA` |
| Class | `C_` and 6 characters | `C_8RW4NB` |

- The characters are digits and capital letters without I, L, O and U (base
  32 of Crockford), which cannot be mistaken for 1 and 0.
- The same game always gets the same code, from one dataset to the next, so
  that datasets of successive periods can be put together. Game ids are
  compared without case, as in the database: `abcd1234` and `ABCD1234` get
  the same code.
- Two identifiers of a dataset with the same code stop the dataset, instead
  of mixing two games (about 1 chance in 1,000 for a million games).
- `class_id` is empty for a game outside any class. The rank of the game in
  its class is never exported: it follows the list the teacher keeps with
  the names of the students.
- Every other column is kept as exported, dates to the millisecond included,
  and so is the trace `id`. They only lead back to a trace for someone who has
  access to the database.

#### Personal data in the code

The students may write a first name, an e-mail address or a phone number in
their code, despite the warning of the About panel. The code is never
changed: the code of the editor is rebuilt from the typing traces, and a
first name is often typed in several pieces. A game where personal data is
found is left out as a whole.

- **What is searched:** every state of the code editor, rebuilt from the
  typing traces (code loaded at the start of a level, typed, pasted, erased,
  cut, launched; see `replay.py`, same rules as the replay tool of the game,
  part B.10 of the documentation). A first name typed then erased before a
  launch is thus found. E-mail addresses and French phone numbers are searched
  anywhere in the code; first names of `NAMES_FILE` in the texts (between
  quotes) and the comments, and in the Python names (variables, functions, cut
  into their parts: `nom_lea`, `prenomLea`) of the complete code (loaded,
  launched or left in the editor: a name being typed, `eli` for `elif`, is
  not counted). Accents and case are ignored (`lea` finds `Léa`), and
  characters written as `\u{XXXX}` are read back.
- **What is not counted:** first names that are also common words, words of
  the game or pieces of words often typed in programs (Pierre, Rose, Marin,
  Jack, Mary, `ava` for `avancer`…), the Python keywords and built-in names
  (`else`, `max`…), and the words of `NAMES_EXCEPTIONS_FILE`.
- **What is not searched:** game identifiers that students paste in their
  code (their own game code, sometimes another one): they are left as they
  are (about 1.6 % of the games).
- **Review file:** what was found is written next to the dataset, in
  `<dataset>.personal_data.csv`: code of the game, trace `id`, kind (`email`, `phone`,
  `first_name` in a text or comment, `first_name_in_python_name`), term found
  and the text, comment or line that holds it. Read it after each run: a common word taken for a first name goes
  into `NAMES_EXCEPTIONS_FILE`, and the dataset is built again. **This file
  holds the personal data: it stays with the owner of the data and is never
  sent.**

Order of magnitude, measured on the V4.5 traces of January to June 2025
(56,254 games, 2 million launched programs): 18 games left out (0.03%), all
for first names of students; no e-mail address or phone number.

#### Order of the rows

Rows are sorted by `game_id`, `session_id`, visit start trace first, `date`,
`id`: the activity of each game, visit by visit (numbered by the server in the
order they were opened), in the order of the student's computer, `id` settling
two traces of the same millisecond. The visit start trace (`SESSION`
`STARTED`) is put first in its visit: before game version 2026.12.16 it was
dated about 0.4 s after the level trace that follows it. This is the order to rebuild the code or follow the activity of
a game. `id` alone is the order of arrival on the server, not the order of
the actions (traces are sent in batches, sometimes again later). To place the
visits in real time, or to interleave two visits open at the same time (two
tabs, two computers), use `server_date`, the only clock common to all
computers. See [Working with the V6 traces](#working-with-the-v6-traces).

#### Report and metadata

Each run writes a report next to the dataset, `<dataset>.report.txt`: range
(Paris time and UTC), rules applied, pseudonymisation, order of the rows,
link to the documentation and the numbers below. It holds no personal data and
no key, and can be sent with the dataset. The same numbers are logged, to the
console and to `logs/export.log`:

```
games with traces in the range: ...
excluded, first visit not in the range: ...
excluded, a visit of an older version: ...
excluded, a visit without a readable version or number: ...
excluded, personal data in the code: ...
games kept: ... (... in ... classes)
traces kept: ...
```

The Parquet metadata of the dataset records its range, the minimum version,
the filters, the pseudonymised columns, whether personal data was searched
and the order of the rows (`pq.read_schema(path).metadata`).

Without a `class_id` column in the exported files (exported from a view
older than the teacher space), the dataset has an empty `class_id` and a
warning is logged.

#### What to send to the team

| File | Send? |
|---|---|
| `data/share_v6/traces_v6_share_<first day>_<last day>.parquet` | yes |
| `data/share_v6/…report.txt` | yes (rules and numbers of the dataset) |
| `data/share_v6/…personal_data.csv` | **never** (personal data) |
| `data/traces_v6/` (raw files, real ids) | **never** |
| `PSEUDONYM_KEY`, `.env` | **never** |

With the dataset, give the team the documentation of the V6 traces
([doc_traces_V6](https://py-rates.fr/docs/traces/V6/en/), in
[French](https://py-rates.fr/docs/traces/V6/fr/)) and the sections [Games kept](#games-kept) to
[Order of the rows](#order-of-the-rows) and [Working with the V6 traces](#working-with-the-v6-traces) of this README.

### 5. List the level event combinations (V4.5)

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
- `class_id` (V6) is the class of the game in the teacher space, taken from
  the table `game` by the view: empty for a game outside any class, and the
  class of the game at the time of the export, not at the time of the trace.
  The rank of the game in its class is not in the view (it follows the list
  the teacher keeps with the names of the students).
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

The dataset of the research team, game by game, in the order of the
activity:

```python
import duckdb

traces = duckdb.sql(
    "SELECT * FROM 'traces_v6_share_2026-12-02_2026-12-18.parquet' "
    "ORDER BY game_id, session_id, "
    "(object_name = 'SESSION' AND action_name = 'STARTED') DESC, date, id"
).df()
for game_id, game in traces.groupby("game_id", sort=False):
    ...
```

## Working with the V6 traces

The full description of each trace is in
[doc_traces_V6](https://py-rates.fr/docs/traces/V6/en/). This section gives
the rules to follow them in the right order. They hold for the raw files and
for the dataset of the research team alike.

### Games, visits, levels

- **A game is one student.** `game_id` identifies the game; a student plays
  one game, and the class games of the teacher space have a `class_id`.
- **A visit is one opening of the game in a page** (`session_id`, 1 for the
  first one). The server numbers the visits of a game in the order they are
  opened. Each visit starts with a trace `SESSION` `STARTED`, whose `context`
  gives the device, the browser, the language and the game version, and
  usually ends with `SESSION` `ENDED`. All the traces of a visit come from one
  computer.
- **Levels:** `level_id` is an identifier; `level_position` is the rank of the
  level in the game, to use for the order of the levels. Each time a level is
  entered, a trace `LEVEL` gives how: `STARTED` (first time, with the welcome
  text of the editor), `RESUMED` (back to a level not completed) or
  `RESTARTED` (a completed level played again). Its `code` is the code loaded
  in the editor.

### Order of the actions of the student

To follow what the student did, in order, sort each game by visit, then by
the time of the student's computer:

```sql
ORDER BY game_id, session_id,
         (object_name = 'SESSION' AND action_name = 'STARTED') DESC, date, id
```

| Key | Why |
|---|---|
| `session_id` | the visits in the order they were opened; the code of the editor is rebuilt visit by visit |
| visit start first | the trace `SESSION` `STARTED` opens its visit; before game version 2026.12.16 it was dated about 0.4 s after the level trace that follows it |
| `date` | time of the student's computer, to the millisecond: within one visit it is one clock, which gives the exact order of the actions |
| `id` | settles two traces of the same millisecond |

Do not sort on `id` alone: it is the order of arrival on the server, not the
order of the actions. The traces are sent in batches (every 2 minutes, every
75 traces, at level events and when the page is hidden), and a batch that
could not be delivered is sent again later, after more recent traces.

Do not compare `date` between two visits: they may come from two computers
whose clocks differ (school, then home).

### Real time: `server_date`

`server_date` is the time of each trace on the server clock, in UTC. Use it
to:

- place the visits in real time, measure the pauses between two visits, or
  group the games of a class session;
- interleave two visits of a game open at the same time (two tabs, two
  computers), which the order above shows one after the other:
  `ORDER BY game_id, server_date, id`;
- convert to the time of the classroom:
  `server_date AT TIME ZONE 'Europe/Paris'` (DuckDB).

`server_date` is `date` corrected by the measured error of the student's
clock; the correction gets finer during the visit, so `server_date` is not
strictly increasing inside a visit: do not use it to order the actions of a
visit. If the clock of the computer is changed during a visit, the traces
since the last batch are shifted: they show as a sudden jump of
`server_date - date` inside the visit.

### Durations and code

- `duration` is measured with a timer that ignores changes of the computer
  clock; `game_time` is the time spent in the current level at the start of
  the interaction (seconds).
- The program of each run is in the `code` of the `LAUNCHED` traces. The
  code of the editor between two runs is rebuilt from the code loaded at the
  start of the level and the typing traces (`TYPED`, `ERASED`, `PASTED`,
  `CUT`), visit by visit, in the order above. The game repository has a
  replay of the code that does it (`back-end/dataBase/tools/codeReplay.js`,
  used by the ProgSnap 2 export `export_progsnap2.js`).
- `context` (visits) and `level_config` (levels) are JSON stored as text:
  `json_extract_string(context, '$.version')` in DuckDB,
  `json.loads(...)` in Python.

### Examples (DuckDB)

```python
import duckdb

data = "'data/share_v6/traces_v6_share_2026-12-02_2026-12-18.parquet'"

# The actions of one game, in the order of the student
duckdb.sql(f"""
    SELECT session_id, date, level_position, action_name, object_name, code
    FROM {data} WHERE game_id = 'G_3K7QF2M9XA'
    ORDER BY session_id, (object_name = 'SESSION' AND action_name = 'STARTED') DESC, date, id
""").show()

# The visits of each game: start and end in Paris time, device, game version
duckdb.sql(f"""
    SELECT game_id, session_id,
           min(server_date) AT TIME ZONE 'Europe/Paris' AS start_paris,
           max(server_date) AT TIME ZONE 'Europe/Paris' AS end_paris,
           any_value(json_extract_string(context, '$.device'))
               FILTER (WHERE object_name = 'SESSION' AND action_name = 'STARTED') AS device,
           any_value(json_extract_string(context, '$.version'))
               FILTER (WHERE object_name = 'SESSION' AND action_name = 'STARTED') AS version
    FROM {data} GROUP BY game_id, session_id ORDER BY game_id, session_id
""").show()

# Runs per level: launched programs and games
duckdb.sql(f"""
    SELECT level_position, count(*) AS runs, count(DISTINCT game_id) AS games
    FROM {data} WHERE action_name = 'LAUNCHED'
    GROUP BY level_position ORDER BY level_position
""").show()
```

With pandas, sort the same way:

```python
traces["visit_start"] = (traces.object_name == "SESSION") & (traces.action_name == "STARTED")
traces = traces.sort_values(["game_id", "session_id", "visit_start", "date", "id"],
                            ascending=[True, True, False, True, True])
```

## Tests

```bash
pytest
```

The tests use a fake database connection and small files written on the
fly; they need no credentials and no exported data.

## Data and repository

`data/`, `logs/`, `.env` and all `*.parquet` / `*.csv` files are git-ignored.
Data files must not be committed (size limit and privacy): this holds for the
raw files, the datasets of the team, the review files of the personal data and
the file of first names.
