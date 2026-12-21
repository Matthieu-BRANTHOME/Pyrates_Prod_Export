"""Rebuilding of the code editor from the typing traces (V6).

Python version of the rules of the game's own tool (codeReplay.js, see part
B.10 of the documentation of the traces). The traces of one game are given in
order (date, then id). The code of the editor is followed for each visit and
level: it is known from the code loaded at the start of a level (STARTED,
RESUMED, RESTARTED) and from each launched program (LAUNCHED), and is changed
by the edition traces: TYPED and PASTED insert their code at the position
`value`, ERASED and CUT remove it.

It is used to search the personal data in every state of the editor, not only
in the launched programs: a first name typed then erased before a launch is
only in the typing traces, and those hold pieces of words (bursts of typing).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Iterable, Iterator

LEVEL_START_ACTIONS = ("STARTED", "RESUMED", "RESTARTED")
EDIT_ACTIONS = ("TYPED", "ERASED", "PASTED", "CUT")
INSERT_ACTIONS = ("TYPED", "PASTED")
REPLAY_ACTIONS = LEVEL_START_ACTIONS + EDIT_ACTIONS + ("LAUNCHED",)

# Characters the server writes as \u{XXXX} (outside latin1)
_ESCAPE = re.compile(r"\\u\{([0-9A-Fa-f]{1,6})\}")


def decode(text: str | None) -> str | None:
    if text is None:
        return None

    def character(match: re.Match) -> str:
        code_point = int(match.group(1), 16)
        return chr(code_point) if code_point <= 0x10FFFF else match.group(0)

    return _ESCAPE.sub(character, text)


@dataclass
class Trace:
    id: int
    date: object
    session_id: int | None
    level_id: int
    action: str
    object: str
    reason: str | None
    value: int | None
    code: str | None
    context: str | None = None


def copy_ids(traces: list[Trace]) -> set[int]:
    """Ids of the copies of traces sent twice (same rule as CopyFilter of codeReplay.js).

    A batch whose answer was lost is sent again and recorded twice: the copy has
    the same values except id and server_date. A copy is a run of traces (in id
    order) equal one by one to an earlier run that ends before it and covers at
    least two dates (the characters of one undo all have one date).
    """
    ordered = sorted(traces, key=lambda t: t.id)
    keys = [(t.session_id, t.level_id, str(t.date), t.action, t.object, t.reason, t.value, t.code) for t in ordered]
    earlier: dict[tuple, list[int]] = {}
    copies: set[int] = set()
    i = 0
    while i < len(ordered):
        best = 0
        for j in earlier.get(keys[i], []):
            length = 0
            while i + length < len(ordered) and j + length < i and keys[j + length] == keys[i + length]:
                length += 1
            best = max(best, length)
        if len({str(ordered[k].date) for k in range(i, i + best)}) >= 2:
            copies.update(ordered[k].id for k in range(i, i + best))
            i += best
            continue
        earlier.setdefault(keys[i], []).append(i)
        i += 1
    return copies


def _untraced(context: str | None) -> bool:
    """True if the visit was played without the activity tracker (typing not traced)."""
    if not context:
        return False
    try:
        value = json.loads(context)
    except ValueError:
        return False
    return isinstance(value, dict) and value.get("activity_tracker") is False


def _lines_around(code: str, start: int, end: int) -> str:
    """The whole lines of code that hold the characters from start to end."""
    first = code.rfind("\n", 0, start) + 1
    last = code.find("\n", end)
    return code[first:] if last < 0 else code[first:last]


@dataclass
class Text:
    trace: Trace
    text: str
    rebuilt: bool   # False: only the text of the trace (editor unknown at that time)
    complete: bool = True   # False: lines about to be erased (words may be being corrected)


def texts_to_search(traces: Iterable[Trace]) -> Iterator[Text]:
    """Every text that was in the editor of one game, once at least.

    The editor is searched when text is about to leave it, and when it is
    complete: the code loaded or launched (whole), the lines an erase or a cut
    is about to change (as they are before it), and the last state of each
    editor (visit and level) changed since. A word being typed (end of a burst
    of typing in the middle of a word) is thus not searched until it is
    complete. When the editor is unknown (visit without typing traces, replay
    that failed), the text of the edition trace itself is given, until the next
    launched program.
    """
    traces = list(traces)
    copies = copy_ids(traces)
    codes: dict[tuple, str | None] = {}
    changed: dict[tuple, Trace] = {}   # editors changed since they were last searched -> last trace
    untraced_visits: set = set()
    for trace in traces:
        if trace.id in copies:
            continue
        if trace.object == "SESSION" and trace.action == "STARTED":
            if _untraced(trace.context):
                untraced_visits.add(trace.session_id)
            continue
        key = (trace.session_id, trace.level_id)
        code = decode(trace.code)
        traced = trace.session_id not in untraced_visits
        if (trace.object == "LEVEL" and trace.action in LEVEL_START_ACTIONS) or trace.action == "LAUNCHED":
            if key in changed and codes.get(key) and codes.get(key) != code:
                yield Text(changed[key], codes[key], True)
            changed.pop(key, None)
            codes[key] = code if traced else None
            if code:
                yield Text(trace, code, True)
            continue
        if trace.action not in EDIT_ACTIONS or code is None:
            continue
        before = codes.get(key)
        position = trace.value
        after = None
        if before is not None and position is not None and position <= len(before):
            if trace.action in INSERT_ACTIONS:
                after = before[:position] + code + before[position:]
            elif before[position:position + len(code)] == code:
                yield Text(trace, _lines_around(before, position, position + len(code)), True, False)
                after = before[:position] + before[position + len(code):]
        if after is None:
            # Replay failed: the editor as it was (it may hold text typed since the last search), then the piece
            if before:
                yield Text(trace, before, True, False)
            yield Text(trace, code, False, False)
            changed.pop(key, None)
        else:
            changed[key] = trace
        codes[key] = after
    for key, trace in changed.items():
        if codes.get(key):
            yield Text(trace, codes[key], True)
