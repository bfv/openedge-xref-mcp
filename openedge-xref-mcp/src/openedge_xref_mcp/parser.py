"""Parser for OpenEdge ABL COMPILE ... XREF text output files.

Each line of an XREF file has the format (see the COMPILE statement reference):

    source-name file-name line-number xref-type xref-information

Fields are whitespace separated, but xref-information may itself contain
spaces, so it is captured as the remainder of the line.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable, Iterator
from functools import lru_cache
from pathlib import Path

from .models import CALL_TYPES, XrefEntry

_LINE_RE = re.compile(
    r"""^
    (?P<source_name>\S+)\s+
    (?P<file_name>\S+)\s+
    (?P<line_number>\d+)\s+
    (?P<xref_type>[A-Z][A-Z0-9-]*)\s*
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
    """Parse a single XREF line, returning None for blank/unrecognized lines."""
    parts = line.split(None, 4)
    if len(parts) >= 4:
        source_name, file_name, line_number, xref_type = parts[:4]
        if line_number.isascii() and line_number.isdigit() and _is_xref_type(xref_type):
            return XrefEntry(
                source_name=sys.intern(source_name),
                file_name=sys.intern(file_name),
                line_number=int(line_number),
                xref_type=sys.intern(xref_type),
                detail=parts[4].strip() if len(parts) == 5 else "",
                xref_file=xref_file,
            )
    # Rare layouts the fast path does not cover, e.g. a type glued to its detail.
    return _parse_line_regex(line, xref_file)


def _parse_line_regex(line: str, xref_file: str) -> XrefEntry | None:
    match = _LINE_RE.match(line.rstrip("\n"))
    if not match:
        return None
    return XrefEntry(
        source_name=sys.intern(match.group("source_name")),
        file_name=sys.intern(match.group("file_name")),
        line_number=int(match.group("line_number")),
        xref_type=sys.intern(match.group("xref_type")),
        detail=match.group("detail").strip(),
        xref_file=xref_file,
    )


def parse_text(text: str, xref_file: str) -> Iterator[XrefEntry]:
    # Hot loop: the fast path of parse_line is inlined to avoid a call per line.
    intern = sys.intern
    valid_types = _valid_types
    for line in text.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 4:
            line_number, xref_type = parts[2], parts[3]
            if (
                line_number.isascii()
                and line_number.isdigit()
                and (xref_type in valid_types or _is_xref_type(xref_type))
            ):
                yield XrefEntry(  # positional: noticeably faster than keywords here
                    intern(parts[0]),  # source_name
                    intern(parts[1]),  # file_name
                    int(line_number),
                    intern(xref_type),
                    parts[4].strip() if len(parts) == 5 else "",  # detail
                    xref_file,
                )
                continue
        entry = _parse_line_regex(line, xref_file)
        if entry is not None:
            yield entry


def parse_file(path: Path, xref_file: str | None = None) -> list[XrefEntry]:
    text = path.read_text(encoding="utf-8", errors="replace")
    return list(parse_text(text, xref_file if xref_file is not None else str(path)))


def parse_files(paths: Iterable[Path]) -> list[XrefEntry]:
    entries: list[XrefEntry] = []
    for path in paths:
        entries.extend(parse_file(path))
    return entries


_DB_TABLE_FIELD_RE = re.compile(
    r"^(?:\[?(?:DATA-MEMBER|INHERITED-DATA-MEMBER)]?\s+)?"
    r"(?P<table>[\w.]+)"
    r"(?:\s+(?P<field>[A-Za-z_][\w-]*))?"
)

_NON_TABLE_PREFIXES = frozenset(
    {
        "PUBLIC-PROPERTY",
        "PACKAGE-PROTECTED-PROPERTY",
        "PACKAGE-PRIVATE-PROPERTY",
        "PROTECTED-PROPERTY",
        "SHARED",
        "PUBLIC-DATA-MEMBER",
        "PACKAGE-PROTECTED-DATA-MEMBER",
        "PACKAGE-PRIVATE-DATA-MEMBER",
        "INHERITED-DATA-MEMBER",
    }
)


def extract_table_field(entry: XrefEntry) -> tuple[str | None, str | None]:
    """Best-effort extraction of (table, field) from a table-reference entry.

    Handles ACCESS / UPDATE / CREATE / DELETE / REFERENCE / SEARCH / SORT-ACCESS
    entries, e.g. "sports2020.Order OrderNum" -> ("sports2020.Order", "OrderNum").
    Returns (None, None) when the detail does not look like a table reference
    (for example class property access such as "PUBLIC-PROPERTY foo:Bar").
    """
    return _table_field_from_detail(entry.detail)


# The same "table field" details recur across many files; memoize the parsing.
@lru_cache(maxsize=65536)
def _table_field_from_detail(detail: str) -> tuple[str | None, str | None]:
    if not detail or ":" in detail.split(" ", 1)[0]:
        return None, None
    first_token = detail.split(",", 1)[0].split(" ", 1)[0]
    if first_token in _NON_TABLE_PREFIXES:
        return None, None
    match = _DB_TABLE_FIELD_RE.match(detail)
    if not match:
        return None, None
    return match.group("table"), match.group("field")


def extract_call_target(entry: XrefEntry) -> str | None:
    """Best-effort extraction of the called program/method for RUN/INVOKE/NEW."""
    if entry.xref_type not in CALL_TYPES:
        return None
    return entry.detail.split(",", 1)[0].strip()
