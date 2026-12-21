"""Search for personal data in the code written by the students.

The code is never changed (that would break the rebuilding of the code from the
typing traces): a game whose code holds personal data is left out of the
dataset as a whole.

What is searched, in every state of the code editor (rebuilt from the typing
traces, see replay.py):

- e-mail addresses and French phone numbers, anywhere in the code;
- first names, in the texts (strings between quotes), the comments and the
  Python names (variables, functions; nom_lea and prenomLea are cut into their
  parts), from a list of first names (for example the file of first names of
  INSEE), except the words of the game and the first names that are also
  common words (EXCEPTIONS, and a file of exceptions of one's own).

"""

from __future__ import annotations

import builtins
import csv
import keyword
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MIN_NAME_COUNT = 500
MIN_NAME_LENGTH = 3

# First names that are also common words, words of the game, or pieces of
# words often typed in programs (ava for avancer, chainez for chaine). Compared
# without case and accents. A file of exceptions completes the list.
EXCEPTIONS = frozenset("""
jack mary pirate perroquet coco capitaine
ange angele aime aimee aurore avril belle blanche celeste claire constance
david dominique eden espoir fleur france gaston grace honore iris jade
joie joyeux juste justice lune lys marin marine melodie merci mercedes
modeste noel noe olive oceane paris patience paul perle pierre prosper
prudence reine rose roi sage salut soleil soline sylvain toussaint valentin
victoire victor ciel ete hiver printemps automne star nova miel prince
gilles cesar leo mars may june april summer will mark bill sun amour
prudent line can even don just any come jaime max
clet
ava loup clair said mai conception nil van sauveur chainez ina dan nana
candy mario zelda ariel peter urbain roman israel
""".split())

# Python keywords and built-in names (else, elif, max…): code put in comments
EXCEPTIONS = EXCEPTIONS | frozenset(
    word.lower() for word in keyword.kwlist + dir(builtins) if word.isalpha()
)

_TEXT_OR_COMMENT = re.compile(
    r'"""[\s\S]*?(?:"""|$)|\'\'\'[\s\S]*?(?:\'\'\'|$)'
    r'|"(?:[^"\\\n]|\\.)*"?|\'(?:[^\'\\\n]|\\.)*\'?|#[^\n]*'
)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?<!\d)(?:\+33[\s.-]?|0)[1-9](?:[\s.-]?\d{2}){4}(?!\d)")
_WORD = re.compile(r"[^\W\d_]+")
# Characters the server writes as \u{XXXX} (outside latin1)
_ESCAPE = re.compile(r"\\u\{([0-9A-Fa-f]{1,6})\}")


def normalize(word: str) -> str:
    """Lower case without accents."""
    decomposed = unicodedata.normalize("NFKD", word.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def load_names(path: Path, min_count: int = DEFAULT_MIN_NAME_COUNT) -> frozenset[str]:
    """First names of a file, normalized.

    The national file of first names of INSEE (columns sexe;prenom;periode;valeur
    since the 2025 edition, sexe;preusuel;annais;nombre before, separated by ;) is
    summed over the years and keeps the names given at least min_count times; any
    other file holds one first name per line.
    """
    with open(path, encoding="utf-8-sig", newline="") as handle:
        first_line = handle.readline()
        handle.seek(0)
        header = first_line.lower()
        if "preusuel" in header or ("prenom" in header and "valeur" in header):
            separator = ";" if ";" in first_line else ","
            totals: dict[str, int] = {}
            for row in csv.DictReader(handle, delimiter=separator):
                row = {k.lower(): v for k, v in row.items()}
                name = (row.get("preusuel") or row.get("prenom") or "").strip()
                # Rare first names grouped under _PRENOMS_RARES (RARES since 2025)
                if not name or name.startswith("_") or name.upper() == "RARES":
                    continue
                try:
                    count = int(row.get("nombre") or row.get("valeur") or 0)
                except ValueError:
                    continue
                key = normalize(name)
                totals[key] = totals.get(key, 0) + count
            names = {name for name, total in totals.items() if total >= min_count}
        else:
            names = {normalize(line.strip()) for line in handle if line.strip()}
    names = {n for n in names if len(n) >= MIN_NAME_LENGTH}
    if not names:
        raise SystemExit(f"No first name found in {path}.")
    return frozenset(names)


def load_exceptions(path: Path | None) -> frozenset[str]:
    words = set(EXCEPTIONS)
    if path is not None:
        with open(path, encoding="utf-8") as handle:
            words |= {normalize(line.split("#")[0].strip()) for line in handle if line.split("#")[0].strip()}
    return frozenset(words)


@dataclass(frozen=True)
class Finding:
    kind: str     # email, phone, first_name or first_name_in_python_name
    term: str     # what was found
    excerpt: str  # the text or comment that holds it


def texts_and_comments(code: str) -> list[str]:
    code = _ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), code)
    return [m.group(0) for m in _TEXT_OR_COMMENT.finditer(code)]


_IDENTIFIER = re.compile(r"[^\W\d]\w*")
# Parts of a Python name: nom_lea -> nom, lea; prenomLea -> prenom, Lea
_NAME_PARTS = re.compile(r"_+|(?<=[a-z])(?=[A-Z])")


def python_names(code: str) -> list[tuple[str, str]]:
    """Python names of the code (outside texts and comments), each with its line."""
    code = _ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), code)
    # Texts and comments blanked out, line breaks kept
    rest = _TEXT_OR_COMMENT.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), code)
    lines = code.split("\n")
    names = []
    for number, line in enumerate(rest.split("\n")):
        for match in _IDENTIFIER.finditer(line):
            names.append((match.group(0), lines[number].strip()))
    return names


def _line_of(code: str, start: int, end: int) -> str:
    first = code.rfind("\n", 0, start) + 1
    last = code.find("\n", end)
    return (code[first:] if last < 0 else code[first:last]).strip()


def find_personal_data(
    code: str, names: frozenset[str], exceptions: frozenset[str], python_names_too: bool = True,
) -> list[Finding]:
    """Personal data in a code. With no names (empty set), only e-mails and phones.

    python_names_too False: first names searched in the texts and comments only
    (code being corrected: a Python name may be a word being typed, eli for elif).
    """
    code = _ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), code)
    findings = []
    for match in _EMAIL.finditer(code):
        findings.append(Finding("email", match.group(0), _line_of(code, match.start(), match.end())[:200]))
    for match in _PHONE.finditer(code):
        findings.append(Finding("phone", match.group(0), _line_of(code, match.start(), match.end())[:200]))
    if not names:
        return findings
    for identifier, line in (python_names(code) if python_names_too else []):
        for part in _NAME_PARTS.split(identifier):
            key = normalize(part)
            if len(key) >= MIN_NAME_LENGTH and key in names and key not in exceptions:
                findings.append(Finding("first_name_in_python_name", identifier, line[:200]))
    for text in texts_and_comments(code):
        excerpt = text[:200]
        for match in _WORD.finditer(text):
            word = match.group(0)
            key = normalize(word)
            if len(key) >= MIN_NAME_LENGTH and key in names and key not in exceptions:
                findings.append(Finding("first_name", word, excerpt))
    return findings
