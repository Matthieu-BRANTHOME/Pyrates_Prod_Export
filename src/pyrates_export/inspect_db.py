"""Read-only checks of one export's view: access, columns, id bounds, query plan."""

from __future__ import annotations

from datetime import datetime

from pyrates_export.bounds import id_extent, ids_for_moments
from pyrates_export.export import slice_query
from pyrates_export.profiles import Profile


def _print_result(cursor, title: str) -> None:
    print(f"\n== {title} ==")
    headers = [column[0] for column in cursor.description]
    print(" | ".join(headers))
    for row in cursor.fetchall():
        print(" | ".join("" if value is None else str(value) for value in row))


def inspect(conn, profile: Profile, view: str, start: datetime, end: datetime) -> None:
    """Print server facts, the view's columns and the id bounds of [start, end).

    Every query reads a few rows by primary key; nothing is exported.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT VERSION(), CURRENT_USER()")
        _print_result(cur, "Server version and user")
        cur.execute(f"DESCRIBE {view}")
        _print_result(cur, f"Columns of the {profile.name} view")

    extent = id_extent(conn, view, profile)
    print(f"\n== Id bounds ({profile.date_column}) ==")
    if extent is None:
        print("The view is empty.")
        return
    ids = ids_for_moments(conn, view, profile, [start, end])
    first, last = ids[start], ids[end]
    print(f"View ids: {extent[0]:,} to {extent[1]:,}")
    print(f"{start} <= {profile.date_column} < {end}: ids {first:,} to {last - 1:,} ({last - first:,} ids)")

    with conn.cursor() as cur:
        cur.execute("EXPLAIN " + slice_query(profile, view), (first, min(first + 100_000, last)))
        _print_result(cur, "Query plan of one 100,000-id slice")
