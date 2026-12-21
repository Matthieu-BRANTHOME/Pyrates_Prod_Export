"""Tests of the dataset for the research team (filters and pseudonymisation)."""

import json
import re
from datetime import datetime, timedelta

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from pyrates_export.share import parse_version, pseudonym, run_share

KEY = b"k" * 40
START = datetime(2026, 12, 1, 23, 0)
END = datetime(2026, 12, 3, 23, 0)
CONTEXT = '{"device": "mouse", "version": "%s"}'


class Traces:
    def __init__(self):
        self.rows = []

    def add(self, game, session, action, obj, minute, **extra):
        when = START + timedelta(minutes=minute)
        row = dict(
            id=len(self.rows) + 1, date=when + timedelta(hours=1), server_date=when,
            game_id=game, class_id=extra.pop("class_id", None), session_id=session,
            level_id=1, level_position=extra.pop("position", 1),
            game_time=extra.pop("game_time", 0), progression=extra.pop("progression", 0),
            action_name=action, object_name=obj, code=extra.pop("code", None),
            reason_name=None, context=extra.pop("context", None),
        )
        assert not extra
        self.rows.append(row)

    def visit(self, game, session, minute, version="v2026.12.3", level="STARTED", **extra):
        self.add(game, session, "STARTED", "SESSION", minute,
                 context=None if version is None else CONTEXT % version, class_id=extra.get("class_id"))
        self.add(game, session, level, "LEVEL", minute + 1, **extra)
        self.add(game, session, "LAUNCHED", "FULLY_EXECUTED_PROGRAM", minute + 2,
                 code="walk()", class_id=extra.get("class_id"))

    def write(self, directory, with_class=True):
        directory.mkdir(parents=True, exist_ok=True)
        columns = list(self.rows[0])
        if not with_class:
            columns.remove("class_id")
        types = {"id": pa.int64(), "session_id": pa.int64(), "level_id": pa.int64(),
                 "level_position": pa.int64(), "game_time": pa.int64(), "progression": pa.int64(),
                 "class_id": pa.int64(), "date": pa.timestamp("us"),
                 "server_date": pa.timestamp("us", tz="UTC")}
        day = START
        while day < END:
            following = day + timedelta(days=1)
            rows = [r for r in self.rows if day <= r["server_date"] < following]
            schema = pa.schema(
                [pa.field(c, types.get(c, pa.string())) for c in columns],
                metadata={"profile": "v6", "range_start": day.isoformat(),
                          "range_end": following.isoformat(), "label": f"{day:%Y-%m-%d}"},
            )
            table = pa.table({c: [r[c] for r in rows] for c in columns}, schema=schema)
            pq.write_table(table, directory / f"traces_{day:%Y-%m-%d}.parquet")
            day = following


@pytest.fixture
def traces():
    t = Traces()
    t.visit("free1", 1, 0)                                          # new free game: kept
    t.visit("FREE1", 2, 600, version="v2026.12.14-29-gbfef42d")     # same game, other case
    t.visit("class1", 1, 10, version="v2026.12.14", level="RESUMED", class_id=7)          # new class game: kept
    t.visit("class2", 1, 20, version="v2026.12.14", level="RESUMED", class_id=7)          # same class: kept
    t.visit("before", 2, 30, level="RESUMED", game_time=40)         # first visit before the range
    t.visit("played", 1, 40, level="RESUMED", game_time=40)        # class game played before
    t.visit("old", 1, 50)
    t.visit("old", 2, 900, version="v2026.11.30-abc")               # one visit of an older version
    t.visit("noversion", 1, 60, version=None)                       # visit without version
    t.add("nosession", 1, "STARTED", "SESSION", 70, context=CONTEXT % "v2026.12.3")
    t.add("nosession", 1, "STARTED", "LEVEL", 71)
    t.add("nosession", None, "MOVED", "MOUSE_CURSOR", 72)            # trace without visit number
    t.visit("level2", 1, 80, position=2)                            # first level not the first one
    return t


def test_filters_pseudonyms_and_order(tmp_path, traces):
    traces.write(tmp_path / "traces_v6")
    out = tmp_path / "share.parquet"
    report = run_share(tmp_path / "traces_v6", START, END, KEY, out)

    assert report.games_in_range == 9
    assert report.games_started_before == 3   # before, played, level2
    assert report.games_old_version == 1
    assert report.games_without_version == 2  # noversion, nosession
    assert report.games_kept == 3
    assert (report.class_games_kept, report.classes_kept) == (2, 1)

    table = pq.read_table(out)
    rows = table.to_pylist()
    assert report.traces_kept == len(rows) == 12
    codes = {pseudonym(KEY, "game", g): g for g in ("free1", "class1", "class2")}
    assert {r["game_id"] for r in rows} == set(codes)
    assert pseudonym(KEY, "game", "FREE1") == pseudonym(KEY, "game", "free1")
    assert all(re.fullmatch(r"G_[0-9A-HJKMNP-TV-Z]{10}", r["game_id"]) for r in rows)
    assert all(re.fullmatch(r"C_[0-9A-HJKMNP-TV-Z]{6}", r["class_id"]) for r in rows if r["class_id"])
    class_code = pseudonym(KEY, "class", 7)
    assert {r["class_id"] for r in rows if codes[r["game_id"]].startswith("class")} == {class_code}
    assert {r["class_id"] for r in rows if codes[r["game_id"]] == "free1"} == {None}
    # Order: game code, visit, date, id (visit start trace first: test_visit_start_trace_first)
    keys = [(r["game_id"], r["session_id"], r["date"], r["id"]) for r in rows]
    assert keys == sorted(keys)
    assert table.column_names.index("class_id") == table.column_names.index("game_id") + 1
    # Milliseconds and other columns kept
    assert table.schema.field("server_date").type == pa.timestamp("us", tz="UTC")
    metadata = {k.decode(): v.decode() for k, v in table.schema.metadata.items()}
    assert metadata["min_version"] == "v2026.12.1"
    assert "free1" not in json.dumps(rows, default=str).lower()


def test_codes_depend_on_the_key():
    assert pseudonym(KEY, "game", "abc") != pseudonym(b"x" * 40, "game", "abc")
    assert pseudonym(KEY, "game", "abc") == pseudonym(KEY, "game", "abc")
    assert pseudonym(KEY, "class", 7).startswith("C_")


def test_visit_start_trace_first(tmp_path):
    # Before game version 2026.12.16 the visit start trace came about 0.4 s after the
    # level trace (later date, higher id): it is put first in its visit, in the dataset
    # and in the replay of the editor.
    t = Traces()
    t.add("late", 1, "STARTED", "LEVEL", 10)
    t.add("late", 1, "STARTED", "SESSION", 10, context=CONTEXT % "v2026.12.3")
    t.rows[-1]["date"] += timedelta(milliseconds=400)
    t.add("late", 1, "LAUNCHED", "FULLY_EXECUTED_PROGRAM", 11, code="walk()")
    t.add("late", 2, "STARTED", "SESSION", 20, context=CONTEXT % "v2026.12.16")
    t.add("late", 2, "RESUMED", "LEVEL", 20)
    t.write(tmp_path / "traces_v6")
    out = tmp_path / "share.parquet"
    run_share(tmp_path / "traces_v6", START, END, KEY, out)

    rows = pq.read_table(out).to_pylist()
    assert [(r["session_id"], r["object_name"]) for r in rows] == [
        (1, "SESSION"), (1, "LEVEL"), (1, "FULLY_EXECUTED_PROGRAM"), (2, "SESSION"), (2, "LEVEL")]


def test_min_version_option(tmp_path, traces):
    traces.write(tmp_path / "traces_v6")
    report = run_share(tmp_path / "traces_v6", START, END, KEY, tmp_path / "s.parquet",
                       min_version="v2026.12.4")
    # free1 has a visit in v2026.12.3, old as well: both excluded
    assert report.games_kept == 2
    assert report.games_old_version == 2


def test_files_without_class_column(tmp_path, traces):
    traces.write(tmp_path / "traces_v6", with_class=False)
    report = run_share(tmp_path / "traces_v6", START, END, KEY, tmp_path / "s.parquet")
    table = pq.read_table(tmp_path / "s.parquet")
    assert report.games_kept == 3
    assert set(table.column("class_id").to_pylist()) == {None}


def test_range_must_be_covered(tmp_path, traces):
    traces.write(tmp_path / "traces_v6")
    with pytest.raises(SystemExit, match="do not cover"):
        run_share(tmp_path / "traces_v6", START, END + timedelta(days=1), KEY, tmp_path / "s.parquet")


def test_short_key_and_bad_version(tmp_path, traces):
    traces.write(tmp_path / "traces_v6")
    with pytest.raises(SystemExit, match="at least"):
        run_share(tmp_path / "traces_v6", START, END, b"short", tmp_path / "s.parquet")
    with pytest.raises(SystemExit, match="Invalid version"):
        parse_version("2026.12")


# ---------------------------------------------------------------- personal data

from pyrates_export.personal import EXCEPTIONS, find_personal_data, load_names, normalize

NAMES = frozenset({"lea", "thomas", "emma", "pierre", "jack"})


def kinds(code):
    return [(f.kind, f.term) for f in find_personal_data(code, NAMES, EXCEPTIONS)]


def test_finds_names_emails_phones_in_texts_and_comments():
    assert kinds('say("Bravo Léa")') == [("first_name", "Léa")]
    assert kinds("walk()  # fait par thomas et Jean-Emma") == [("first_name", "thomas"), ("first_name", "Emma")]
    assert kinds("say('d\\'Emma')") == [("first_name", "Emma")]
    assert kinds('say("ecris a tom.l@gmail.com")') == [("email", "tom.l@gmail.com")]
    assert kinds('# 06 12 34 56 78') == [("phone", "06 12 34 56 78")]
    assert kinds('say("L\\u{E9}a")') == [("first_name", "Léa")]


def test_ignores_exceptions_and_game_words():
    assert kinds("avancer(ava)\nfor loup in range(3):") == []  # pieces of words, common words
    assert kinds('say("Pierre et Jack")') == []        # common word, character of the game
    assert kinds('say("#lea")') == [("first_name", "lea")]  # a # inside a text is not a comment
    assert kinds("# Ecrire le code de son programme ci-dessous\nmarcher()") == []


def test_load_insee_file(tmp_path):
    path = tmp_path / "nat.csv"
    path.write_text(
        "sexe;preusuel;annais;nombre\n2;LÉA;2010;400\n2;LÉA;2011;300\n1;THOMAS;2010;100\n"
        "1;_PRENOMS_RARES;2010;9999\n1;AL;2010;9999\n", encoding="utf-8")
    assert load_names(path, min_count=500) == {"lea"}
    path.write_text(
        "sexe;prenom;periode;valeur;rang\n2;LÉA;2010;400;1\n2;LÉA;2011;300;1\n1;THOMAS;2010;100;2\n"
        "1;RARES;2010;9999;3\n", encoding="utf-8")
    assert load_names(path, min_count=500) == {"lea"}
    assert normalize("Éloïse") == "eloise"


def test_games_with_personal_data_are_left_out(tmp_path, traces):
    traces.add("free1", 2, "LAUNCHED", "FULLY_EXECUTED_PROGRAM", 700, code='say("Bravo Lea")')
    traces.write(tmp_path / "traces_v6")
    out = tmp_path / "share.parquet"
    report = run_share(tmp_path / "traces_v6", START, END, KEY, out, names=NAMES, exceptions=EXCEPTIONS)
    assert report.games_personal_data == 1
    assert report.games_kept == 2
    assert pseudonym(KEY, "game", "free1") not in set(pq.read_table(out).column("game_id").to_pylist())
    report_text = (tmp_path / "share.report.txt").read_text(encoding="utf-8")
    assert "games kept: 2" in report_text and "first names" in report_text
    assert "Lea" not in report_text and "free1" not in report_text
    findings = (tmp_path / "share.personal_data.csv").read_text(encoding="utf-8")
    assert "Lea" in findings and pseudonym(KEY, "game", "free1") in findings
    # Without the search, the game stays
    report = run_share(tmp_path / "traces_v6", START, END, KEY, out)
    assert report.games_kept == 3 and not (tmp_path / "share.personal_data.csv").exists()


def test_codes_collision_stops_the_dataset(monkeypatch):
    from pyrates_export import share
    monkeypatch.setattr(share, "GAME_CODE_LENGTH", 1)
    with pytest.raises(SystemExit, match="same code"):
        share._codes(KEY, "game", [f"g{i}" for i in range(100)])


def test_default_name_uses_paris_days():
    from pyrates_export.cli import build_parser, default_share_path
    path = default_share_path(datetime(2026, 12, 1, 23, 0), datetime(2026, 12, 18, 23, 0))
    assert path.name == "traces_v6_share_2026-12-02_2026-12-18.parquet"
    args = build_parser().parse_args(["export", "v6", "--share", "--end", "2026-12-18 22:59:59"])
    assert args.share and not args.keep_personal_data and args.min_name_count == 500


def test_share_option_refused_for_v4_5(monkeypatch):
    from pyrates_export.cli import main
    monkeypatch.setenv("V4_5_VIEW", "traces_V4_5")
    with pytest.raises(SystemExit, match="only works with the V6 export"):
        main(["export", "v4_5", "--share"])


def test_first_names_in_python_names():
    from pyrates_export.personal import find_personal_data
    names = frozenset({"lea", "lucas", "ava"})
    code = "nom_lea = ecouter_chaine()\nfor prenomLucas in range(3):\n    avancer(ava)\nx = 'aucun'"
    found = find_personal_data(code, names, frozenset({"ava"}))
    assert [(f.kind, f.term, f.excerpt) for f in found] == [
        ("first_name_in_python_name", "nom_lea", "nom_lea = ecouter_chaine()"),
        ("first_name_in_python_name", "prenomLucas", "for prenomLucas in range(3):"),
    ]
    # A name in a text is found once, as a text
    assert [f.kind for f in find_personal_data("print('lea')", names, frozenset())] == ["first_name"]


def _trace(i, action, code=None, value=None, obj="CODE_EDITOR_SECTION", session=1, date=None, context=None):
    from pyrates_export.replay import Trace
    return Trace(i, date or f"2026-12-14 10:00:{i:02d}", session, 1, action, obj, None, value, code, context)


def test_replay_finds_a_first_name_typed_then_erased():
    from pyrates_export.replay import texts_to_search
    traces = [
        _trace(1, "STARTED", "avancer()\n", obj="LEVEL"),
        _trace(2, "TYPED", "# fait par L", 10),     # bursts: pieces of words
        _trace(3, "TYPED", "ea", 22),
        _trace(4, "ERASED", "# fait par Lea", 10),  # erased before the launch
        _trace(5, "LAUNCHED", "avancer()\n", obj="FULLY_EXECUTED_PROGRAM"),
    ]
    texts = [(t.trace.id, t.text, t.rebuilt) for t in texts_to_search(traces)]
    assert (4, "# fait par Lea", True) in texts               # searched before the erase
    assert all("par L\n" not in text for _, text, _ in texts)  # not the piece being typed
    assert texts[-1] == (5, "avancer()\n", True)


def test_replay_searches_the_last_state_of_an_editor():
    from pyrates_export.replay import texts_to_search
    traces = [_trace(1, "STARTED", "", obj="LEVEL"), _trace(2, "TYPED", "x = 'Lea'", 0)]   # page closed, no launch
    assert [(t.trace.id, t.text) for t in texts_to_search(traces)][-1] == (2, "x = 'Lea'")


def test_replay_ignores_copies_and_falls_back_on_pieces():
    from pyrates_export.replay import texts_to_search
    traces = [
        _trace(1, "STARTED", "", obj="LEVEL"),
        _trace(2, "TYPED", "ab", 0, date="2026-12-14 10:00:01"),
        _trace(3, "TYPED", "cd", 2, date="2026-12-14 10:00:02"),
        _trace(4, "TYPED", "ab", 0, date="2026-12-14 10:00:01"),   # batch sent twice
        _trace(5, "TYPED", "cd", 2, date="2026-12-14 10:00:02"),
        _trace(6, "ERASED", "zz", 0),                                # cannot be replayed
        _trace(7, "TYPED", "06 12 34 56 78", 0),                     # editor unknown: the piece itself
    ]
    texts = [(t.trace.id, t.text, t.rebuilt) for t in texts_to_search(sorted(traces, key=lambda t: (t.date, t.id)))]
    assert (6, "zz", False) in texts and all(i not in (4, 5) for i, _, _ in texts)
    assert (6, "zz", False) in texts and (7, "06 12 34 56 78", False) in texts


def test_emails_and_phones_anywhere_in_the_code():
    from pyrates_export.personal import find_personal_data
    found = find_personal_data("x = 0612345678\nmail = a.b@ecole.fr", frozenset(), frozenset())
    assert sorted((f.kind, f.term) for f in found) == [("email", "a.b@ecole.fr"), ("phone", "0612345678")]
