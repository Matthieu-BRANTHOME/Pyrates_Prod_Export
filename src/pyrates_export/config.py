"""Configuration loaded from the environment (.env file)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv

from pyrates_export.profiles import Profile

DEFAULT_ANALYSIS_DIR = Path("data/analysis")
DEFAULT_SHARE_DIR = Path("data/share_v6")
DEFAULT_SLICE_SIZE = 100_000
DEFAULT_CHUNK_SIZE = 20_000
DEFAULT_SLICE_PAUSE = 1.0
PERIODS = ("day", "week", "month")


@dataclass(frozen=True)
class DbConfig:
    # host and port of MySQL as seen from the machine running the export, or
    # from the server when ssh_host is set (MySQL is then reached through an
    # SSH tunnel and is usually "localhost" on the server).
    host: str
    port: int
    user: str
    password: str
    database: str
    ssl: bool
    read_timeout: int
    ssh_host: str | None


def load_env() -> None:
    """Load .env from the current directory (existing variables win)."""
    load_dotenv(Path.cwd() / ".env")


def _get(name: str) -> str:
    return os.environ.get(name, "").strip()


def _required(name: str) -> str:
    value = _get(name)
    if not value:
        raise SystemExit(f"Missing setting {name}. Copy .env.example to .env and fill it in.")
    return value


def _flag(name: str) -> bool:
    return _get(name).lower() in {"1", "true", "yes", "on"}


def load_db_config() -> DbConfig:
    ssh_host = _get("SSH_HOST") or None
    return DbConfig(
        host=_get("MYSQL_HOST") or ("localhost" if ssh_host else _required("MYSQL_HOST")),
        port=int(_get("MYSQL_PORT") or 3306),
        user=_required("MYSQL_USER"),
        password=_required("MYSQL_PASSWORD"),
        database=_required("MYSQL_DATABASE"),
        ssl=_flag("MYSQL_SSL"),
        read_timeout=int(_get("MYSQL_READ_TIMEOUT") or 600),
        ssh_host=ssh_host,
    )


def view_name(profile: Profile) -> str:
    """Backtick-quoted name of the profile's view, from <PREFIX>_VIEW.

    The name is case-sensitive on the server: a wrong case fails with error 1146.
    """
    setting = f"{profile.env_prefix}_VIEW"
    name = _required(setting)
    if not re.fullmatch(r"[A-Za-z0-9_$]+", name):
        raise SystemExit(f"{setting} is not a valid identifier: {name!r}")
    return f"`{name}`"


def parse_when(text: str, *, end: bool = False) -> datetime:
    """Parse a date or a date-time setting.

    A start is taken as given; a date alone means midnight. An end is
    inclusive and returned as an exclusive bound: a date alone covers the
    whole day, a time without fractional seconds covers the whole second.
    """
    text = text.strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            day = date.fromisoformat(text)
            moment = datetime(day.year, day.month, day.day)
            return moment + timedelta(days=1) if end else moment
        moment = datetime.fromisoformat(text.replace(" ", "T", 1))
    except ValueError:
        raise SystemExit(
            f"Invalid date {text!r}: use YYYY-MM-DD or 'YYYY-MM-DD HH:MM:SS'."
        ) from None
    if moment.tzinfo is not None:
        raise SystemExit(f"Invalid date {text!r}: write it without a time zone offset.")
    if end and moment.microsecond == 0:
        moment += timedelta(seconds=1)
    return moment


def profile_setting(profile: Profile, key: str) -> str:
    return _get(f"{profile.env_prefix}_{key}")


def profile_out_dir(profile: Profile) -> Path:
    value = profile_setting(profile, "OUT_DIR")
    return Path(value) if value else profile.default_out_dir


def profile_period(profile: Profile) -> str:
    value = profile_setting(profile, "PERIOD").lower() or profile.default_period
    if value not in PERIODS:
        raise SystemExit(
            f"{profile.env_prefix}_PERIOD must be one of {', '.join(PERIODS)}, not {value!r}."
        )
    return value


def env_int(name: str, default: int) -> int:
    value = _get(name)
    return int(value) if value else default


def env_float(name: str, default: float) -> float:
    value = _get(name)
    return float(value) if value else default


def pseudonym_key() -> bytes:
    """Secret key of the pseudonymisation of the shared datasets (PSEUDONYM_KEY).

    Without the key, nobody can go back from a code to the game. The same key
    must be kept for every dataset, so that a game keeps its code.
    """
    value = _get("PSEUDONYM_KEY")
    if not value:
        raise SystemExit(
            "Missing setting PSEUDONYM_KEY in .env. Generate one with:\n"
            "  python -c \"import secrets; print(secrets.token_hex(32))\"\n"
            "and keep it: the same key gives the same codes from one dataset to the next."
        )
    return value.encode("utf-8")


def personal_data_files() -> tuple[Path, Path | None]:
    """File of first names (NAMES_FILE) and file of exceptions (NAMES_EXCEPTIONS_FILE, optional)."""
    names = _get("NAMES_FILE")
    if not names:
        raise SystemExit(
            "Missing setting NAMES_FILE in .env: file of first names used to search the code for"
            " personal data (for example the national file of first names of INSEE)."
            " Or pass --keep-personal-data to skip the search."
        )
    if not Path(names).exists():
        raise SystemExit(f"NAMES_FILE: no file {names}.")
    exceptions = _get("NAMES_EXCEPTIONS_FILE")
    if exceptions and not Path(exceptions).exists():
        raise SystemExit(f"NAMES_EXCEPTIONS_FILE: no file {exceptions}.")
    return Path(names), (Path(exceptions) if exceptions else None)
