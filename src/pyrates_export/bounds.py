"""Turn dates into id bounds with a few one-row lookups.

The trace table has no index on its date columns: any query on a date reads
the whole table. The primary key `id` grows with time, so the id where a
given date starts can be found by binary search, each step reading a handful
of rows by primary key.

Dates are not strictly ordered by id (client clocks, buffered sends), so
each step looks at a small window of rows and uses their median date. The
bound found is where the dates cross the requested moment; it is exact to a
few rows, and the files are then defined by id ranges, which never overlap
and leave no gap.
"""

from __future__ import annotations

import logging
from datetime import datetime

from pyrates_export.profiles import Profile

log = logging.getLogger(__name__)

PROBE_WINDOW = 101
MAX_ID = 2**63 - 1

# Results of a probe that are not a date.
_BEFORE = "before"  # rows exist but have no date in this column (e.g. pre-V6 rows)
_AFTER = "after"  # no row at or after this id


def id_extent(conn, view: str, profile: Profile) -> tuple[int, int] | None:
    """First and last id of the view (the last one capped by the profile)."""
    with conn.cursor() as cur:
        cur.execute(f"SELECT `id` FROM {view} ORDER BY `id` LIMIT 1")
        first = cur.fetchall()
        cur.execute(
            f"SELECT `id` FROM {view} WHERE `id` <= %s ORDER BY `id` DESC LIMIT 1",
            (profile.max_id if profile.max_id is not None else MAX_ID,),
        )
        last = cur.fetchall()
    if not first or not last or last[0][0] < first[0][0]:
        return None
    return first[0][0], last[0][0]


class _Prober:
    def __init__(self, conn, view: str, column: str, window: int):
        self.conn, self.view, self.column, self.window = conn, view, column, window
        self.queries = 0
        self._cache: dict[int, object] = {}

    def __call__(self, at_id: int):
        """Median date of a window of rows centred on ``at_id``.

        Rows without a date in the column (pre-V6 rows for server_date) count
        as earlier than any date.
        """
        if at_id in self._cache:
            return self._cache[at_id]
        self.queries += 1
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT `id`, `{self.column}` FROM {self.view} "
                f"WHERE `id` >= %s ORDER BY `id` LIMIT %s",
                (max(at_id - self.window // 2, 0), self.window),
            )
            rows = cur.fetchall()
        if not rows or rows[-1][0] < at_id:
            result = _AFTER
        else:
            missing = sum(1 for _, value in rows if value is None)
            values = sorted(value for _, value in rows if value is not None)
            middle = len(rows) // 2
            result = _BEFORE if middle < missing else values[middle - missing]
        self._cache[at_id] = result
        return result

    def reached(self, from_id: int, moment: datetime) -> bool:
        value = self(from_id)
        if value is _AFTER:
            return True
        if value is _BEFORE:
            return False
        return value >= moment


def first_id_at(prober: _Prober, moment: datetime, lo: int, hi: int) -> int:
    """Smallest id in [lo, hi + 1] from which the dates reach ``moment``."""
    while lo <= hi:
        mid = (lo + hi) // 2
        if prober.reached(mid, moment):
            hi = mid - 1
        else:
            lo = mid + 1
    return lo


def ids_for_moments(
    conn, view: str, profile: Profile, moments: list[datetime], window: int = PROBE_WINDOW
) -> dict[datetime, int]:
    """Map each moment to the first id at or after it (exclusive upper bound style).

    Every id is within [first id, last id + 1] of the view, so a moment before
    all data maps to the first id and a moment after all data to last id + 1.
    """
    extent = id_extent(conn, view, profile)
    if extent is None:
        return {moment: 0 for moment in moments}
    first, last = extent
    prober = _Prober(conn, view, profile.date_column, window)
    result: dict[datetime, int] = {}
    lo = first
    for moment in sorted(set(moments)):
        found = first_id_at(prober, moment, lo, last)
        result[moment] = found
        lo = found
    log.info(
        "Id bounds of %d date(s) found with %d lookup(s) (ids %s to %s in the view)",
        len(result), prober.queries, f"{first:,}", f"{last:,}",
    )
    return result
