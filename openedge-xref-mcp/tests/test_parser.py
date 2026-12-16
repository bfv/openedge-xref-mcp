from pathlib import Path

import pytest

from openedge_xref_mcp.models import XrefEntry
from openedge_xref_mcp.parser import (
    extract_call_target,
    extract_table_field,
    is_dynamic_target,
    parse_file,
    parse_line,
    parse_text,
)

FIXTURE = Path(__file__).parent / "fixtures" / "OrderService.cls.xref"


def test_parse_file_line_count():
    entries = parse_file(FIXTURE)
    assert len(entries) == 9


def test_parse_basic_fields():
    entries = parse_file(FIXTURE)
    compile_entry = entries[0]
    assert compile_entry.source_name == "./src/app/service/OrderService.cls"
    assert compile_entry.line_number == 1
    assert compile_entry.xref_type == "COMPILE"
    assert compile_entry.detail == "app/service/OrderService.cls"


def test_extract_table_field():
    entries = parse_file(FIXTURE)
    access_entries = [e for e in entries if e.xref_type == "ACCESS"]
    table, field = extract_table_field(access_entries[0])
    assert table == "sports2020.Order"
    assert field == "OrderNum"


def test_extract_table_field_ignores_property_access():
    entries = parse_file(FIXTURE)
    property_entry = next(e for e in entries if "PUBLIC-PROPERTY" in e.detail)
    table, field = extract_table_field(property_entry)
    assert table is None
    assert field is None


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        # hyphens and other special characters are part of the name
        ("ACCESS sports2000.Order-Line Line-num", ("sports2000.Order-Line", "Line-num")),
        ("CREATE sports2000.Order-Line", ("sports2000.Order-Line", None)),
        ("UPDATE my-db.a#b$c%d&e_f x#y", ("my-db.a#b$c%d&e_f", "x#y")),
        # SEARCH names an index, not a field
        ("SEARCH sports2020.Order OrderNum WHOLE-INDEX", ("sports2020.Order", None)),
        ("SORT-ACCESS sports2020.Order OrderNum", ("sports2020.Order", "OrderNum")),
        # temp-tables
        ("REFERENCE ttdef TEMPTABLE", ("ttdef", None)),
        ("ACCESS ttdef id TEMPTABLE", ("ttdef", "id")),
        ("ACCESS DATA-MEMBER a.b.C:tt-x id TEMPTABLE", ("a.b.C:tt-x", "id")),
        ("CREATE DATA-MEMBER a.b.C:tt TEMPTABLE", ("a.b.C:tt", None)),
        ("SEARCH DATA-MEMBER a.b.C:tt default TEMPTABLE WHOLE-INDEX", ("a.b.C:tt", None)),
        # not tables
        ("ACCESS DATA-MEMBER a.b.C:someVariable", (None, None)),
        ("ACCESS INHERITED-PROPERTY a.b.C:Instance", (None, None)),
        ("ACCESS SHARED someVariable", (None, None)),
        ("ACCESS sports2000.NextCustNum SEQUENCE", (None, None)),
        ("UPDATE sports2000.NextCustNum SEQUENCE", (None, None)),
        ("ACCESS", (None, None)),
    ],
)
def test_extract_table_field_variants(reference: str, expected: tuple[str | None, str | None]):
    entry = parse_line(f"./a.p ./a.p 1 {reference}", "x.xref")
    assert entry is not None
    assert extract_table_field(entry) == expected


def test_implicit_invoke_has_no_line_number():
    line = "./a.cls ./a.cls IMPLICIT INVOKE pkg.Base:Base"
    entry = XrefEntry("./a.cls", "./a.cls", 0, "INVOKE", "pkg.Base:Base", "x.xref", "./a.cls")
    assert parse_line(line, "x.xref") == entry
    assert list(parse_text(line, "x.xref")) == [entry]


@pytest.mark.parametrize(
    ("names", "source", "file"),
    [
        ('"C:/my src/a.p" "C:/my src/b.i"', "C:/my src/a.p", "C:/my src/b.i"),
        ('./a.p "C:/my src/b.i"', "./a.p", "C:/my src/b.i"),
        ('"./a.p" "./b.i"', "./a.p", "./b.i"),
        ('./a.p "./b.i"', "./a.p", "./b.i"),
    ],
)
def test_quoted_names(names: str, source: str, file: str):
    line = f"{names} 3 RUN c.p"
    entry = XrefEntry(source, file, 3, "RUN", "c.p", "x.xref", source)
    assert parse_line(line, "x.xref") == entry
    assert list(parse_text(line, "x.xref")) == [entry]


def test_extract_call_target():
    entries = parse_file(FIXTURE)
    new_entry = next(e for e in entries if e.xref_type == "NEW")
    assert extract_call_target(new_entry) == "fwebh.pas.data.ResponseData"

    invoke_entry = next(e for e in entries if e.xref_type == "INVOKE")
    assert extract_call_target(invoke_entry) == "app.service.OrderService:OrderToJson"


@pytest.mark.parametrize(
    ("detail", "expected", "dynamic"),
    [
        ("lib/b.p", "lib/b.p", False),
        ("lib/b.p PERSISTENT", "lib/b.p", False),
        ('"my lib/b.p" PERSISTENT', "my lib/b.p", False),
        ("internalProc", "internalProc", False),
        ("valueChanged", "valueChanged", False),
        ("VALUE(lcProgram)", "VALUE(lcProgram)", True),
        ('"VALUE(lcProgram) ("', "VALUE(lcProgram)", True),
        ('"VALUE(Tab.ProgramName) " PERSISTENT', "VALUE(Tab.ProgramName)", True),
        ('"VALUE(pb + REPLACE(lcName, -, )) "', "VALUE(pb + REPLACE(lcName, -, ))", True),
    ],
)
def test_run_target(detail: str, expected: str, dynamic: bool):
    entry = parse_line(f"./a.p ./a.p 1 RUN {detail}", "x.xref")
    assert entry is not None
    target = extract_call_target(entry)
    assert target == expected
    assert is_dynamic_target(target) is dynamic


def test_entries_belong_to_the_compiled_program():
    text = """\
./a.p ./a.p 1 COMPILE a.p
./a.p ./one.i 3 INCLUDE two.i
./one.i ./two.i 5 RUN x.p
./b.p ./b.p 1 COMPILE b.p
./one.i ./two.i 5 RUN x.p
"""
    entries = list(parse_text(text, "x.xref"))
    assert [e.program for e in entries] == ["./a.p", "./a.p", "./a.p", "./b.p", "./b.p"]
    assert entries[2][:3] == ("./one.i", "./two.i", 5)


def test_include_detected():
    entries = parse_file(FIXTURE)
    include_entry = next(e for e in entries if e.xref_type == "INCLUDE")
    assert include_entry.is_include
    assert include_entry.detail == "app/service/common.i"


def _parse_with_regex(line: str):
    from openedge_xref_mcp.parser import _parse_line_regex

    return _parse_line_regex(line, "x.xref")


def test_fast_path_matches_regex_parser():
    lines = [
        "./a.p ./a.p 12 ACCESS sports2020.Order OrderNum",
        "./a.p ./a.p 1 BLOCK-LEVEL ON ERROR UNDO, THROW",
        './a.p  ./a.p\t7   STRING   "two  spaces"   Format 8 Left Translatable  ',
        "./a.p ./a.p 3 COMPILE",
        './a.p ./a.p 4 STRING"glued" Format',
        "./a.p ./a.p x12 ACCESS no-line-number",
        "only three tokens",
        "   ",
    ]
    for line in lines:
        assert parse_line(line, "x.xref") == _parse_with_regex(line), line
