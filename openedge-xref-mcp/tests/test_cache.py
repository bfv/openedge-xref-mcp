import json
import os
from pathlib import Path

from openedge_xref_mcp import cache
from openedge_xref_mcp.cache import IndexCache, cache_path
from openedge_xref_mcp.indexer import XrefIndex


def _write(path: Path, source_name: str, *lines: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(f"{source_name} {source_name} {line}\n" for line in lines)
    path.write_text(f"{source_name} {source_name} 1 COMPILE {source_name}\n{body}")


def _bump_mtime(path: Path) -> None:
    mtime = path.stat().st_mtime + 5
    os.utime(path, (mtime, mtime))


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "xref"
    _write(root / "a.xref", "./a.p", "10 RUN b.p", "11 ACCESS sports2020.Order OrderNum")
    _write(root / "sub" / "b.xref", "./b.p", "12 INCLUDE b.i", '13 STRING "two  spaces" Format')
    return root


def _query_state(index: XrefIndex) -> dict:
    return {
        "programs": index.programs(),
        "entries": {p: index.get_program_entries(p) for p in index.programs()},
        "callers": index.find_callers("b.p"),
        "includes": index.get_includes("./b.p"),
        "tables": index.find_table_usage("Order", "ordernum"),
        "search": index.search("two  spaces"),
    }


def test_save_and_load_roundtrip(tmp_path: Path):
    root = _project(tmp_path)
    index = XrefIndex.build(root)
    target = tmp_path / "cache" / "c.json"

    cache.save(target, root, index.snapshot()[1])
    loaded = cache.load(target, root)

    assert loaded is not None
    assert loaded == index.snapshot()[1]
    assert not list(target.parent.glob("*.tmp"))


def test_populate_from_cache_gives_same_index_without_reading_files(tmp_path: Path, monkeypatch):
    root = _project(tmp_path)
    store = IndexCache(tmp_path / "cache")
    first = XrefIndex(root)
    assert store.populate(first)["from_cache"] == 0
    assert not store.path_for(root).exists()  # populate itself does not write
    store.save(first)
    assert store.path_for(root).exists()

    def no_reads(key):
        raise AssertionError(f"unchanged file was read: {key}")

    monkeypatch.setattr("openedge_xref_mcp.indexer._read_text", no_reads)
    second = XrefIndex(root)
    stats = IndexCache(tmp_path / "cache").populate(second)

    assert stats == {"added": 0, "changed": 0, "removed": 0, "unchanged": 2, "from_cache": 2}
    assert _query_state(second) == _query_state(first)


def test_populate_reparses_changed_and_drops_deleted_files(tmp_path: Path):
    root = _project(tmp_path)
    store = IndexCache(tmp_path / "cache")
    first = XrefIndex(root)
    store.populate(first)
    store.save(first)

    _write(root / "a.xref", "./a.p", "10 RUN c.p")
    _bump_mtime(root / "a.xref")
    (root / "sub" / "b.xref").unlink()
    _write(root / "new.xref", "./new.p", "10 RUN b.p")

    store = IndexCache(tmp_path / "cache")
    index = XrefIndex(root)
    stats = store.populate(index)
    store.save(index)

    assert stats == {"added": 1, "changed": 1, "removed": 1, "unchanged": 0, "from_cache": 2}
    assert index.programs() == ["./a.p", "./new.p"]
    assert index.find_callers("b.p") == ["./new.p"]
    assert index.find_callees("./a.p") == ["c.p"]
    # and the cache was rewritten with the new state
    assert sorted(cache.load(cache_path(tmp_path / "cache", root), root)) == sorted(
        str(p) for p in (root / "a.xref", root / "new.xref")
    )


def test_unusable_cache_is_ignored(tmp_path: Path):
    root = _project(tmp_path)
    target = cache_path(tmp_path / "cache", root)
    target.parent.mkdir(parents=True)

    for content in ["not json", "[]", json.dumps({"header": {"format": -1}, "files": {}})]:
        target.write_text(content)
        assert cache.load(target, root) is None

    index = XrefIndex(root)
    assert IndexCache(tmp_path / "cache").populate(index)["from_cache"] == 0
    assert index.programs() == ["./a.p", "./b.p"]


def test_cache_for_another_root_or_with_foreign_paths_is_ignored(tmp_path: Path):
    root = _project(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    target = tmp_path / "c.json"
    cache.save(target, root, XrefIndex.build(root).snapshot()[1])

    assert cache.load(target, other) is None

    data = json.loads(target.read_text())
    data["files"][str(tmp_path / "elsewhere.xref")] = next(iter(data["files"].values()))
    target.write_text(json.dumps(data))
    assert cache.load(target, root) is None


def test_schedule_save_writes_on_flush_and_skips_unchanged(tmp_path: Path):
    root = _project(tmp_path)
    store = IndexCache(tmp_path / "cache", save_delay=60)
    index = XrefIndex(root)
    store.populate(index)
    store.save(index)
    target = store.path_for(root)

    _write(root / "a.xref", "./a.p", "10 RUN z.p")
    _bump_mtime(root / "a.xref")
    index.refresh()
    store.schedule_save(index)
    assert "z.p" not in target.read_text()  # debounced, not written yet

    store.flush()
    assert "z.p" in target.read_text()

    written = target.stat().st_mtime_ns
    store.schedule_save(index)
    store.flush()  # nothing changed since the last write
    assert target.stat().st_mtime_ns == written
