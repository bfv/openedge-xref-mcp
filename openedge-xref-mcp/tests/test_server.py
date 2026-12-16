import json
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from openedge_xref_mcp.server import config_from_args, create_server
from openedge_xref_mcp.service import ServiceConfig

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@asynccontextmanager
async def _client(config: ServiceConfig):
    async with create_connected_server_and_client_session(create_server(config)) as client:
        yield client


async def _call(client, tool: str, **arguments):
    result = await client.call_tool(tool, arguments)
    if result.isError:
        raise RuntimeError(result.content[0].text)
    if result.structuredContent is not None:
        return result.structuredContent
    return json.loads(result.content[0].text)


def _config(root: Path, **kwargs) -> ServiceConfig:
    return ServiceConfig(root=root, watch=False, cache_dir=None, **kwargs)


def test_importing_the_server_does_not_scan_anything(monkeypatch):
    import importlib

    import openedge_xref_mcp.indexer as indexer
    import openedge_xref_mcp.server as server

    monkeypatch.setattr(indexer, "_scan_xref_files", lambda root: pytest.fail("scanned on import"))
    importlib.reload(server)


def test_tools_publish_an_output_schema():
    async def run():
        async with _client(_config(FIXTURES_DIR)) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        schema = tools["find_table_usage"].outputSchema
        assert set(schema["properties"]) == {"total", "truncated", "results"}

    anyio.run(run)


def test_queries_limits_and_relative_paths():
    async def run():
        async with _client(_config(FIXTURES_DIR)) as client:
            search = await _call(client, "search_xref", query="OrderNum", limit=1)
            usage = await _call(client, "find_table_usage", table="Order", limit=2)
            status = await _call(client, "get_index_status")
        assert search["truncated"] is True
        assert len(search["results"]) == 1
        assert usage["total"] == 3
        assert usage["truncated"] is True
        assert len(usage["results"]) == 2
        # paths are reported relative to the root, never as absolute local paths
        assert usage["results"][0]["xref_file"] == "OrderService.cls.xref"
        assert status["ready"] is True
        assert status["xref_files"] == 1

    anyio.run(run)


def test_find_callers_limits_and_totals(tmp_path: Path):
    for name in ("a", "b", "c"):
        (tmp_path / f"{name}.xref").write_text(
            f"./{name}.p ./{name}.p 1 COMPILE {name}.p\n"
            f"./{name}.p ./mail.i 7 RUN sendMail\n"
            f"./{name}.p ./{name}.p 9 RUN sendMail\n"
        )

    async def run():
        async with _client(_config(tmp_path)) as client:
            return await _call(
                client, "find_callers", target="sendMail", limit=1, programs_per_location=2
            )

    assert anyio.run(run) == {
        "total_locations": 4,
        "total_programs": 3,
        "truncated": True,
        "results": [
            {
                "file_name": "./mail.i",
                "line_number": 7,
                "xref_type": "RUN",
                "program_count": 3,
                "programs": ["./a.p", "./b.p"],
            }
        ],
    }


def test_set_xref_root_is_limited_to_allowed_roots(tmp_path: Path):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "a.xref").write_text("./a.p ./a.p 1 RUN b.p\n")
    outside = tmp_path / "outside"
    outside.mkdir()

    async def run():
        async with _client(_config(root)) as client:
            summary = await _call(client, "set_xref_root", path=str(root / "sub"))
            assert summary["xref_files"] == 1
            assert await _call(client, "list_programs") == {"result": ["./a.p"]}

            for forbidden in (outside, root / ".." / "outside", tmp_path):
                with pytest.raises(RuntimeError, match="not inside an allowed root"):
                    await _call(client, "set_xref_root", path=str(forbidden))

    anyio.run(run)


def test_extra_allowed_root(tmp_path: Path):
    root, other = tmp_path / "root", tmp_path / "other"
    root.mkdir()
    other.mkdir()

    async def run():
        async with _client(_config(root, allowed_roots=(root, other))) as client:
            summary = await _call(client, "set_xref_root", path=str(other))
        assert Path(summary["root"]) == other.resolve()

    anyio.run(run)


def test_oversized_files_are_skipped(tmp_path: Path):
    (tmp_path / "small.xref").write_text("./s.p ./s.p 1 RUN b.p\n")
    (tmp_path / "big.xref").write_text("./b.p ./b.p 1 RUN b.p\n" * 100)

    async def run():
        async with _client(_config(tmp_path, max_file_size=1000)) as client:
            return await _call(client, "list_programs")

    assert anyio.run(run) == {"result": ["./s.p"]}


def test_config_from_args(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OPENEDGE_XREF_ALLOWED_ROOTS", "")
    monkeypatch.setenv("OPENEDGE_XREF_WATCH", "0")
    config = config_from_args(["--root", str(tmp_path), "--no-cache", "--max-file-size", "0"])
    assert config.root == tmp_path.resolve()
    assert config.watch is False
    assert config.cache_dir is None
    assert config.allowed_roots == ()
    assert config.max_file_size is None

    other = tmp_path / "other"
    config = config_from_args(["--root", str(tmp_path), "--allow-root", str(other)])
    assert config.allowed_roots == (tmp_path.resolve(), other)
