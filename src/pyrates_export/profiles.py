"""The two trace exports and the fixed rules attached to each of them.

The V4.5 and V6 traces live in the same table but follow different schemas and
documentations. They are exported separately, each through its own view, with
its own date column, period and output directory, and must never be mixed.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Profile:
    name: str
    # Prefix of the settings of this export in .env (VIEW, START, END, OUT_DIR, PERIOD).
    env_prefix: str
    # Column used to turn the requested dates into id bounds.
    date_column: str
    # Time zone of date_column values ("UTC"), or None when the column holds
    # the local time of the student's computer, of unknown time zone.
    date_column_tz: str | None
    # Time zone in which day / week / month files are cut, or None to cut on
    # the column's own (naive) time.
    period_tz: str | None
    default_period: str
    default_out_dir: Path
    # Condition every exported row must meet, on top of the id range.
    fixed_filter: str
    # Highest id that may belong to this export, if any.
    max_id: int | None
    # Columns the export cannot do without. Every other column of the view is
    # exported as well, so columns added to the view later are not lost.
    required_columns: tuple[str, ...]


# Last trace written by the V4.5 version of the game. The V4.5 view does not
# expose server_date, so the V4.5 rule "server_date IS NULL" can only be
# applied through this bound: the first V6 trace is the next id.
V4_5_LAST_ID = 33_055_807

V4_5 = Profile(
    name="v4_5",
    env_prefix="V4_5",
    date_column="date",
    date_column_tz=None,
    period_tz=None,
    default_period="month",
    default_out_dir=Path("data/traces_v4_5"),
    fixed_filter=f"`id` <= {V4_5_LAST_ID}",
    max_id=V4_5_LAST_ID,
    required_columns=("id", "date", "game_id", "level_id", "action_name", "object_name"),
)

V6 = Profile(
    name="v6",
    env_prefix="V6",
    date_column="server_date",
    date_column_tz="UTC",
    period_tz="Europe/Paris",
    default_period="day",
    default_out_dir=Path("data/traces_v6"),
    fixed_filter="`server_date` IS NOT NULL",
    max_id=None,
    required_columns=(
        "id", "server_date", "game_id", "session_id", "level_id", "level_position",
        "action_name", "object_name",
    ),
)

PROFILES = {profile.name: profile for profile in (V4_5, V6)}
ALIASES = {"v4.5": "v4_5", "v45": "v4_5", "4.5": "v4_5", "6": "v6"}


def get_profile(name: str) -> Profile:
    key = ALIASES.get(name.lower(), name.lower())
    try:
        return PROFILES[key]
    except KeyError:
        raise SystemExit(f"Unknown export {name!r}: choose one of {', '.join(PROFILES)}.")
