import json
from pathlib import Path

import pytest

from openedge_xref_mcp.cache import IndexCache
from openedge_xref_mcp.indexer import XrefIndex
from openedge_xref_mcp.project import EncodingResolver


def _project(directory: Path, **settings) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "openedge-project.json").write_text(json.dumps(settings))


def _write_xref(path: Path, text: str, encoding: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f'./a.p ./a.p 1 COMPILE a.p\n./a.p ./a.p 2 STRING "{text}"\n'.encode(encoding))


def _string(index: XrefIndex) -> str:
    (entry,) = index.get_program_entries("./a.p", "STRING")
    return entry.detail


@pytest.mark.parametrize(
    ("charset", "expected"),
    [
        ("Windows-1252", "cp1252"),
        ("UTF-8", "utf-8"),
        ("ISO-8859-15", "iso8859-15"),
        (None, "utf-8"),
        ("no-such-charset", "utf-8"),
        ("hex", "utf-8"),  # a Python codec, but not a text encoding
        (1252, "utf-8"),
    ],
)
def test_charset(tmp_path: Path, charset, expected: str):
    _project(tmp_path, charset=charset)
    assert EncodingResolver().encoding_for(str(tmp_path / "a.xref")) == expected


def test_unreadable_project_file_means_utf8(tmp_path: Path):
    (tmp_path / "openedge-project.json").write_text("{ not json")
    assert EncodingResolver().encoding_for(str(tmp_path / "a.xref")) == "utf-8"


def test_nearest_project_wins(tmp_path: Path):
    _project(tmp_path, charset="Windows-1252")
    _project(tmp_path / "sub", charset="ISO-8859-15")
    resolver = EncodingResolver()
    assert resolver.encoding_for(str(tmp_path / "x" / "y" / "a.xref")) == "cp1252"
    assert resolver.encoding_for(str(tmp_path / "sub" / "y" / "a.xref")) == "iso8859-15"


def test_index_uses_the_charset_of_a_project_above_the_root(tmp_path: Path):
    _project(tmp_path, charset="Windows-1252")
    root = tmp_path / ".builder" / ".pct0"
    # U+2026 is byte 0x85 in Windows-1252
    _write_xref(root / "a.xref", "één € …", "cp1252")
    index = XrefIndex.build(root)
    assert _string(index) == '"één € …"'

    _write_xref(root / "a.xref", "gewijzigd: ë", "cp1252")
    index.refresh_paths([root / "a.xref"])
    assert _string(index) == '"gewijzigd: ë"'


def test_changed_charset_reparses_files_also_from_cache(tmp_path: Path):
    _project(tmp_path, charset="UTF-8")
    root = tmp_path / "xref"
    _write_xref(root / "a.xref", "één", "cp1252")
    store = IndexCache(tmp_path / "cache")
    index = XrefIndex(root)
    store.populate(index)
    store.save(index)
    assert "\ufffd" in _string(index)

    _project(tmp_path, charset="Windows-1252")
    assert index.refresh()["changed"] == 1
    assert _string(index) == '"één"'

    restarted = XrefIndex(root)
    stats = store.populate(restarted)
    assert (stats["from_cache"], stats["changed"]) == (1, 1)
    assert _string(restarted) == '"één"'
