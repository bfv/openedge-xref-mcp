import gzip
import json
import time
from pathlib import Path

import anyio
import pytest
from test_server import _call, _client

from openedge_xref_mcp.exchange import ExchangeError, read_export, write_export
from openedge_xref_mcp.indexer import XrefIndex
from openedge_xref_mcp.service import RootNotAllowedError, ServiceConfig, XrefService


def _project(directory: Path) -> Path:
    """An OpenEdge project with a build directory; returns the latter."""
    root = directory / ".builder" / ".pct0"
    (root / "sub").mkdir(parents=True)
    (directory / "openedge-project.json").write_text('{"charset": "iso8859-1"}')
    (root / "a.xref").write_text(
        "./a.p ./a.p 1 COMPILE a.p\n"
        "./a.p ./a.i 10 RUN b.p\n"
        "./a.p ./a.p 11 ACCESS sports2020.Order OrderNum\n"
        './a.p ./a.p 12 STRING "café" 4 NONE TRANSLATABLE\n',
        encoding="iso8859-1",
    )
    (root / "sub" / "b.xref").write_text("./b.p ./b.p 1 COMPILE b.p\n")
    return root


def _service(root: Path, **kwargs) -> XrefService:
    kwargs.setdefault("watch", False)
    service = XrefService(ServiceConfig(root=root, **kwargs))
    service.start()
    service.wait_ready(10)
    return service


def _relative_rows(index: XrefIndex) -> list[tuple]:
    return [
        entry._replace(xref_file=Path(entry.xref_file).relative_to(index.root).as_posix())
        for program in index.programs()
        for entry in index.get_program_entries(program)
    ]


@pytest.mark.parametrize("name", ["out.json", "out.json.gz"])
def test_export_and_import_on_another_machine(tmp_path: Path, name: str):
    source = _service(_project(tmp_path / "source"))
    result = source.export_index(name)
    exported = tmp_path / "source" / name
    assert Path(result["path"]) == exported.resolve()
    assert result["xref_files"] == 2
    assert result["entries"] == 5
    assert str(tmp_path.name) not in json.dumps(
        json.loads(
            gzip.decompress(exported.read_bytes()) if name.endswith("gz") else exported.read_bytes()
        )
    )

    target_dir = tmp_path / "target"
    target_dir.mkdir()
    exported.rename(target_dir / name)
    target = _service(target_dir)
    assert target.index.file_count == 0  # not a default name, so not loaded by itself

    imported = target.import_index(name)

    assert imported["programs"] == 2
    assert _relative_rows(target.index) == _relative_rows(source.index)
    assert target.index.search("café")
    assert target.index.find_callers("b.p")
    assert target.index.resolve_program("B.P") == "./b.p"
    assert target.index.resolve_target("./b.p").targets == ["b.p"]
    assert target.status()["exported_at"] == imported["exported_at"]


@pytest.mark.parametrize("name", [".openedge-xref.json", ".openedge-xref.json.gz"])
@pytest.mark.parametrize("watch", [True, False])
def test_default_file_is_loaded_when_the_build_directory_is_missing(
    tmp_path: Path, name: str, watch: bool
):
    _service(_project(tmp_path / "source")).export_index(name)
    target_dir = tmp_path / "target"
    target_dir.mkdir()
    (target_dir / "openedge-project.json").write_text("{}")
    (tmp_path / "source" / name).rename(target_dir / name)

    # same configuration as on the source machine: the root does not exist here
    service = _service(target_dir / ".builder" / ".pct0", watch=watch, cache_dir=tmp_path / "cache")
    try:
        assert service.index.programs() == ["./a.p", "./b.p"]
        status = service.status()
        assert status["imported_from"] == str((target_dir / name).resolve())
        assert status["cache_file"] is None
        assert status["error"] is None
    finally:
        service.stop()


def test_xref_files_take_precedence_over_the_default_file(tmp_path: Path):
    root = _project(tmp_path)
    _service(root).export_index()
    (root / "a.xref").unlink()

    service = _service(root)

    assert service.index.programs() == ["./b.p"]
    assert service.status()["imported_from"] is None


def test_damaged_default_file_is_reported(tmp_path: Path):
    (tmp_path / ".openedge-xref.json").write_text("{")
    assert "damaged" in _service(tmp_path).status()["error"]


def test_refresh_rereads_the_export(tmp_path: Path):
    root = _project(tmp_path)
    live = _service(root)
    live.export_index()
    service = _service(root)
    service.import_index()
    assert service.refresh()["unchanged"] == 2

    (root / "a.xref").write_text("./a.p ./a.p 1 COMPILE a.p\n")
    (root / "sub" / "b.xref").unlink()
    (root / "c.xref").write_text("./c.p ./c.p 1 COMPILE c.p\n")
    live.refresh()
    live.export_index()

    result = service.refresh()
    assert (result["added"], result["changed"], result["removed"]) == (1, 1, 1)
    assert service.index.programs() == ["./a.p", "./c.p"]
    assert service.index.find_callers("b.p") == []

    (tmp_path / ".openedge-xref.json").write_text("{")
    with pytest.raises(ExchangeError):
        service.refresh()
    assert service.index.programs() == ["./a.p", "./c.p"]


def test_import_is_not_affected_by_xref_files_until_set_root(tmp_path: Path):
    root = _project(tmp_path)
    service = _service(root, watch=True)
    try:
        service.export_index()
        service.import_index()
        (root / "c.xref").write_text("./c.p ./c.p 1 COMPILE c.p\n")
        time.sleep(0.6)  # longer than the debounce of the watcher
        assert service.index.programs() == ["./a.p", "./b.p"]

        service.switch_root(str(root))
        assert service.index.programs() == ["./a.p", "./b.p", "./c.p"]
        assert service.status()["imported_from"] is None
    finally:
        service.stop()


def test_exclude_types(tmp_path: Path):
    service = _service(_project(tmp_path))
    assert service.export_index(exclude_types=["string"])["entries"] == 4
    assert "café" not in json.dumps(
        json.loads((tmp_path / ".openedge-xref.json").read_bytes()), ensure_ascii=False
    )


def test_export_never_overwrites_other_files(tmp_path: Path):
    service = _service(_project(tmp_path))
    before = (tmp_path / "openedge-project.json").read_text()
    with pytest.raises(ExchangeError, match="not overwriting"):
        service.export_index("openedge-project.json")
    assert (tmp_path / "openedge-project.json").read_text() == before

    service.export_index("out.json")
    service.export_index("out.json")  # an earlier export may be replaced
    assert not list(tmp_path.glob("*.tmp"))


def test_paths_are_limited(tmp_path: Path):
    service = _service(_project(tmp_path / "project"))
    for path in ("../out.json", str(tmp_path / "out.json")):
        with pytest.raises(RootNotAllowedError):
            service.export_index(path)
        with pytest.raises(RootNotAllowedError):
            service.import_index(path)
    with pytest.raises(ExchangeError, match="must end in"):
        service.export_index("out.txt")
    with pytest.raises(ExchangeError, match="Cannot write"):
        service.export_index("missing/out.json")
    with pytest.raises(ExchangeError, match="Cannot read"):
        service.import_index("missing.json")


def test_empty_index_is_not_exported(tmp_path: Path):
    with pytest.raises(ExchangeError, match="Nothing to export"):
        _service(tmp_path).export_index()


def test_invalid_exports_are_rejected(tmp_path: Path):
    root = _project(tmp_path)
    path = tmp_path / "out.json"
    write_export(path, root, XrefIndex.build(root).snapshot()[1])
    good = json.loads(path.read_text())
    item = good["files"]["a.xref"]

    for change, message in (
        ({"format": "other"}, "not an XREF export"),
        ({"format_version": 99}, "format version 99"),
        ({"files": {"../a.xref": item}}, "unexpected file name"),
        ({"files": {"C:/a.xref": item}}, "unexpected file name"),
        ({"files": {"/a.xref": item}}, "unexpected file name"),
        ({"files": {"a.xref": {"names": [], "rows": [[0, 0, 1, "RUN", "b.p", 0]]}}}, "malformed"),
        ({"files": []}, "malformed"),
    ):
        path.write_text(json.dumps({**good, **change}))
        with pytest.raises(ExchangeError, match=message):
            read_export(path, root)
    path.write_bytes(gzip.compress(b"{}" * 100)[:-10])
    with pytest.raises(ExchangeError, match="damaged"):
        read_export(path, root)


def test_tools(tmp_path: Path):
    root = _project(tmp_path)

    async def run():
        config = ServiceConfig(root=root, watch=False)
        async with _client(config) as client:
            exported = await _call(client, "export_xref", path="blabla.json")
            imported = await _call(client, "import_xref", path="blabla.json")
            usage = await _call(client, "find_table_usage", table="Order")
        assert exported["xref_files"] == imported["xref_files"] == 2
        assert usage["results"][0]["xref_file"] == "a.xref"

    anyio.run(run)
