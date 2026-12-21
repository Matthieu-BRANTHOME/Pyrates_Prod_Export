"""Command-line interface: inspect, export, merge, share, combinations."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path

from pyrates_export import config
from pyrates_export.profiles import PROFILES, Profile, get_profile


def _setup_logging(verbose: bool) -> None:
    log_dir = Path("logs")
    log_dir.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_dir / "export.log", encoding="utf-8"),
        ],
    )


def _resolve_range(profile: Profile, args) -> tuple[datetime, datetime]:
    """Start (inclusive) and end (exclusive) in the time of the profile's date column."""
    from pyrates_export.export import now_in_column_time, start_of_today

    prefix = profile.env_prefix
    start_text = args.start or config.profile_setting(profile, "START")
    if not start_text:
        raise SystemExit(f"No start date: pass --start or set {prefix}_START in .env.")
    start = config.parse_when(start_text)
    end_text = args.end or config.profile_setting(profile, "END")
    # No end: up to the end of yesterday, so that no day is exported half-written.
    end = config.parse_when(end_text, end=True) if end_text else start_of_today(profile)
    if end <= start and not end_text:
        raise SystemExit(
            f"Nothing to export yet: the range starts at {start} and, without {prefix}_END,"
            " only complete days are exported (up to the end of yesterday)."
        )
    if end <= start:
        raise SystemExit(f"The end ({end_text}) is not after the start ({start}).")
    now = now_in_column_time(profile)
    if end > now:
        # Traces of the current period are still being written: a file
        # exported now would be incomplete yet look finished to later runs.
        raise SystemExit(f"The end {end} is in the future ({profile.date_column} is now {now:%Y-%m-%d %H:%M}).")
    return start, end


def _cmd_export(args) -> None:
    from pyrates_export import db
    from pyrates_export.export import merge_segments, run_export

    _setup_logging(args.verbose)
    profile = get_profile(args.profile)
    if args.share and profile.name != "v6":
        raise SystemExit("--share only works with the V6 export: pyrates-export export v6 --share")
    view = config.view_name(profile)
    start, end = _resolve_range(profile, args)
    if args.share:
        # Settings of the dataset checked before the export, not after ten minutes of it
        config.pseudonym_key()
        if not args.keep_personal_data:
            config.personal_data_files()
    out_dir = args.out_dir or config.profile_out_dir(profile)
    period = args.period or config.profile_period(profile)
    with db.connector(config.load_db_config(), streaming=True) as connect_fn:
        run_export(
            connect_fn=connect_fn,
            profile=profile,
            view=view,
            start=start,
            end=end,
            out_dir=out_dir,
            period=period,
            slice_size=args.slice_size or config.env_int("SLICE_SIZE", config.DEFAULT_SLICE_SIZE),
            chunk_size=config.env_int("CHUNK_SIZE", config.DEFAULT_CHUNK_SIZE),
            pause=(
                args.pause
                if args.pause is not None
                else config.env_float("SLICE_PAUSE", config.DEFAULT_SLICE_PAUSE)
            ),
            force=args.force,
        )
    if args.merge:
        merge_segments(out_dir)
    if args.share:
        _build_share(args, start, end, out_dir)


def _cmd_merge(args) -> None:
    from pyrates_export.export import merge_segments

    _setup_logging(verbose=False)
    profile = get_profile(args.profile)
    merge_segments(args.traces_dir or config.profile_out_dir(profile), args.out)


def _cmd_share(args) -> None:
    from pyrates_export.profiles import V6

    _setup_logging(verbose=False)
    start, end = _resolve_range(V6, args)
    _build_share(args, start, end, args.traces_dir or config.profile_out_dir(V6))


def default_share_path(start: datetime, end: datetime) -> Path:
    """File of the dataset, named after the first and last days of the range in Paris time."""
    from zoneinfo import ZoneInfo

    paris, utc = ZoneInfo("Europe/Paris"), ZoneInfo("UTC")
    first = start.replace(tzinfo=utc).astimezone(paris)
    last = (end - timedelta(microseconds=1)).replace(tzinfo=utc).astimezone(paris)
    return config.DEFAULT_SHARE_DIR / f"traces_v6_share_{first:%Y-%m-%d}_{last:%Y-%m-%d}.parquet"


def _build_share(args, start: datetime, end: datetime, traces_dir: Path) -> None:
    from pyrates_export.profiles import V6
    from pyrates_export.share import DEFAULT_MIN_VERSION, run_share

    key = config.pseudonym_key()
    names, exceptions, names_source = None, frozenset(), ""
    if not args.keep_personal_data:
        from pyrates_export.personal import load_exceptions, load_names

        names_file, exceptions_file = config.personal_data_files()
        names = load_names(names_file, args.min_name_count)
        names_source = f"file {names_file.name}, first names given at least {args.min_name_count} times"
        exceptions = load_exceptions(exceptions_file)
    out = getattr(args, "share_out", None) or getattr(args, "out", None) or default_share_path(start, end)
    run_share(
        traces_dir=traces_dir,
        start=start,
        end=end,
        key=key,
        out_path=out,
        min_version=args.min_version or config.profile_setting(V6, "MIN_VERSION") or DEFAULT_MIN_VERSION,
        names=names,
        exceptions=exceptions,
        names_source=names_source,
    )


def _cmd_inspect(args) -> None:
    from pyrates_export import db
    from pyrates_export.inspect_db import inspect

    logging.basicConfig(level=logging.WARNING)
    profile = get_profile(args.profile)
    view = config.view_name(profile)
    start, end = _resolve_range(profile, args)
    with db.connector(config.load_db_config()) as connect_fn:
        conn = connect_fn()
        try:
            inspect(conn, profile, view, start, end)
        finally:
            conn.close()


def _cmd_combinations(args) -> None:
    from pyrates_export.analysis import format_table, level_event_combinations

    traces_dir = args.traces_dir or config.profile_out_dir(PROFILES["v4_5"])
    out_csv = args.out or config.DEFAULT_ANALYSIS_DIR / "level_event_combinations.csv"
    headers, rows = level_event_combinations(traces_dir, out_csv)
    print(format_table(headers, rows))
    print(f"\n{len(rows)} combination(s) written to {out_csv}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pyrates-export",
        description="Export Pyrates interaction traces (V4.5 or V6) from MySQL to Parquet files.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    profile_help = "which traces: v4_5 or v6 (they are never mixed)"

    def add_range(p):
        p.add_argument("profile", help=profile_help)
        p.add_argument("--start", help="first moment, 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM:SS' (inclusive)")
        p.add_argument("--end", help="last moment, same formats (inclusive; a date means the whole day)")

    p_export = sub.add_parser("export", help="export traces period by period (resumable)")
    add_range(p_export)
    p_export.add_argument("--period", choices=config.PERIODS, help="one file per day, week or month")
    p_export.add_argument("--out-dir", type=Path, help="output directory")
    p_export.add_argument("--slice-size", type=int, help="ids read per query (default 100000)")
    p_export.add_argument(
        "--pause", type=float, help="seconds of pause between two slices (default 1, 0 for none)"
    )
    p_export.add_argument("--force", action="store_true", help="re-export files already done")
    p_export.add_argument("--merge", action="store_true", help="also write a single merged file at the end")
    p_export.add_argument(
        "--share", action="store_true",
        help="then build the dataset for the research team from the exported files (as the share command)",
    )
    p_export.add_argument("--share-out", type=Path, help="with --share: dataset file")
    p_export.add_argument("--min-version", help="with --share: as for the share command")
    p_export.add_argument("--min-name-count", type=int, default=500, help="with --share: as for the share command")
    p_export.add_argument(
        "--keep-personal-data", action="store_true", help="with --share: as for the share command"
    )
    p_export.add_argument("-v", "--verbose", action="store_true", help="log progress per slice")
    p_export.set_defaults(func=_cmd_export)

    p_merge = sub.add_parser("merge", help="merge the files of one export into a single Parquet file")
    p_merge.add_argument("profile", help=profile_help)
    p_merge.add_argument("--traces-dir", type=Path, help="directory of the exported files")
    p_merge.add_argument("--out", type=Path, help="output file")
    p_merge.set_defaults(func=_cmd_merge)

    p_share = sub.add_parser(
        "share",
        help="dataset for the research team from the exported V6 files: new games of stable"
        " versions only, game_id and class_id pseudonymised",
    )
    p_share.add_argument("--start", help="first moment, as for export (default V6_START)")
    p_share.add_argument("--end", help="last moment, inclusive, as for export (default V6_END)")
    p_share.add_argument(
        "--min-version",
        help="oldest game version accepted for every visit of a game"
        " (default V6_MIN_VERSION of .env, else v2026.12.1, start of the stable traces)",
    )
    p_share.add_argument(
        "--min-name-count", type=int, default=500,
        help="with the INSEE file, keep the first names given at least this many times (default 500)",
    )
    p_share.add_argument(
        "--keep-personal-data", action="store_true",
        help="do not search the code for personal data (no game excluded for it)",
    )
    p_share.add_argument("--traces-dir", type=Path, help="directory of the exported V6 files")
    p_share.add_argument("--out", type=Path, help="output file")
    p_share.set_defaults(func=_cmd_share)

    p_inspect = sub.add_parser("inspect", help="check access, columns, id bounds and query plan")
    add_range(p_inspect)
    p_inspect.set_defaults(func=_cmd_inspect)

    p_comb = sub.add_parser(
        "combinations",
        help="list distinct (level_id, action_name, object_name) from exported V4.5 files",
    )
    p_comb.add_argument("--traces-dir", type=Path, help="directory of exported files")
    p_comb.add_argument("--out", type=Path, help="CSV output path")
    p_comb.set_defaults(func=_cmd_combinations)

    return parser


def main(argv: list[str] | None = None) -> None:
    config.load_env()
    args = build_parser().parse_args(argv)
    import pymysql

    try:
        args.func(args)
    except pymysql.err.OperationalError as exc:
        code = exc.args[0] if exc.args else None
        if code == 2003:
            hint = (
                "The server did not answer on the MySQL port. With SSH_HOST set, check"
                " MYSQL_HOST/MYSQL_PORT as seen from the server (usually localhost:3306)."
            )
        elif code == 1045:
            hint = (
                "The server refused the credentials. Check MYSQL_USER and"
                " MYSQL_PASSWORD (quote the password in .env if it contains # or spaces)."
            )
        elif code == 1142:
            hint = "The MySQL user lacks SELECT on this view."
        else:
            hint = "Check the settings in .env."
        raise SystemExit(f"Database error: {exc}\n{hint}") from None


if __name__ == "__main__":
    main()
