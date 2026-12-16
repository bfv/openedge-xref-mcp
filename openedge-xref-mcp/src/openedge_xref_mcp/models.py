"""Data models for parsed OpenEdge XREF entries."""

from __future__ import annotations

from typing import NamedTuple

CALL_TYPES = frozenset({"RUN", "INVOKE", "NEW"})
DECLARATION_TYPES = frozenset(
    {
        "METHOD",
        "CONSTRUCTOR",
        "PROCEDURE",
        "PRIVATE-PROCEDURE",
        "FUNCTION",
        "PRIVATE-FUNCTION",
    }
)
TYPE_DECLARATION_TYPES = frozenset({"CLASS", "INTERFACE"})
TABLE_REFERENCE_TYPES = frozenset(
    {"ACCESS", "UPDATE", "CREATE", "DELETE", "REFERENCE", "SEARCH", "SORT-ACCESS"}
)


class XrefEntry(NamedTuple):
    """A single line of a COMPILE ... XREF output file.

    Format (whitespace separated, see COMPILE statement docs):
        source-name file-name line-number xref-type xref-information

    A NamedTuple rather than a frozen dataclass: an index holds millions of
    these, and tuple construction is about three times faster.
    """

    source_name: str
    file_name: str
    line_number: int
    """0 for an implicit invoke, which has no line number in the .xref file."""
    xref_type: str
    detail: str
    xref_file: str
    """Path of the .xref file this entry was parsed from."""
    program: str
    """The compiled program or class (the source of the COMPILE entry).

    Differs from source_name for references in nested include files: there
    source_name is the including file, which may be an include file itself.
    """

    @property
    def is_include(self) -> bool:
        return self.xref_type == "INCLUDE"

    @property
    def is_call(self) -> bool:
        return self.xref_type in CALL_TYPES

    @property
    def is_table_reference(self) -> bool:
        return self.xref_type in TABLE_REFERENCE_TYPES
