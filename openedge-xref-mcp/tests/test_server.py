from pathlib import Path

import anyio

from openedge_xref_mcp import server
from openedge_xref_mcp.indexer import XrefIndex

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _use_index(root):
    server._state.root = root
    server._state.index = XrefIndex.build(root)
    server._state.ready.set()


def test_import_does_not_build_an_index():
    # the module-level placeholder must be empty: scanning happens in main()
    assert XrefIndex(FIXTURES_DIR).file_count == 0
    assert server._state.watcher is None


def test_search_and_limits():
    _use_index(FIXTURES_DIR)

    result = anyio.run(server.search_xref, "OrderNum", None, 1)
    assert result["truncated"] is True
    assert len(result["results"]) == 1

    usage = anyio.run(server.find_table_usage, "Order", None, 2)
    assert usage["total"] == 3
    assert usage["truncated"] is True
    assert len(usage["results"]) == 2

    status = anyio.run(server.get_index_status)
    assert status["ready"] is True
    assert status["xref_files"] == 1


def test_set_xref_root_swaps_index(tmp_path):
    _use_index(FIXTURES_DIR)
    (tmp_path / "a.xref").write_text("./a.p ./a.p 1 RUN b.p\n")

    summary = anyio.run(server.set_xref_root, str(tmp_path))

    assert summary["xref_files"] == 1
    assert anyio.run(server.list_programs) == ["./a.p"]
