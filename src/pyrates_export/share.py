"""Dataset for the research team, built from the exported V6 files.

Nothing is read from the database: the exported files are filtered and the
identifiers replaced, and the result is written to a single Parquet file.

- New games only: a game is kept when its first visit (session 1) starts in
  the range. A free game starts with the trace STARTED of the level of
  position 1; a class game, created beforehand by the teacher, is resumed by
  the student, so its first visit starts with RESUMED on the level of position
  1, with no time spent and no progression yet.
- Game version: a game is kept when every visit of the game in the range has
  a version at or after the minimum version in the context of its start
  (SESSION STARTED). A visit without a readable version, or a trace without a
  visit number, excludes the game.
- Pseudonymisation: game_id and class_id are replaced by HMAC-SHA256 codes
  computed with a secret key kept in .env. The same game always gets the same
  code, from one dataset to the next, and nobody can go back to the game
  without the key. The other columns are kept as exported (dates to the
  millisecond).
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from pyrates_export.export import COMPRESSION, read_metadata
from pyrates_export.personal import find_personal_data
from pyrates_export.profiles import V6
from pyrates_export.replay import REPLAY_ACTIONS, Trace, texts_to_search

log = logging.getLogger(__name__)

# First game version of the stable V6 traces (README, "Stable V6 traces"; doc_traces_V6)
DEFAULT_MIN_VERSION = "v2026.12.1"
MIN_KEY_LENGTH = 32
GAME_PREFIX = "G_"
CLASS_PREFIX = "C_"
# Codes in base 32 without the letters easy to confuse (Crockford: no I, L, O, U),
# 5 bits per character. Games: 50 bits, two of a million games share a code with a
# probability under 1 in 1,000; classes: 30 bits, the same for 1,500 classes. Two
# identifiers of a dataset with the same code stop the dataset (never seen in practice).
CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
GAME_CODE_LENGTH = 10
CLASS_CODE_LENGTH = 6
# Order of the traces of a visit (documentation of the traces V6, "Time of the traces"):
# before game version 2026.12.16 the visit start trace was dated about 0.4 s after the
# level trace that follows it in the visit; it is put first.
SESSION_START_FIRST = "(object_name = 'SESSION' AND action_name = 'STARTED') DESC"
ORDER_TEXT = "game_id, session_id, visit start trace first, date, id"

_VERSION_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)")


def parse_version(text: str) -> list[int]:
    match = _VERSION_RE.match(text.strip())
    if not match:
        raise SystemExit(f"Invalid version {text!r}: write it like v2026.12.1.")
    return [int(part) for part in match.groups()]


def pseudonym(key: bytes, kind: str, value) -> str:
    """Code of one identifier: HMAC-SHA256 of "<kind>:<value>" with the secret key.

    Game ids are compared without case in the database: the code is computed
    on the lower-case id, so that the same game always gets the same code.
    """
    if kind == "game":
        text, prefix, length = str(value).lower(), GAME_PREFIX, GAME_CODE_LENGTH
    else:
        text, prefix, length = str(value), CLASS_PREFIX, CLASS_CODE_LENGTH
    number = int.from_bytes(hmac.new(key, f"{kind}:{text}".encode("utf-8"), hashlib.sha256).digest(), "big")
    characters = []
    for _ in range(length):
        number, rest = divmod(number, 32)
        characters.append(CODE_ALPHABET[rest])
    return prefix + "".join(characters)


def _codes(key: bytes, kind: str, values: list) -> list[str]:
    codes = [pseudonym(key, kind, value) for value in values]
    if len(set(codes)) != len(codes):
        raise SystemExit(
            f"Two {kind} identifiers of the dataset got the same code: make the codes longer"
            f" ({kind.upper()}_CODE_LENGTH in share.py) before sharing this dataset."
        )
    return codes


@dataclass
class ShareReport:
    games_in_range: int = 0
    games_started_before: int = 0
    games_old_version: int = 0
    games_without_version: int = 0
    games_personal_data: int = 0
    games_kept: int = 0
    class_games_kept: int = 0
    classes_kept: int = 0
    traces_kept: int = 0

    def lines(self) -> list[str]:
        return [
            f"games with traces in the range: {self.games_in_range:,}",
            f"excluded, first visit not in the range: {self.games_started_before:,}",
            f"excluded, a visit of an older version: {self.games_old_version:,}",
            f"excluded, a visit without a readable version or number: {self.games_without_version:,}",
            f"excluded, personal data in the code: {self.games_personal_data:,}",
            f"games kept: {self.games_kept:,} ({self.class_games_kept:,} in {self.classes_kept:,} classes)",
            f"traces kept: {self.traces_kept:,}",
        ]


def _exported_files(traces_dir: Path, start: datetime, end: datetime) -> list[Path]:
    """V6 files of the directory that overlap the range; the range must be fully covered."""
    infos = []
    for path in sorted(traces_dir.glob("traces_*.parquet")):
        try:
            metadata = read_metadata(path)
            if metadata["profile"] != V6.name:
                raise SystemExit(f"{path} is a file of export {metadata['profile']}, not v6.")
            infos.append(
                (datetime.fromisoformat(metadata["range_start"]),
                 datetime.fromisoformat(metadata["range_end"]), path)
            )
        except KeyError:
            raise SystemExit(f"{path} was not written by the export of this tool.") from None
    infos = sorted(info for info in infos if info[1] > start and info[0] < end)
    covered = start
    for file_start, file_end, path in infos:
        if file_start > covered:
            break
        covered = max(covered, file_end)
    if covered < end:
        raise SystemExit(
            f"The exported files of {traces_dir} do not cover the range from {start} to {end}"
            f" (covered up to {covered}). Run: pyrates-export export v6 --start ... --end ..."
        )
    return [path for _, _, path in infos]


def _exclude_personal_data(
    con, key: bytes, names, exceptions, findings_path: Path, columns=(),
) -> int:
    """Remove from `kept` the games whose code holds personal data; write the findings.

    The code editor is rebuilt from the typing traces (replay.py), visit by
    visit, and every text it held is searched: a first name typed then erased
    before a launch is found too.
    """
    actions = ", ".join(f"'{a}'" for a in REPLAY_ACTIONS)
    wanted = ["id", "date", "session_id", "level_id", "action_name", "object_name", "reason_name", "value", "code",
              "context"]
    selected = ", ".join(c if not columns or c in columns else f"NULL AS {c}" for c in wanted)
    query = (
        f"SELECT g, {selected} "
        "FROM t JOIN kept USING (g) "
        f"WHERE action_name IN ({actions}) OR (object_name = 'SESSION' AND action_name = 'STARTED') "
        f"ORDER BY g, session_id, {SESSION_START_FIRST}, date, id"
    )
    relation = con.sql(query)
    reader = (relation.to_arrow_reader(100_000) if hasattr(relation, "to_arrow_reader")
              else con.execute(query).fetch_record_batch(100_000))
    found: dict[tuple, tuple] = {}   # (game, kind, term) -> first finding
    searched = 0

    def search_game(g: str, traces: list[Trace]) -> None:
        nonlocal searched
        seen: set[tuple] = set()
        for item in texts_to_search(traces):
            if (item.text, item.complete) in seen:
                continue
            seen.add((item.text, item.complete))
            searched += 1
            # A piece of a typing burst (editor unknown) is not searched for first names: pieces of words
            for finding in find_personal_data(item.text, names if item.rebuilt else frozenset(), exceptions,
                                              python_names_too=item.complete):
                key_ = (g, finding.kind, finding.term.lower())
                if key_ not in found:
                    found[key_] = (item.trace.id, finding.term, finding.excerpt)

    current, traces = None, []
    for batch in reader:
        columns = [batch.column(i).to_pylist() for i in range(batch.num_columns)]
        for g, *values in zip(*columns):
            if g != current:
                if traces:
                    search_game(current, traces)
                current, traces = g, []
            traces.append(Trace(*values))
    if traces:
        search_game(current, traces)

    excluded = {g for g, _, _ in found}
    rows = sorted(
        (pseudonym(key, "game", g), trace_id, kind, term, excerpt)
        for (g, kind, _), (trace_id, term, excerpt) in found.items()
    )
    log.info("Code editor rebuilt from the typing traces: %s texts searched", f"{searched:,}")
    if rows:
        findings_path.parent.mkdir(parents=True, exist_ok=True)
        with open(findings_path, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["game_code", "trace_id", "kind", "term", "excerpt"])
            writer.writerows(rows)
        log.info("Personal data found in %d game(s), excluded; findings for review: %s",
                 len(excluded), findings_path)
    con.register("excluded_games", pa.table({"g": pa.array(sorted(excluded), pa.string())}))
    con.execute("DELETE FROM kept WHERE g IN (SELECT g FROM excluded_games)")
    return len(excluded)


def write_report(
    out_path: Path, report: ShareReport, start: datetime, end: datetime, min_version: str,
    searched: bool, names_source: str,
) -> Path:
    """Report of one dataset, next to it (`<dataset>.report.txt`).

    It holds no personal data and no key: it can be sent with the dataset.
    """
    from datetime import timedelta, timezone
    from zoneinfo import ZoneInfo

    paris = ZoneInfo("Europe/Paris")
    utc = lambda moment: moment.replace(tzinfo=timezone.utc)
    last = end - timedelta(microseconds=1)
    if searched:
        personal = (
            "searched in every state of the code editor, rebuilt from the typing traces (code loaded, typed, pasted,"
            " erased, launched): e-mail addresses and French phone numbers anywhere in the code,"
            " first names in the texts and comments (also when erased) and in the Python names of the complete code"
            " (loaded, launched or left in the editor)"
            + (f" ({names_source})" if names_source else "")
            + "; a game where one is found is left out as a whole (the code is never changed)"
        )
    else:
        personal = "not searched (--keep-personal-data)"
    lines = [
        "Pyrates V6 traces - dataset for the research team",
        "=" * 49,
        "",
        f"Dataset: {out_path.name} ({out_path.stat().st_size / 1e6:.1f} MB, Parquet)",
        f"Built: {datetime.now(paris):%Y-%m-%d %H:%M} (Paris time)",
        "",
        "Range",
        f"- from {utc(start).astimezone(paris):%Y-%m-%d %H:%M:%S} to {utc(last).astimezone(paris):%Y-%m-%d %H:%M:%S} (Paris time)",
        f"- server_date from {start:%Y-%m-%d %H:%M:%S} to {last:%Y-%m-%d %H:%M:%S} (UTC), both inclusive",
        "",
        "Games kept",
        "- new games: first visit (session_id 1) in the range",
        f"- every visit of the game with a game version {min_version} or later",
        f"- personal data: {personal}",
        "",
        "Pseudonymisation",
        "- game_id and class_id replaced by HMAC-SHA256 codes computed with a secret key",
        "  (G_ and 10 characters for a game, C_ and 6 for a class), the same from one dataset to the next;",
        "  the key is never sent with the data",
        "- class_id empty for a game outside any class; the rank of a game in its class is never exported",
        "- the code is never changed: a game identifier that a student pasted in the editor stays in the code",
        "- every other column as recorded (dates to the millisecond)",
        "",
        f"Order of the rows: {ORDER_TEXT} (the actions of each game in the order of the student)",
        "Documentation of the traces: https://py-rates.fr/docs/traces/V6/en/ (French: https://py-rates.fr/docs/traces/V6/fr/)",
        "",
        "Result",
        *("- " + line for line in report.lines()),
        "",
    ]
    report_path = out_path.with_name(out_path.stem + ".report.txt")
    report_path.write_text("\n".join(lines), encoding="utf-8")
    return report_path


def run_share(
    traces_dir: Path,
    start: datetime,
    end: datetime,
    key: bytes,
    out_path: Path,
    min_version: str = DEFAULT_MIN_VERSION,
    names: frozenset[str] | None = None,
    exceptions: frozenset[str] = frozenset(),
    names_source: str = "",
) -> ShareReport:
    """Write the dataset of the range [start, end) (UTC) and return its report.

    With names (first names, see personal.py), the games whose code holds personal data
    are left out, and the findings are written next to the dataset, for review
    (`<dataset>.personal_data.csv`: for the owner of the data only, never to be shared).
    """
    if len(key) < MIN_KEY_LENGTH:
        raise SystemExit(f"The pseudonymisation key must have at least {MIN_KEY_LENGTH} characters.")
    minimum = parse_version(min_version)
    files = _exported_files(traces_dir, start, end)
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")
    # A view cannot take parameters: literals, quoted (the traces are read again by each query,
    # not loaded in memory)
    file_list = ", ".join("'" + str(p).replace("'", "''") + "'" for p in files)
    con.execute(
        f"CREATE TEMP VIEW t AS SELECT *, lower(game_id) AS g "
        f"FROM read_parquet([{file_list}], union_by_name = true) "
        f"WHERE server_date >= TIMESTAMPTZ '{start:%Y-%m-%d %H:%M:%S.%f}+00' "
        f"AND server_date < TIMESTAMPTZ '{end:%Y-%m-%d %H:%M:%S.%f}+00'"
    )
    columns = [row[0] for row in con.execute("DESCRIBE t").fetchall()]
    has_class = "class_id" in columns
    if not has_class:
        log.warning("The exported files have no class_id column (view of an older version): no class in the dataset.")

    con.execute(
        f"""
        CREATE TEMP TABLE games AS
        WITH first_level AS (
            SELECT g, action_name AS a, level_position AS p, game_time AS gt, progression AS pr
            FROM t
            WHERE session_id = 1 AND object_name = 'LEVEL'
              AND action_name IN ('STARTED', 'RESUMED', 'RESTARTED')
            QUALIFY row_number() OVER (PARTITION BY g ORDER BY date, id) = 1
        ),
        first_visit AS (
            SELECT DISTINCT g FROM t
            WHERE session_id = 1 AND object_name = 'SESSION' AND action_name = 'STARTED'
        ),
        visits AS (SELECT DISTINCT g, session_id FROM t),
        versions AS (
            SELECT g, session_id,
                   max(list_transform(
                       string_split(regexp_extract(json_extract_string(context, '$.version'),
                                                   '^v(\\d+\\.\\d+\\.\\d+)', 1), '.'),
                       lambda x: TRY_CAST(x AS INTEGER))) AS version
            FROM t
            WHERE object_name = 'SESSION' AND action_name = 'STARTED' AND session_id IS NOT NULL
            GROUP BY g, session_id
        ),
        checked AS (
            SELECT v.g,
                   coalesce(bool_or(v.session_id IS NULL OR w.version IS NULL
                                    OR list_count(w.version) <> 3), true) AS unknown_version,
                   bool_or(w.version < [{minimum[0]}, {minimum[1]}, {minimum[2]}]) AS old_version
            FROM visits v LEFT JOIN versions w USING (g, session_id)
            GROUP BY v.g
        )
        SELECT c.g,
               coalesce(fv.g IS NOT NULL AND fl.p = 1
                        AND (fl.a = 'STARTED'
                             OR (fl.a = 'RESUMED' AND coalesce(fl.gt, 0) = 0 AND coalesce(fl.pr, 0) = 0)),
                        false) AS new_game,
               c.unknown_version, coalesce(c.old_version, false) AS old_version
        FROM checked c
        LEFT JOIN first_visit fv USING (g)
        LEFT JOIN first_level fl USING (g)
        """
    )
    report = ShareReport()
    (report.games_in_range, report.games_started_before, report.games_old_version,
     report.games_without_version, report.games_kept) = con.execute(
        """
        SELECT count(*),
               count(*) FILTER (WHERE NOT new_game),
               count(*) FILTER (WHERE new_game AND old_version AND NOT unknown_version),
               count(*) FILTER (WHERE new_game AND unknown_version),
               count(*) FILTER (WHERE new_game AND NOT unknown_version AND NOT old_version)
        FROM games
        """
    ).fetchall()[0]
    con.execute("CREATE TEMP TABLE kept AS SELECT g FROM games WHERE new_game AND NOT unknown_version AND NOT old_version")
    findings_path = out_path.with_name(out_path.stem + ".personal_data.csv")
    findings_path.unlink(missing_ok=True)
    if names is not None:
        report.games_personal_data = _exclude_personal_data(
            con, key, names, exceptions, findings_path, columns
        )
        report.games_kept -= report.games_personal_data

    # Codes computed in Python (no HMAC in DuckDB), for the kept games and their classes only
    game_ids = [row[0] for row in con.execute("SELECT g FROM kept").fetchall()]
    con.register("game_codes", pa.table({
        "g": pa.array(game_ids, pa.string()),
        "game_code": pa.array(_codes(key, "game", game_ids), pa.string()),
    }))
    class_select = "NULL::VARCHAR AS class_id"
    if has_class:
        class_ids = [row[0] for row in con.execute(
            "SELECT DISTINCT class_id FROM t JOIN kept USING (g) WHERE class_id IS NOT NULL").fetchall()]
        con.register("class_codes", pa.table({
            "class_id": pa.array(class_ids, pa.int64()),
            "class_code": pa.array(_codes(key, "class", class_ids), pa.string()),
        }))
        report.classes_kept = len(class_ids)
        report.class_games_kept = con.execute(
            "SELECT count(DISTINCT g) FROM t JOIN kept USING (g) WHERE class_id IS NOT NULL").fetchall()[0][0]
        class_select = "cc.class_code AS class_id"

    out_columns = []
    for name in columns:
        if name == "g":
            continue
        if name == "game_id":
            out_columns.append("gc.game_code AS game_id")
        elif name == "class_id":
            out_columns.append(class_select)
        else:
            out_columns.append(f't."{name}"')
    if not has_class:
        position = out_columns.index("gc.game_code AS game_id") + 1
        out_columns.insert(position, class_select)
    query = (
        f"SELECT {', '.join(out_columns)} FROM t "
        "JOIN game_codes gc USING (g) "
        + ("LEFT JOIN class_codes cc ON t.class_id = cc.class_id " if has_class else "")
        + f"ORDER BY gc.game_code, t.session_id, {SESSION_START_FIRST}, t.date, t.id"
    )
    metadata = {
        "profile": V6.name,
        "dataset": "research team (pseudonymised)",
        "range_start": start.isoformat(),
        "range_end": end.isoformat(),
        "date_column": V6.date_column,
        "min_version": min_version,
        "filters": "games whose first visit starts in the range; all visits at or after min_version",
        "pseudonymised": "game_id, class_id (HMAC-SHA256, secret key)",
        "personal_data": "games with personal data in the code left out" if names is not None else "not searched",
        "order": ORDER_TEXT,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(out_path.name + ".tmp")
    try:
        # Streamed in batches, memory use stays flat (to_arrow_reader from DuckDB 2.0)
        relation = con.sql(query)
        reader = (relation.to_arrow_reader(100_000) if hasattr(relation, "to_arrow_reader")
                  else con.execute(query).fetch_record_batch(100_000))
        schema = reader.schema.with_metadata(metadata)
        with pq.ParquetWriter(tmp_path, schema, compression=COMPRESSION) as writer:
            for batch in reader:
                writer.write_batch(batch.replace_schema_metadata(metadata))
                report.traces_kept += batch.num_rows
        os.replace(tmp_path, out_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    finally:
        con.close()
    for line in report.lines():
        log.info("%s", line)
    log.info("Dataset %s (%.1f MB)", out_path, out_path.stat().st_size / 1e6)
    report_path = write_report(out_path, report, start, end, min_version, names is not None, names_source)
    log.info("Report %s", report_path)
    return report
