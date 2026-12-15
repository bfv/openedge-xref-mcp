"""MCP server exposing OpenEdge ABL XREF cross-reference information."""

from __future__ import annotations

import argparse
import gc
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

import anyio.to_thread
from mcp.server.fastmcp import FastMCP

from .cache import IndexCache, default_cache_dir
from .indexer import XrefIndex
from .models import XrefEntry
from .watcher import XrefWatcher

logger = logging.getLogger(__name__)

mcp = FastMCP("openedge-xref-mcp")

_ROOT_ENV_VAR = "OPENEDGE_XREF_ROOT"
_WATCH_ENV_VAR = "OPENEDGE_XREF_WATCH"
_CACHE_ENV_VAR = "OPENEDGE_XREF_CACHE"
_CACHE_DIR_ENV_VAR = "OPENEDGE_XREF_CACHE_DIR"

DEFAULT_LIMIT = 500
MAX_LIMIT = 5000

T = TypeVar("T")


@dataclass
class _State:
    root: Path
    index: XrefIndex
    watch: bool = False
    watcher: XrefWatcher | None = None
    cache: IndexCache | None = None
    # set once the initial index build has finished (successfully or not)
    ready: threading.Event = field(default_factory=threading.Event)
    build_error: str | None = None
    # serializes root switches and watcher start/stop
    lifecycle_lock: threading.Lock = field(default_factory=threading.Lock)


# Nothing is scanned at import time: main() decides the root and builds the index.
_state = _State(root=Path.cwd(), index=XrefIndex(Path.cwd()))


# ---------------------------------------------------------------------- helpers


async def _in_thread(fn: Callable[..., T], *args: Any) -> T:
    """Run blocking work off the event loop, so the server stays responsive."""
    return await anyio.to_thread.run_sync(fn, *args)


async def _ready_index() -> XrefIndex:
    if not _state.ready.is_set():
        await _in_thread(_state.ready.wait)
    return _state.index


def _clamp_limit(limit: int) -> int:
    return max(1, min(limit, MAX_LIMIT))


def _entry_to_dict(entry: XrefEntry) -> dict[str, Any]:
    return {
        "source_name": entry.source_name,
        "file_name": entry.file_name,
        "line_number": entry.line_number,
        "xref_type": entry.xref_type,
        "detail": entry.detail,
        "xref_file": entry.xref_file,
    }


def _page(entries: list[XrefEntry], limit: int) -> dict[str, Any]:
    limit = _clamp_limit(limit)
    return {
        "total": len(entries),
        "truncated": len(entries) > limit,
        "results": [_entry_to_dict(e) for e in entries[:limit]],
    }


def _summary(index: XrefIndex) -> dict[str, Any]:
    return {
        "root": str(index.root),
        "xref_files": index.file_count,
        "programs": index.program_count,
        "entries": index.entry_count,
    }


def _populate(index: XrefIndex) -> None:
    """Fill an empty index: from the on-disk cache plus a refresh, or a full scan."""
    if _state.cache:
        _state.cache.populate(index)
    else:
        index.refresh()
    # The index is long-lived: keep later garbage collections from walking it.
    gc.collect()
    gc.freeze()


def _after_refresh(index: XrefIndex, stats: dict[str, int]) -> None:
    if _state.cache and (stats["added"] or stats["changed"] or stats["removed"]):
        _state.cache.schedule_save(index)


def _refresh_from_watcher(paths: set[str] | None) -> None:
    _state.ready.wait()
    index = _state.index
    # paths outside the current root (after set_xref_root) are ignored
    stats = index.refresh() if paths is None else index.refresh_paths(paths)
    _after_refresh(index, stats)


def _start_watcher_locked() -> None:
    _state.watcher = XrefWatcher(_state.root, _refresh_from_watcher)
    _state.watcher.start()


def _stop_watcher_locked() -> None:
    if _state.watcher:
        _state.watcher.stop()
        _state.watcher = None


def _initial_build(index: XrefIndex) -> None:
    try:
        _populate(index)
        logger.info("Indexed %d .xref files below %s", index.file_count, index.root)
    except Exception as exc:  # keep serving; report through get_index_status
        logger.exception("Building the XREF index failed")
        _state.build_error = f"{type(exc).__name__}: {exc}"
    finally:
        _state.ready.set()
    if _state.cache and _state.build_error is None:
        _state.cache.save(index)  # after ready: queries need not wait for the write


def _switch_root(root: Path) -> dict[str, Any]:
    # Build the new index completely before swapping: queries keep using the
    # old index meanwhile instead of waiting for (or seeing) a half-built one.
    new_index = XrefIndex(root)
    _populate(new_index)
    with _state.lifecycle_lock:
        _stop_watcher_locked()
        _state.root = root
        _state.index = new_index
        _state.build_error = None
        if _state.watch:
            _start_watcher_locked()
    if _state.cache:
        _state.cache.schedule_save(new_index, delay=0)
    return _summary(new_index)


# ------------------------------------------------------------------------ tools


@mcp.tool()
async def set_xref_root(path: str) -> dict[str, Any]:
    """Set the root directory to scan for .xref files and rebuild the index."""
    root = Path(path).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Not a directory: {root}")
    await _ready_index()
    return await _in_thread(_switch_root, root)


@mcp.tool()
async def refresh_index() -> dict[str, Any]:
    """Re-scan the current root directory, reparsing only new/changed/removed .xref files."""
    index = await _ready_index()
    stats = await _in_thread(index.refresh)
    _after_refresh(index, stats)
    return {**_summary(index), **stats}


@mcp.tool()
async def get_index_status() -> dict[str, Any]:
    """Return the current root directory, index size and whether indexing has finished."""
    status = {**_summary(_state.index), "ready": _state.ready.is_set()}
    if _state.cache:
        status["cache_file"] = str(_state.cache.path_for(_state.index.root))
    if _state.build_error:
        status["error"] = _state.build_error
    return status


@mcp.tool()
async def list_programs() -> list[str]:
    """List all source programs/classes found in the indexed .xref files."""
    index = await _ready_index()
    return await _in_thread(index.programs)


@mcp.tool()
async def get_program_xref(
    program: str, xref_type: str | None = None, limit: int = DEFAULT_LIMIT
) -> dict[str, Any]:
    """Return the XREF entries recorded for a given source program or class.

    Optionally filter by xref-type (e.g. ACCESS, INVOKE, METHOD, INCLUDE).
    Returns at most `limit` results; `total` and `truncated` tell whether there are more.
    """
    index = await _ready_index()
    entries = await _in_thread(index.get_program_entries, program, xref_type)
    return _page(entries, limit)


@mcp.tool()
async def find_table_usage(
    table: str, field: str | None = None, limit: int = DEFAULT_LIMIT
) -> dict[str, Any]:
    """Find every program/class that references a database table (optionally a specific field).

    Returns at most `limit` results; `total` and `truncated` tell whether there are more.
    """
    index = await _ready_index()
    entries = await _in_thread(index.find_table_usage, table, field)
    return _page(entries, limit)


@mcp.tool()
async def find_callers(target: str) -> list[str]:
    """List programs/classes that RUN, NEW, or INVOKE the given procedure, class, or method."""
    index = await _ready_index()
    return await _in_thread(index.find_callers, target)


@mcp.tool()
async def find_callees(program: str) -> list[str]:
    """List procedures, classes, or methods that the given program RUNs, NEWs, or INVOKEs."""
    index = await _ready_index()
    return await _in_thread(index.find_callees, program)


@mcp.tool()
async def list_includes(program: str) -> list[str]:
    """List include files ({...}) used by the given program or class."""
    index = await _ready_index()
    return await _in_thread(index.get_includes, program)


@mcp.tool()
async def search_xref(query: str, xref_type: str | None = None, limit: int = 100) -> dict[str, Any]:
    """Free-text search across all XREF entries (source name and detail), case-insensitive.

    Returns at most `limit` results; `truncated` tells whether there are more.
    """
    index = await _ready_index()
    limit = _clamp_limit(limit)
    # one extra result tells us whether the output is truncated, without a full scan
    results = await _in_thread(index.search, query, xref_type, limit + 1)
    return {
        "truncated": len(results) > limit,
        "results": [_entry_to_dict(e) for e in results[:limit]],
    }


# -------------------------------------------------------------------------- cli


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        default=os.environ.get(_ROOT_ENV_VAR, "."),
        help="Directory to scan for .xref files (default: current directory)",
    )
    parser.add_argument(
        "--watch",
        action=argparse.BooleanOptionalAction,
        default=os.environ.get(_WATCH_ENV_VAR, "true").lower() != "false",
        help="Watch for .xref changes and refresh automatically (default: enabled)",
    )
    parser.add_argument(
        "--cache",
        action=argparse.BooleanOptionalAction,
        default=os.environ.get(_CACHE_ENV_VAR, "true").lower() != "false",
        help="Keep parsed .xref files in an on-disk cache for fast restarts (default: enabled)",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=os.environ.get(_CACHE_DIR_ENV_VAR) or default_cache_dir(),
        help=f"Directory for the on-disk cache (default: {default_cache_dir()})",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    root = Path(args.root).expanduser().resolve()
    with _state.lifecycle_lock:
        _state.root = root
        _state.index = XrefIndex(root)
        _state.watch = args.watch
        _state.cache = IndexCache(Path(args.cache_dir).expanduser()) if args.cache else None
        # Start watching before the first scan so no change is missed; the
        # watcher callback waits until the initial build is done.
        if args.watch:
            _start_watcher_locked()
    # Build in the background so the MCP handshake is not delayed by a large tree.
    threading.Thread(target=_initial_build, args=(_state.index,), name="xref-index-build", daemon=True).start()
    try:
        mcp.run()
    finally:
        with _state.lifecycle_lock:
            _stop_watcher_locked()
        if _state.cache:
            _state.cache.flush()


if __name__ == "__main__":
    main()
