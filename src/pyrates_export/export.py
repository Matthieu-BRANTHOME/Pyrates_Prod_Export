"""Export of one profile's traces to one Parquet file per day, week or month."""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.parquet as pq
import pymysql
from pymysql.constants import FIELD_TYPE

from pyrates_export.bounds import PROBE_WINDOW, ids_for_moments
from pyrates_export.db import VALID_GAME_FILTER
from pyrates_export.profiles import Profile

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 30
COMPRESSION = "snappy"

_INT_TYPES = {
    FIELD_TYPE.TINY,
    FIELD_TYPE.SHORT,
    FIELD_TYPE.LONG,
    FIELD_TYPE.LONGLONG,
    FIELD_TYPE.INT24,
    FIELD_TYPE.YEAR,
}
_FLOAT_TYPES = {FIELD_TYPE.FLOAT, FIELD_TYPE.DOUBLE}
_DECIMAL_TYPES = {FIELD_TYPE.DECIMAL, FIELD_TYPE.NEWDECIMAL}
_DATETIME_TYPES = {FIELD_TYPE.DATETIME, FIELD_TYPE.TIMESTAMP}
_DATE_TYPES = {FIELD_TYPE.DATE, FIELD_TYPE.NEWDATE}


def slice_query(profile: Profile, view: str) -> str:
    """Query for one id slice; parameters are (first id, end id exclusive)."""
    return (
        f"SELECT * FROM {view} "
        f"WHERE `id` >= %s AND `id` < %s "
        f"AND ({profile.fixed_filter}) AND {VALID_GAME_FILTER} "
        # Primary-key order: a range read on the clustered index, and it
        # overrides the ORDER BY written in the view definition.
        f"ORDER BY `id`"
    )


# ---------------------------------------------------------------- periods


@dataclass(frozen=True)
class Segment:
    """Part of the export range that falls into one day, week or month.

    ``start`` and ``end`` are in the time of the profile's date column
    (naive datetimes; UTC for V6), ``end`` exclusive.
    """

    label: str
    start: datetime
    end: datetime


def _period_first_day(day: date, period: str) -> date:
    if period == "day":
        return day
    if period == "week":
        return day - timedelta(days=day.weekday())
    return day.replace(day=1)


def _next_period_day(first_day: date, period: str) -> date:
    if period == "day":
        return first_day + timedelta(days=1)
    if period == "week":
        return first_day + timedelta(days=7)
    return (first_day + timedelta(days=32)).replace(day=1)


def _label(first_day: date, period: str) -> str:
    if period == "day":
        return first_day.isoformat()
    if period == "week":
        year, week, _ = first_day.isocalendar()
        return f"{year}-W{week:02d}"
    return f"{first_day:%Y-%m}"


def to_period_time(moment: datetime, profile: Profile) -> datetime:
    """Column time -> time in which files are cut (aware if a zone is set)."""
    if profile.period_tz is None:
        return moment
    return moment.replace(tzinfo=ZoneInfo(profile.date_column_tz)).astimezone(
        ZoneInfo(profile.period_tz)
    )


def to_column_time(moment: datetime, profile: Profile) -> datetime:
    """Time in which files are cut -> naive column time."""
    if profile.period_tz is None:
        return moment
    return moment.astimezone(ZoneInfo(profile.date_column_tz)).replace(tzinfo=None)


def _midnight(day: date, profile: Profile) -> datetime:
    tz = ZoneInfo(profile.period_tz) if profile.period_tz else None
    return datetime.combine(day, dtime(), tzinfo=tz)


def period_segments(profile: Profile, start: datetime, end: datetime, period: str) -> list[Segment]:
    """Split [start, end) (column time) into one segment per day, week or month.

    Periods follow the calendar of ``profile.period_tz`` (Paris for V6), so a
    V6 day file holds a school day even though server_date is in UTC.
    """
    if end <= start:
        raise ValueError(f"End {end} is not after start {start}")
    segments = []
    cursor = start
    while cursor < end:
        first_day = _period_first_day(to_period_time(cursor, profile).date(), period)
        boundary = to_column_time(_midnight(_next_period_day(first_day, period), profile), profile)
        seg_end = min(boundary, end)
        segments.append(Segment(_label(first_day, period), cursor, seg_end))
        cursor = seg_end
    return segments


def start_of_today(profile: Profile) -> datetime:
    """Start of the current day, in column time, in the profile's calendar."""
    if profile.period_tz is None:
        return datetime.combine(date.today(), dtime())
    today = datetime.now(ZoneInfo(profile.period_tz)).date()
    return to_column_time(_midnight(today, profile), profile)


def now_in_column_time(profile: Profile) -> datetime:
    if profile.date_column_tz is None:
        return datetime.now()
    return datetime.now(ZoneInfo(profile.date_column_tz)).replace(tzinfo=None)


def segment_path(out_dir: Path, segment: Segment) -> Path:
    return out_dir / f"traces_{segment.label}.parquet"


# ---------------------------------------------------------------- Arrow


def arrow_schema(description, profile: Profile, metadata: dict[str, str]) -> pa.Schema:
    """Build an explicit Arrow schema from the MySQL cursor description.

    An explicit schema keeps every chunk and every file consistent, even when
    a chunk contains only NULLs for a column.
    """
    fields = []
    for column in description:
        name, type_code, scale = column[0], column[1], column[5]
        if type_code in _INT_TYPES:
            arrow_type = pa.int64()
        elif type_code in _FLOAT_TYPES:
            arrow_type = pa.float64()
        elif type_code in _DECIMAL_TYPES:
            arrow_type = pa.decimal128(38, scale or 0)
        elif type_code in _DATETIME_TYPES:
            tz = profile.date_column_tz if name == profile.date_column else None
            arrow_type = pa.timestamp("us", tz=tz)
        elif type_code in _DATE_TYPES:
            arrow_type = pa.date32()
        elif type_code == FIELD_TYPE.TIME:
            # Parquet has no duration type: TIME values are stored as seconds.
            arrow_type = pa.float64()
        elif type_code == FIELD_TYPE.BIT:
            arrow_type = pa.binary()
        else:
            arrow_type = pa.string()
        fields.append(pa.field(name, arrow_type))
    return pa.schema(fields, metadata=metadata)


def _coerce(value, arrow_type: pa.DataType):
    """Convert the few values the driver returns in a non-Arrow-friendly form."""
    if value is None:
        return None
    if pa.types.is_floating(arrow_type) and isinstance(value, timedelta):
        return value.total_seconds()
    if pa.types.is_string(arrow_type):
        return value.decode("utf-8") if isinstance(value, bytes) else str(value)
    if pa.types.is_timestamp(arrow_type) and not isinstance(value, datetime):
        return None  # invalid "zero" dates such as 0000-00-00 00:00:00
    return value


def rows_to_table(rows, schema: pa.Schema) -> pa.Table:
    arrays = []
    for field, values in zip(schema, zip(*rows)):
        try:
            array = pa.array(values, type=field.type)
        except (pa.ArrowException, TypeError, ValueError):
            array = pa.array([_coerce(v, field.type) for v in values], type=field.type)
        arrays.append(array)
    return pa.Table.from_arrays(arrays, schema=schema)


# ---------------------------------------------------------------- files


def _metadata(profile: Profile, period: str, segment: Segment, id_start: int, id_end: int) -> dict:
    return {
        "profile": profile.name,
        "period": period,
        "label": segment.label,
        "date_column": profile.date_column,
        "range_start": segment.start.isoformat(),
        "range_end": segment.end.isoformat(),
        "id_start": str(id_start),
        "id_end": str(id_end),
    }


def read_metadata(path: Path) -> dict[str, str]:
    raw = pq.read_schema(path).metadata or {}
    return {key.decode(): value.decode() for key, value in raw.items()}


def is_done(path: Path, profile: Profile, segment: Segment) -> bool:
    """True if a complete file of this profile already covers the segment."""
    if not path.exists():
        return False
    try:
        metadata = read_metadata(path)
        if metadata["profile"] != profile.name:
            raise ValueError(f"file of export {metadata['profile']}")
        covered_start = datetime.fromisoformat(metadata["range_start"])
        covered_end = datetime.fromisoformat(metadata["range_end"])
    except Exception as exc:  # unreadable or foreign file: export it again
        log.warning("%s is not a valid %s export (%s); it will be rewritten", path, profile.name, exc)
        return False
    return covered_start <= segment.start and covered_end >= segment.end


def _write_segment(
    conn, profile: Profile, view: str, metadata: dict, id_start: int, id_end: int,
    tmp_path: Path, slice_size: int, chunk_size: int, pause: float,
) -> int:
    query = slice_query(profile, view)
    row_count = 0
    writer = None
    schema = None
    cursor = conn.cursor()
    try:
        # At least one query, even for an empty range, to get the columns.
        for first in range(id_start, max(id_end, id_start + 1), slice_size):
            last = min(first + slice_size, id_end) if id_end > id_start else id_start
            if first > id_start and pause > 0:
                # Leave the shared server idle between two slices.
                time.sleep(pause)
            cursor.execute(query, (first, last))
            if schema is None:
                columns = {column[0] for column in cursor.description}
                missing = [name for name in profile.required_columns if name not in columns]
                if missing:
                    raise SystemExit(f"The {profile.name} view lacks required column(s): {missing}")
                schema = arrow_schema(cursor.description, profile, metadata)
                writer = pq.ParquetWriter(tmp_path, schema, compression=COMPRESSION)
            while True:
                rows = cursor.fetchmany(chunk_size)
                if not rows:
                    break
                writer.write_table(rows_to_table(rows, schema))
                row_count += len(rows)
            log.debug("%s: ids up to %s, %d rows so far", metadata["label"], f"{last:,}", row_count)
    finally:
        if writer is not None:
            writer.close()
    cursor.close()
    return row_count


def export_segment(
    connect_fn: Callable[[], object],
    profile: Profile,
    view: str,
    period: str,
    segment: Segment,
    id_start: int,
    id_end: int,
    out_dir: Path,
    slice_size: int,
    chunk_size: int,
    pause: float = 0.0,
    retry_delay: float = RETRY_DELAY_SECONDS,
) -> int:
    """Export the ids [id_start, id_end) of one segment and return the row count.

    Data is written to a temporary file that is renamed only once the whole
    segment has been read, so an interrupted run never leaves a partial file
    that could be mistaken for a finished one.
    """
    path = segment_path(out_dir, segment)
    tmp_path = path.with_name(path.name + ".tmp")
    metadata = _metadata(profile, period, segment, id_start, id_end)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        conn = connect_fn()
        try:
            row_count = _write_segment(
                conn, profile, view, metadata, id_start, id_end, tmp_path,
                slice_size, chunk_size, pause,
            )
            os.replace(tmp_path, path)
            return row_count
        except (pymysql.err.OperationalError, pymysql.err.InterfaceError) as exc:
            tmp_path.unlink(missing_ok=True)
            if attempt == MAX_ATTEMPTS:
                raise
            log.warning(
                "%s: attempt %d/%d failed (%s); retrying in %.0f s",
                segment.label, attempt, MAX_ATTEMPTS, exc, retry_delay * attempt,
            )
            time.sleep(retry_delay * attempt)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        finally:
            try:
                conn.close()
            except Exception:
                pass
    raise AssertionError("unreachable")


def _segment_ids(
    connect_fn, profile: Profile, view: str, segments: list[Segment], probe_window: int
) -> dict[datetime, int]:
    moments = [moment for segment in segments for moment in (segment.start, segment.end)]
    for attempt in range(1, MAX_ATTEMPTS + 1):
        conn = connect_fn()
        try:
            return ids_for_moments(conn, view, profile, moments, probe_window)
        except (pymysql.err.OperationalError, pymysql.err.InterfaceError) as exc:
            if attempt == MAX_ATTEMPTS:
                raise
            log.warning("Id bounds: attempt %d failed (%s); retrying", attempt, exc)
            time.sleep(RETRY_DELAY_SECONDS)
        finally:
            try:
                conn.close()
            except Exception:
                pass
    raise AssertionError("unreachable")


def run_export(
    connect_fn: Callable[[], object],
    profile: Profile,
    view: str,
    start: datetime,
    end: datetime,
    out_dir: Path,
    period: str,
    slice_size: int,
    chunk_size: int,
    pause: float = 0.0,
    force: bool = False,
    probe_window: int = PROBE_WINDOW,
) -> dict[str, int]:
    """Export every period of [start, end), skipping the ones already done.

    Returns the row count of each segment exported during this run.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    segments = period_segments(profile, start, end, period)
    log.info(
        "Export %s, %s from %s to %s (end excluded): %d %s file(s) into %s",
        profile.name, profile.date_column, start, end, len(segments), period, out_dir,
    )
    log.info("Slices of %s ids, %.1f s pause between slices", f"{slice_size:,}", pause)
    pending = []
    for segment in segments:
        path = segment_path(out_dir, segment)
        if not force and is_done(path, profile, segment):
            rows = pq.read_metadata(path).num_rows
            log.info("%s: already exported (%s rows), skipped", segment.label, f"{rows:,}")
        else:
            pending.append(segment)
    exported: dict[str, int] = {}
    if pending:
        ids = _segment_ids(connect_fn, profile, view, pending, probe_window)
        for segment in pending:
            id_start, id_end = ids[segment.start], ids[segment.end]
            log.info(
                "%s: exporting ids %s to %s (%s <= %s < %s)",
                segment.label, f"{id_start:,}", f"{id_end - 1:,}",
                segment.start, profile.date_column, segment.end,
            )
            started = time.monotonic()
            rows = export_segment(
                connect_fn, profile, view, period, segment, id_start, id_end,
                out_dir, slice_size, chunk_size, pause,
            )
            size_mb = segment_path(out_dir, segment).stat().st_size / 1e6
            log.info(
                "%s: %s rows in %.0f s (%.1f MB)",
                segment.label, f"{rows:,}", time.monotonic() - started, size_mb,
            )
            exported[segment.label] = rows
    log.info(
        "Done: %s rows exported in this run across %d file(s)",
        f"{sum(exported.values()):,}", len(exported),
    )
    return exported


def merge_segments(traces_dir: Path, out_path: Path | None = None) -> tuple[Path, int]:
    """Concatenate the files of one export directory into a single Parquet file.

    Files are copied batch by batch in chronological order, so memory use
    stays flat. Returns the output path and its row count. By default the
    file is written next to ``traces_dir`` and named after the covered range.
    """
    files = list(traces_dir.glob("traces_*.parquet"))
    if not files:
        raise SystemExit(f"No exported files found in {traces_dir}. Run the export first.")
    try:
        infos = sorted(
            ((read_metadata(path), path) for path in files),
            key=lambda item: item[0]["range_start"],
        )
        profiles = {info["profile"] for info, _ in infos}
    except KeyError:
        raise SystemExit(f"{traces_dir} holds files from an older version of this tool.") from None
    if len(profiles) > 1:
        raise SystemExit(f"{traces_dir} mixes exports {sorted(profiles)}; they must stay apart.")
    for (previous, _), (current, path) in zip(infos, infos[1:]):
        if current["range_start"] != previous["range_end"]:
            log.warning(
                "Gap before %s: previous file ends at %s, this one starts at %s",
                path.name, previous["range_end"], current["range_start"],
            )
    first, last = infos[0][0], infos[-1][0]
    if out_path is None:
        out_path = traces_dir.parent / (
            f"traces_{first['profile']}_{first['label']}_{last['label']}.parquet"
        )
    metadata = dict(first)
    metadata.update(
        label=f"{first['label']}_{last['label']}",
        range_end=last["range_end"],
        id_end=last["id_end"],
    )
    schema = pq.read_schema(infos[0][1]).with_metadata(metadata)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(out_path.name + ".tmp")
    row_count = 0
    try:
        with pq.ParquetWriter(tmp_path, schema, compression=COMPRESSION) as writer:
            for _, path in infos:
                for batch in pq.ParquetFile(path).iter_batches():
                    table = pa.Table.from_batches([batch]).cast(schema)
                    writer.write_table(table)
                    row_count += table.num_rows
                log.info("Merged %s", path.name)
        os.replace(tmp_path, out_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    log.info(
        "Single file %s: %s rows (%.1f MB)",
        out_path, f"{row_count:,}", out_path.stat().st_size / 1e6,
    )
    return out_path, row_count
