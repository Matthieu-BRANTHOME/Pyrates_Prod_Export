"""Tests of the export logic against a fake database connection."""

import re
from argparse import Namespace
from datetime import datetime, timedelta

import pyarrow.parquet as pq
import pymysql
import pytest
from pymysql.constants import FIELD_TYPE

from pyrates_export.analysis import level_event_combinations
from pyrates_export.bounds import ids_for_moments
from pyrates_export.config import parse_when
from pyrates_export.export import (
    Segment,
    export_segment,
    merge_segments,
    period_segments,
    run_export,
    segment_path,
)
from pyrates_export.profiles import V4_5, V4_5_LAST_ID, V6

V4_5_COLUMNS = (
    "id", "date", "game_id", "level_id", "level_position", "game_time", "progression",
    "action_name", "object_name", "duration", "code", "value", "reason_name", "error_message",
)
V6_COLUMNS = (
    "id", "date", "server_date", "game_id", "session_id", "level_id", "level_position",
    "game_time", "progression", "action_name", "object_name", "duration", "code", "value",
    "reason_name", "error_message", "x_pos", "y_pos", "flipped", "owned_key",
    "level_config", "context",
)
TYPES = {
    "id": FIELD_TYPE.LONGLONG,
    "date": FIELD_TYPE.DATETIME,
    "server_date": FIELD_TYPE.DATETIME,
    "session_id": FIELD_TYPE.LONG,
    "level_id": FIELD_TYPE.LONG,
    "level_position": FIELD_TYPE.LONG,
    "game_time": FIELD_TYPE.LONG,
    "progression": FIELD_TYPE.TINY,
    "duration": FIELD_TYPE.LONG,
    "value": FIELD_TYPE.LONG,
    "x_pos": FIELD_TYPE.TINY,
    "y_pos": FIELD_TYPE.TINY,
    "flipped": FIELD_TYPE.TINY,
    "owned_key": FIELD_TYPE.TINY,
    "code": FIELD_TYPE.BLOB,
    "level_config": FIELD_TYPE.BLOB,
    "context": FIELD_TYPE.BLOB,
}

CODE = 'for i in range(3):\n\twalk()\r\n    # trailing spaces  \nsay("\\u{1F600}")\n\n'
CONFIG_JSON = '{"width": 17, "chest": [16, 5]}'


def v4_row(i, when, **overrides):
    row = dict(
        id=i, date=when, game_id=f"gam{i % 3}abc", level_id=1 + i % 2, level_position=1 + i % 2,
        game_time=90, progression=50, action_name="LAUNCHED", object_name="FULLY_EXECUTED_PROGRAM",
        duration=None, code=CODE, value=None, reason_name=None, error_message=None,
    )
    row.update(overrides)
    return row


def v6_row(i, server_when, **overrides):
    row = dict(
        id=i, date=server_when and server_when + timedelta(hours=1), server_date=server_when,
        game_id=f"gam{i % 3}abc", session_id=1, level_id=11, level_position=1, game_time=30,
        progression=0, action_name="LAUNCHED", object_name="FULLY_EXECUTED_PROGRAM",
        duration=2, code=CODE, value=None, reason_name=None, error_message=None,
        x_pos=3, y_pos=5, flipped=0, owned_key=None, level_config=CONFIG_JSON, context=None,
    )
    row.update(overrides)
    return row


class FakeCursor:
    """Understands the few queries the export sends, on rows held in memory."""

    def __init__(self, db, fail_after=None):
        self.db, self.fail_after = db, fail_after
        self.description, self.result, self.pos = None, [], 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def _describe(self, names):
        self.description = tuple(
            (name, TYPES.get(name, FIELD_TYPE.VAR_STRING), None, None, None, 0, True)
            for name in names
        )

    def execute(self, query, params=()):
        rows = sorted(self.db.rows, key=lambda r: r["id"])
        self.pos = 0
        if query.startswith("SELECT * FROM"):
            first, end = params
            self.db.slice_queries.append((first, end))
            assert "ORDER BY `id`" in query
            self._describe(self.db.columns)
            self.result = [
                tuple(r[name] for name in self.db.columns)
                for r in rows
                if first <= r["id"] < end and self.db.fixed(r) and r["game_id"]
            ]
        elif re.fullmatch(r"SELECT `id` FROM \S+ ORDER BY `id` LIMIT 1", query):
            self._describe(["id"])
            self.result = [(r["id"],) for r in rows[:1]]
        elif re.fullmatch(r"SELECT `id` FROM \S+ WHERE `id` <= %s ORDER BY `id` DESC LIMIT 1", query):
            self._describe(["id"])
            self.result = [(r["id"],) for r in rows if r["id"] <= params[0]][-1:]
        elif m := re.fullmatch(r"SELECT `id`, `(\w+)` FROM \S+ WHERE `id` >= %s ORDER BY `id` LIMIT %s", query):
            self.db.probes += 1
            self._describe(["id", m.group(1)])
            self.result = [(r["id"], r[m.group(1)]) for r in rows if r["id"] >= params[0]][: params[1]]
        else:
            raise AssertionError(f"unexpected query: {query}")

    def fetchall(self):
        result, self.result = self.result[self.pos:], []
        return result

    def fetchmany(self, size):
        if self.fail_after is not None and self.db.fetched >= self.fail_after:
            raise pymysql.err.OperationalError(2013, "Lost connection")
        chunk = self.result[self.pos : self.pos + size]
        self.pos += len(chunk)
        self.db.fetched += len(chunk)
        return chunk

    def close(self):
        pass


class FakeDb:
    def __init__(self, rows, columns, fixed, failures=0):
        self.rows, self.columns, self.fixed, self.failures = rows, columns, fixed, failures
        self.connections = self.probes = self.fetched = 0
        self.slice_queries = []

    def __call__(self):
        self.connections += 1
        self.fetched = 0
        fail_after = 2 if self.connections <= self.failures else None
        db = self

        class Conn:
            def cursor(self):
                return FakeCursor(db, fail_after)

            def close(self):
                pass

        return Conn()


def v4_db(rows, **kwargs):
    return FakeDb(rows, V4_5_COLUMNS, lambda r: r["id"] <= V4_5_LAST_ID, **kwargs)


def v6_db(rows, **kwargs):
    return FakeDb(rows, V6_COLUMNS, lambda r: r["server_date"] is not None, **kwargs)


def export(db, profile, start, end, out_dir, period, slice_size=1000, force=False):
    return run_export(
        db, profile, "`view`", start, end, out_dir, period,
        slice_size=slice_size, chunk_size=2, force=force, probe_window=1,
    )


# ---------------------------------------------------------------- dates


def test_parse_when_start_and_inclusive_end():
    assert parse_when("2026-11-26 23:00:00") == datetime(2026, 11, 26, 23)
    assert parse_when("2024-11-18") == datetime(2024, 11, 18)
    assert parse_when("2024-11-18", end=True) == datetime(2024, 11, 19)
    assert parse_when("2026-11-18 23:59:59", end=True) == datetime(2026, 11, 19)
    assert parse_when("2026-11-18T10:00:00.250", end=True) == datetime(2026, 11, 18, 10, 0, 0, 250000)
    with pytest.raises(SystemExit):
        parse_when("18/11/2026")


def test_v4_5_month_segments_handle_partial_months_and_year_end():
    segments = period_segments(V4_5, datetime(2024, 11, 18), datetime(2025, 1, 6), "month")
    assert segments == [
        Segment("2024-11", datetime(2024, 11, 18), datetime(2024, 12, 1)),
        Segment("2024-12", datetime(2024, 12, 1), datetime(2025, 1, 1)),
        Segment("2025-01", datetime(2025, 1, 1), datetime(2025, 1, 6)),
    ]


def test_v6_days_follow_paris_calendar_across_daylight_saving_change():
    # server_date is UTC; a V6 day file holds one day in Paris.
    segments = period_segments(V6, datetime(2027, 3, 26, 23), datetime(2027, 3, 29, 22), "day")
    assert segments == [
        Segment("2027-03-27", datetime(2027, 3, 26, 23), datetime(2027, 3, 27, 23)),
        # Clocks go forward on 28 March: midnight in Paris is 22:00 UTC from then on.
        Segment("2027-03-28", datetime(2027, 3, 27, 23), datetime(2027, 3, 28, 22)),
        Segment("2027-03-29", datetime(2027, 3, 28, 22), datetime(2027, 3, 29, 22)),
    ]


def test_v6_week_segments_start_on_monday_in_paris():
    segments = period_segments(V6, datetime(2026, 11, 26, 23), datetime(2026, 12, 6, 23), "week")
    assert [s.label for s in segments] == ["2026-W48", "2026-W49"]
    assert segments[0].end == datetime(2026, 11, 29, 23)  # Monday 30 Nov, 00:00 in Paris


# ---------------------------------------------------------------- id bounds


def test_id_bounds_are_found_by_binary_search_despite_noisy_dates():
    base = datetime(2025, 1, 1)
    rows = []
    for k in range(3000):
        noise = timedelta(hours=5) if k % 97 == 0 else timedelta(0)  # a few wrong clocks
        rows.append(v4_row(10 + 3 * k, base + timedelta(minutes=k) - noise))  # ids with gaps
    db = v4_db(rows)
    moment = base + timedelta(minutes=1500)
    ids = ids_for_moments(
        db(), "`view`", V4_5, [base - timedelta(days=1), moment, base + timedelta(days=9)], window=11
    )
    assert ids[base - timedelta(days=1)] == 10  # before all data: first id
    assert ids[base + timedelta(days=9)] == 10 + 3 * 2999 + 1  # after all data: last id + 1
    # Exact to half a window, whatever the wrong clocks.
    assert abs(ids[moment] - (10 + 3 * 1500)) <= 3 * 5
    assert db.probes < 40


def test_v6_bounds_skip_rows_without_server_date():
    rows = [v6_row(i, None) for i in range(1, 500)]
    rows += [v6_row(i, datetime(2026, 11, 26, 20) + timedelta(minutes=i - 500)) for i in range(500, 900)]
    ids = ids_for_moments(v6_db(rows)(), "`view`", V6, [datetime(2026, 11, 26, 20)], window=11)
    assert ids[datetime(2026, 11, 26, 20)] == 500


# ---------------------------------------------------------------- export


def test_v6_export_writes_one_file_per_paris_day_and_keeps_every_column(tmp_path):
    start = datetime(2026, 11, 26, 23)  # 27 Nov, 00:00 in Paris
    rows = [v6_row(i, None) for i in range(1, 50)]  # V4.5-era rows: excluded
    rows += [v6_row(i, start + timedelta(hours=i - 100)) for i in range(100, 172)]
    rows.append(v6_row(200, start + timedelta(hours=10), game_id=""))  # no game: excluded
    db = v6_db(rows)
    result = export(db, V6, start, start + timedelta(days=2), tmp_path, "day", slice_size=10)

    assert result == {"2026-11-27": 24, "2026-11-28": 24}
    assert len(db.slice_queries) > 4  # read by id slices
    table = pq.read_table(tmp_path / "traces_2026-11-27.parquet")
    assert table.column_names == list(V6_COLUMNS)
    assert table["id"].to_pylist() == list(range(100, 124))
    assert table["code"].to_pylist() == [CODE] * 24  # newlines and \u{...} kept as-is
    assert table["level_config"].to_pylist()[0] == CONFIG_JSON
    assert str(table.schema.field("server_date").type) == "timestamp[us, tz=UTC]"
    assert str(table.schema.field("date").type) == "timestamp[us]"
    assert table["server_date"].to_pylist()[0].replace(tzinfo=None) == start
    assert str(table.schema.field("flipped").type) == "int64"
    metadata = table.schema.metadata
    assert metadata[b"profile"] == b"v6"
    assert 50 <= int(metadata[b"id_start"]) <= 100  # first id after the rows without server_date
    assert not list(tmp_path.glob("*.tmp"))


def test_v4_5_export_stops_at_the_last_v4_5_id(tmp_path):
    rows = [v4_row(V4_5_LAST_ID - 2 + k, datetime(2026, 11, 18, 10, k)) for k in range(5)]
    result = export(v4_db(rows), V4_5, datetime(2026, 11, 1), datetime(2026, 11, 19), tmp_path, "month")
    assert result == {"2026-11": 3}
    table = pq.read_table(tmp_path / "traces_2026-11.parquet")
    assert table["id"].to_pylist()[-1] == V4_5_LAST_ID
    assert table.column_names == list(V4_5_COLUMNS)


def test_run_export_skips_done_files_and_redoes_extended_ones(tmp_path):
    rows = [v4_row(1, datetime(2025, 1, 10)), v4_row(2, datetime(2025, 2, 10)), v4_row(3, datetime(2025, 2, 20))]
    db = v4_db(rows)
    first = export(db, V4_5, datetime(2025, 1, 1), datetime(2025, 2, 16), tmp_path, "month")
    assert first == {"2025-01": 1, "2025-02": 1}
    # Same range again: nothing to do, not even an id lookup.
    probes = db.probes
    assert export(db, V4_5, datetime(2025, 1, 1), datetime(2025, 2, 16), tmp_path, "month") == {}
    assert db.probes == probes
    # Longer range: January is kept, the partial February file is rewritten.
    assert export(db, V4_5, datetime(2025, 1, 1), datetime(2025, 3, 1), tmp_path, "month") == {"2025-02": 2}


def test_empty_period_is_written_and_marked_done(tmp_path):
    db = v4_db([])
    assert export(db, V4_5, datetime(2025, 1, 1), datetime(2025, 2, 1), tmp_path, "month") == {"2025-01": 0}
    assert pq.read_table(tmp_path / "traces_2025-01.parquet").column_names == list(V4_5_COLUMNS)
    assert export(db, V4_5, datetime(2025, 1, 1), datetime(2025, 2, 1), tmp_path, "month") == {}


def test_pause_is_made_between_slices_only(tmp_path, monkeypatch):
    import pyrates_export.export as export_module

    sleeps = []
    monkeypatch.setattr(export_module.time, "sleep", sleeps.append)
    rows = [v4_row(i, datetime(2025, 3, 1, 0, i)) for i in range(1, 26)]
    segment = Segment("2025-03", datetime(2025, 3, 1), datetime(2025, 4, 1))
    count = export_segment(v4_db(rows), V4_5, "`view`", "month", segment, 1, 26, tmp_path, 10, 4, pause=1.5)
    assert count == 25
    assert sleeps == [1.5, 1.5]  # three slices: two pauses, none before the first


def test_lost_connection_is_retried_without_partial_file(tmp_path):
    rows = [v4_row(i, datetime(2025, 3, 1, 0, i)) for i in range(1, 7)]
    segment = Segment("2025-03", datetime(2025, 3, 1), datetime(2025, 4, 1))
    db = v4_db(rows, failures=1)
    count = export_segment(db, V4_5, "`view`", "month", segment, 1, 7, tmp_path, 4, 2, retry_delay=0)
    assert count == 6 and db.connections == 2
    assert pq.read_metadata(segment_path(tmp_path, segment)).num_rows == 6


def test_persistent_failure_leaves_no_file(tmp_path):
    rows = [v4_row(i, datetime(2025, 3, 1, 0, i)) for i in range(1, 7)]
    segment = Segment("2025-03", datetime(2025, 3, 1), datetime(2025, 4, 1))
    with pytest.raises(pymysql.err.OperationalError):
        export_segment(v4_db(rows, failures=99), V4_5, "`view`", "month", segment, 1, 7, tmp_path, 4, 2, retry_delay=0)
    assert not list(tmp_path.iterdir())


def test_missing_required_column_is_refused(tmp_path):
    db = v6_db([v6_row(1, datetime(2026, 11, 27, 8))])
    db.columns = tuple(name for name in V6_COLUMNS if name != "session_id")
    segment = Segment("2026-11-27", datetime(2026, 11, 26, 23), datetime(2026, 11, 27, 23))
    with pytest.raises(SystemExit, match="session_id"):
        export_segment(db, V6, "`view`", "day", segment, 1, 2, tmp_path, 10, 2, retry_delay=0)
    assert not list(tmp_path.iterdir())


# ---------------------------------------------------------------- merge and analysis


def test_merge_produces_one_file_in_chronological_order(tmp_path):
    start = datetime(2026, 11, 26, 23)
    rows = [v6_row(i, start + timedelta(hours=10 * i)) for i in range(1, 8)]
    traces = tmp_path / "traces_v6"
    export(v6_db(rows), V6, start, start + timedelta(days=3), traces, "day")

    out_path, count = merge_segments(traces)
    assert out_path == tmp_path / "traces_v6_2026-11-27_2026-11-29.parquet"
    table = pq.read_table(out_path)
    assert count == table.num_rows == 7
    assert table["id"].to_pylist() == list(range(1, 8))
    assert table.schema.metadata[b"range_end"] == b"2026-11-29T23:00:00"


def test_merge_refuses_to_mix_v4_5_and_v6(tmp_path):
    export(v4_db([v4_row(1, datetime(2025, 1, 2))]), V4_5, datetime(2025, 1, 1), datetime(2025, 2, 1), tmp_path, "month")
    start = datetime(2026, 11, 26, 23)
    export(v6_db([v6_row(1, start)]), V6, start, start + timedelta(days=1), tmp_path, "day")
    with pytest.raises(SystemExit, match="mixes"):
        merge_segments(tmp_path)


def test_level_event_combinations(tmp_path):
    rows = [v4_row(i, datetime(2025, 1, 1 + i)) for i in range(1, 5)]
    rows.append(v4_row(9, datetime(2025, 2, 1), action_name="ENDED", object_name="LEVEL"))
    export(v4_db(rows), V4_5, datetime(2025, 1, 1), datetime(2025, 3, 1), tmp_path / "traces", "month")

    out_csv = tmp_path / "out" / "combos.csv"
    headers, result = level_event_combinations(tmp_path / "traces", out_csv)
    by_key = {row[:3]: row[3:5] for row in result}
    assert headers[:5] == ["level_id", "action_name", "object_name", "n_rows", "n_games"]
    assert by_key[(1, "LAUNCHED", "FULLY_EXECUTED_PROGRAM")] == (2, 2)
    assert by_key[(2, "ENDED", "LEVEL")] == (1, 1)
    assert out_csv.exists()


# ---------------------------------------------------------------- command line


def test_v6_without_end_stops_at_start_of_today_and_future_end_is_refused(monkeypatch):
    from pyrates_export.cli import _resolve_range
    from pyrates_export.export import start_of_today

    monkeypatch.setenv("V6_START", "2026-11-01 23:00:00")
    monkeypatch.setenv("V6_END", "")
    start, end = _resolve_range(V6, Namespace(start=None, end=None))
    assert start == datetime(2026, 11, 1, 23)
    assert end == start_of_today(V6)
    with pytest.raises(SystemExit, match="future"):
        _resolve_range(V6, Namespace(start=None, end="2099-01-01"))
