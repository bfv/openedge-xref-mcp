"""Parser for OpenEdge ABL COMPILE ... XREF text output files.

Each line of an XREF file has the format (see the COMPILE statement reference):

    source-name file-name line-number xref-type xref-information

Fields are whitespace separated, but xref-information may itself contain
spaces, so it is captured as the remainder of the line. Names containing spaces
are enclosed in double quotes.

One layout has no line number: "source-name file-name IMPLICIT INVOKE target",
for a call the compiler adds itself (such as to a super constructor). It becomes
an INVOKE entry with line number 0.

Files start with a COMPILE entry that names the compiled program. All entries up
to the next one belong to that program, also when their source-name is an include
file.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path

from .models import CALL_TYPES, DECLARATION_TYPES, TYPE_DECLARATION_TYPES, XrefEntry

_LINE_RE = re.compile(
    r"""^
    (?P<source_name>"[^"]+"|\S+)\s+
    (?P<file_name>"[^"]+"|\S+)\s+
    (?:
        (?P<line_number>\d+)\s+(?P<xref_type>[A-Z][A-Z0-9-]*)\s*
        | IMPLICIT\s+INVOKE\s+
    )
    (?P<detail>.*)
    $""",
    re.VERBOSE,
)
_XREF_TYPE_RE = re.compile(r"[A-Z][A-Z0-9-]*")

# xref-types seen so far; avoids running _XREF_TYPE_RE for every line
_valid_types: set[str] = set()


def _is_xref_type(token: str) -> bool:
    if token in _valid_types:
        return True
    if _XREF_TYPE_RE.fullmatch(token):
        _valid_types.add(token)
        return True
    return False


def parse_line(line: str, xref_file: str) -> XrefEntry | None:
    """Parse a single XREF line, returning None for blank/unrecognized lines.

    A single line does not tell which program was compiled, so `program` is the
    source name; parse_text() does know.
    """
    parts = line.split(None, 4)
    if len(parts) >= 4:
        source_name, file_name, line_number, xref_type = parts[:4]
        if (
            line_number.isascii()
            and line_number.isdigit()
            and source_name[0] != '"'
            and file_name[0] != '"'
            and _is_xref_type(xref_type)
        ):
            return XrefEntry(
                source_name=sys.intern(source_name),
                file_name=sys.intern(file_name),
                line_number=int(line_number),
                xref_type=sys.intern(xref_type),
                detail=parts[4].strip() if len(parts) == 5 else "",
                xref_file=xref_file,
                program=sys.intern(source_name),
            )
    # Rare layouts the fast path does not cover: quoted names, implicit invokes,
    # a type glued to its detail.
    return _parse_line_regex(line, xref_file)


def _parse_line_regex(line: str, xref_file: str) -> XrefEntry | None:
    match = _LINE_RE.match(line.rstrip("\n"))
    if not match:
        return None
    source_name = sys.intern(match.group("source_name").strip('"'))
    return XrefEntry(
        source_name=source_name,
        file_name=sys.intern(match.group("file_name").strip('"')),
        line_number=int(match.group("line_number") or 0),
        xref_type=sys.intern(match.group("xref_type") or "INVOKE"),
        detail=match.group("detail").strip(),
        xref_file=xref_file,
        program=source_name,
    )


def parse_text(text: str, xref_file: str) -> Iterator[XrefEntry]:
    # Hot loop: the fast path of parse_line is inlined to avoid a call per line.
    intern = sys.intern
    valid_types = _valid_types
    program = ""  # source of the last COMPILE entry, or else of the first entry
    # not splitlines(): that also splits on characters such as form feed and U+0085
    for line in text.split("\n"):
        parts = line.split(None, 4)
        if len(parts) >= 4:
            line_number, xref_type = parts[2], parts[3]
            if (
                line_number.isascii()
                and line_number.isdigit()
                and parts[0][0] != '"'
                and parts[1][0] != '"'
                and (xref_type in valid_types or _is_xref_type(xref_type))
            ):
                source_name = intern(parts[0])
                if xref_type == "COMPILE" or not program:
                    program = source_name
                yield XrefEntry(  # positional: noticeably faster than keywords here
                    source_name,
                    intern(parts[1]),  # file_name
                    int(line_number),
                    intern(xref_type),
                    parts[4].strip() if len(parts) == 5 else "",  # detail
                    xref_file,
                    program,
                )
                continue
        entry = _parse_line_regex(line, xref_file)
        if entry is not None:
            if entry.xref_type == "COMPILE" or not program:
                program = entry.source_name
            yield entry._replace(program=program)


def parse_file(
    path: Path, xref_file: str | None = None, encoding: str = "utf-8"
) -> list[XrefEntry]:
    text = path.read_text(encoding=encoding, errors="replace")
    return list(parse_text(text, xref_file if xref_file is not None else str(path)))


# Members of a class. Only temp-tables (and work-files) among them are tables.
_DATA_MEMBER_QUALIFIERS = frozenset(
    {
        "DATA-MEMBER",
        "INHERITED-DATA-MEMBER",
        "PUBLIC-DATA-MEMBER",
        "PROTECTED-DATA-MEMBER",
        "PRIVATE-DATA-MEMBER",
        "PACKAGE-PROTECTED-DATA-MEMBER",
        "PACKAGE-PRIVATE-DATA-MEMBER",
    }
)
_NON_TABLE_QUALIFIERS = frozenset(
    {
        "INHERITED-PROPERTY",
        "PUBLIC-PROPERTY",
        "PROTECTED-PROPERTY",
        "PRIVATE-PROPERTY",
        "PACKAGE-PROTECTED-PROPERTY",
        "PACKAGE-PRIVATE-PROPERTY",
        "SHARED",
    }
)
_TEMP_TABLE_MARKERS = frozenset({"TEMPTABLE", "WORKFILE"})
_TRAILING_MARKERS = _TEMP_TABLE_MARKERS | {"WHOLE-INDEX"}

# ABL names may contain # $ % & - and _ besides letters and digits.
_TABLE_NAME_RE = re.compile(r"[\w#$%&-]+(?:\.[\w#$%&-]+)*")


def extract_table_field(entry: XrefEntry) -> tuple[str | None, str | None]:
    """Best-effort extraction of (table, field) from a table-reference entry.

    Handles ACCESS / UPDATE / CREATE / DELETE / REFERENCE / SEARCH / SORT-ACCESS
    entries, e.g. "sports2020.Order OrderNum" -> ("sports2020.Order", "OrderNum").
    A temp-table that is a class member is returned as "package.Class:table".
    SEARCH entries name an index, not a field, so their field is always None.
    Returns (None, None) when the detail does not look like a table reference
    (for example class property access such as "PUBLIC-PROPERTY foo:Bar", or a
    sequence such as "sports2020.NextOrdNum SEQUENCE").
    """
    table, name = _table_and_name_from_detail(entry.detail)
    return table, None if entry.xref_type == "SEARCH" else name


# The same "table field" details recur across many files; memoize the parsing.
@lru_cache(maxsize=65536)
def _table_and_name_from_detail(detail: str) -> tuple[str | None, str | None]:
    """Split a detail in its table and the field (or, for SEARCH, index) after it."""
    tokens = detail.split()
    if not tokens or tokens[0] in _NON_TABLE_QUALIFIERS or tokens[1:] == ["SEQUENCE"]:
        return None, None
    if tokens[0] in _DATA_MEMBER_QUALIFIERS:
        tokens = tokens[1:]
        if not tokens or _TEMP_TABLE_MARKERS.isdisjoint(tokens[1:]):
            return None, None  # a variable, not a table
        table_name = tokens[0].rpartition(":")[2]
    else:
        table_name = tokens[0]
    if not _TABLE_NAME_RE.fullmatch(table_name):
        return None, None
    name = tokens[1] if len(tokens) > 1 and tokens[1] not in _TRAILING_MARKERS else None
    return tokens[0], name


_DYNAMIC_RUN_RE = re.compile(r"VALUE\s*\(", re.IGNORECASE)


def extract_call_target(entry: XrefEntry) -> str | None:
    """Best-effort extraction of the called program/method for RUN/INVOKE/NEW.

    For RUN this leaves out quotes and options such as PERSISTENT. The target of
    RUN VALUE(...) is only known at runtime; it is returned as the expression,
    e.g. "VALUE(lcProgram)" (see is_dynamic_target).
    """
    if entry.xref_type not in CALL_TYPES:
        return None
    detail = entry.detail
    if entry.xref_type == "RUN":
        quoted = detail.startswith('"')
        if quoted:
            detail = detail[1:].partition('"')[0].strip()
        if is_dynamic_target(detail):
            # an argument list leaves its opening parenthesis: "VALUE(x) ("
            return detail.removesuffix("(").rstrip()
        if not quoted:
            detail = detail.partition(" ")[0]
    return detail.split(",", 1)[0].strip()


# Position of the name in the comma separated detail, after modifiers such as PUBLIC.
_DECLARED_NAME_POSITION = {"METHOD": 5, "CONSTRUCTOR": 4}


def extract_declared_name(entry: XrefEntry) -> str | None:
    """The method, constructor, internal procedure or function that an entry declares."""
    if entry.xref_type not in DECLARATION_TYPES:
        return None
    position = _DECLARED_NAME_POSITION.get(entry.xref_type, 0)
    parts = entry.detail.split(",", position + 1)
    return parts[position].strip() or None if len(parts) > position else None


def extract_supertypes(entry: XrefEntry) -> tuple[str, list[str]] | None:
    """The class or interface that an entry declares, and what it inherits or implements.

    For example "app.Order,INHERITS app.Base,IMPLEMENTS app.IOrder app.IData,,,,".
    """
    if entry.xref_type not in TYPE_DECLARATION_TYPES:
        return None
    name, *parts = entry.detail.split(",")
    supertypes: list[str] = []
    for part in parts:
        keyword, _, names = part.strip().partition(" ")
        if keyword in {"INHERITS", "IMPLEMENTS"}:
            supertypes += names.split()
    return name.strip(), supertypes


def is_dynamic_target(target: str) -> bool:
    """Whether a call target is a RUN VALUE(...) expression instead of a name."""
    return _DYNAMIC_RUN_RE.match(target) is not None
