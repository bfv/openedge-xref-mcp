"""MCP server exposing OpenEdge ABL XREF cross-reference information."""

from __future__ import annotations

import argparse
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path, PurePath
from typing import Any, TypeVar

import anyio.to_thread
from mcp.server.fastmcp import Context, FastMCP
from typing_extensions import TypedDict  # pydantic requires it on Python < 3.12

from .cache import default_cache_dir
from .exchange import DEFAULT_EXPORT_NAME
from .indexer import DEFAULT_MAX_FILE_SIZE, CallSite, TargetMatch, XrefIndex
from .models import XrefEntry
from .service import (
    ExportResult,
    ImportResult,
    IndexStatus,
    IndexSummary,
    RefreshResult,
    ServiceConfig,
    XrefService,
)

SERVER_NAME = "openedge-xref-mcp"

_ROOT_ENV_VAR = "OPENEDGE_XREF_ROOT"
_WATCH_ENV_VAR = "OPENEDGE_XREF_WATCH"
_CACHE_ENV_VAR = "OPENEDGE_XREF_CACHE"
_CACHE_DIR_ENV_VAR = "OPENEDGE_XREF_CACHE_DIR"
_ALLOWED_ROOTS_ENV_VAR = "OPENEDGE_XREF_ALLOWED_ROOTS"
_MAX_FILE_SIZE_ENV_VAR = "OPENEDGE_XREF_MAX_FILE_SIZE"

DEFAULT_LIMIT = 500
DEFAULT_SEARCH_LIMIT = 100
DEFAULT_CALL_SITE_LIMIT = 100
DEFAULT_PROGRAMS_PER_SITE = 20
MAX_MATCHED_TARGETS = 100
MAX_LIMIT = 5000

T = TypeVar("T")


# ------------------------------------------------------------------ result types
# TypedDicts let FastMCP publish an output schema for each tool.


class XrefEntryResult(TypedDict):
    program: str
    """The compiled program or class this entry belongs to."""
    source_name: str
    file_name: str
    line_number: int
    xref_type: str
    detail: str
    xref_file: str
    """Path of the .xref file, relative to the indexed root."""


class EntryPage(TypedDict):
    total: int
    truncated: bool
    results: list[XrefEntryResult]


class ProgramEntryPage(EntryPage):
    program: str
    """The exact name of the program or class that was found."""


class ProgramNames(TypedDict):
    program: str
    """The exact name of the program or class that was found."""
    results: list[str]


class SearchPage(TypedDict):
    truncated: bool
    results: list[XrefEntryResult]


class CallSiteResult(TypedDict):
    file_name: str
    """The file that holds the call; an include file when it affects several programs."""
    line_number: int
    xref_type: str
    program_count: int
    """Number of programs compiled with this call; `programs` may list fewer."""
    programs: list[str]
    targets: list[str]
    """Which of `matched_targets` are called here."""


class CallSitePage(TypedDict):
    matched_targets: list[str]
    """The call targets that the given name stands for, at most 100."""
    total_targets: int
    note: str | None
    """Why there are no results, or which similar targets were left out."""
    total_locations: int
    total_programs: int
    truncated: bool
    """Whether locations were left out because of `limit`."""
    results: list[CallSiteResult]


# ---------------------------------------------------------------------- helpers


async def _in_thread(fn: Callable[..., T], *args: Any) -> T:
    """Run blocking work off the event loop, so the server stays responsive."""
    return await anyio.to_thread.run_sync(fn, *args)


def _service(ctx: Context) -> XrefService:
    return ctx.request_context.lifespan_context


def _clamp_limit(limit: int) -> int:
    return max(1, min(limit, MAX_LIMIT))


def _entry_result(entry: XrefEntry, root: str) -> XrefEntryResult:
    return XrefEntryResult(
        program=entry.program,
        source_name=entry.source_name,
        file_name=entry.file_name,
        line_number=entry.line_number,
        xref_type=entry.xref_type,
        detail=entry.detail,
        # relative to the root: absolute local paths are not the client's business
        xref_file=PurePath(os.path.relpath(entry.xref_file, root)).as_posix(),
    )


def _page(entries: list[XrefEntry], limit: int, root: str) -> EntryPage:
    limit = _clamp_limit(limit)
    return {
        "total": len(entries),
        "truncated": len(entries) > limit,
        "results": [_entry_result(e, root) for e in entries[:limit]],
    }


def _query_program(index: XrefIndex, name: str, query: Callable[[str], T]) -> tuple[str, T]:
    """Run a query on the program that name stands for; returns its exact name as well."""
    with index.reading():
        program = index.resolve_program(name)
        return program, query(program)


def _query_calls(index: XrefIndex, name: str) -> tuple[TargetMatch, list[CallSite]]:
    with index.reading():
        match = index.resolve_target(name)
        return match, index.find_call_sites(*match.targets)


def _call_site_page(
    match: TargetMatch, sites: list[CallSite], limit: int, programs_per_site: int
) -> CallSitePage:
    limit, programs_per_site = _clamp_limit(limit), _clamp_limit(programs_per_site)
    return {
        "matched_targets": match.targets[:MAX_MATCHED_TARGETS],
        "total_targets": len(match.targets),
        "note": match.note,
        "total_locations": len(sites),
        "total_programs": len({program for site in sites for program in site.programs}),
        "truncated": len(sites) > limit,
        "results": [
            CallSiteResult(
                file_name=site.file_name,
                line_number=site.line_number,
                xref_type=site.xref_type,
                program_count=len(site.programs),
                programs=site.programs[:programs_per_site],
                targets=site.targets,
            )
            for site in sites[:limit]
        ],
    }


# ------------------------------------------------------------------------ tools


async def set_xref_root(path: str, ctx: Context) -> IndexSummary:
    """Switch to another root directory (inside the allowed roots) and rebuild the index."""
    service = _service(ctx)
    service.check_root(path)  # fail fast, before waiting for anything
    return await _in_thread(service.switch_root, path)


async def refresh_index(ctx: Context) -> RefreshResult:
    """Re-scan the current root directory, reparsing only new/changed/removed .xref files.

    After import_xref, this reads the export file again instead.
    """
    return await _in_thread(_service(ctx).refresh)


async def get_index_status(ctx: Context) -> IndexStatus:
    """Return the current root directory, index size and whether indexing has finished."""
    return _service(ctx).status()


async def export_xref(
    ctx: Context, path: str = DEFAULT_EXPORT_NAME, exclude_types: list[str] | None = None
) -> ExportResult:
    """Export all XREF information to one file, for use on a machine without OpenEdge.

    `path` must end in .json, or in .json.gz for a much smaller, compressed file. A
    relative path starts at the OpenEdge project directory (or else the root directory).
    With the default name, a server that finds no .xref files loads the file by itself;
    any other name needs import_xref. An earlier export is overwritten, other files are not.

    `exclude_types` leaves out xref-types, e.g. ["STRING"] to keep texts from the source
    code out of a file that is shared with others.
    """
    return await _in_thread(_service(ctx).export_index, path, exclude_types or ())


async def import_xref(ctx: Context, path: str | None = None) -> ImportResult:
    """Load XREF information from a file made by export_xref, replacing the current index.

    Without `path`, the default file (.openedge-xref.json or .openedge-xref.json.gz) is
    used. A relative path starts at the OpenEdge project directory (or else the root
    directory). The import lasts until the server restarts; set_xref_root returns to
    .xref files.
    """
    return await _in_thread(_service(ctx).import_index, path)


async def list_programs(ctx: Context) -> list[str]:
    """List all compiled programs/classes found in the indexed .xref files."""
    index = await _in_thread(_service(ctx).wait_ready)
    return await _in_thread(index.programs)


async def get_program_xref(
    program: str, ctx: Context, xref_type: str | None = None, limit: int = DEFAULT_LIMIT
) -> ProgramEntryPage:
    """Return the XREF entries recorded for a given program or class.

    `program` can be a name from list_programs, the end of its path
    ("service/Order.cls", "order.p") or a class name ("app.service.Order", "Order");
    case and kind of slash do not matter. The `program` in the result is the one that
    was found. An unknown or ambiguous name is an error that lists similar or fitting
    names, so an empty result means a known program without such entries.

    This includes the references in its include files: `file_name` and `line_number`
    tell where a reference is located.
    Optionally filter by xref-type (e.g. ACCESS, INVOKE, METHOD, INCLUDE).
    Returns at most `limit` results; `total` and `truncated` tell whether there are more.
    """
    index = await _in_thread(_service(ctx).wait_ready)
    found, entries = await _in_thread(
        _query_program, index, program, lambda name: index.get_program_entries(name, xref_type)
    )
    return {"program": found, **_page(entries, limit, str(index.root))}


async def find_table_usage(
    table: str, ctx: Context, field: str | None = None, limit: int = DEFAULT_LIMIT
) -> EntryPage:
    """Find every program/class that references a table (optionally a specific field).

    `table` is a database table, with or without database name, or a temp-table
    (for a class member optionally as package.Class:table). With `field`, SEARCH
    entries are left out, because those name an index rather than a field.
    Returns at most `limit` results; `total` and `truncated` tell whether there are more.
    """
    index = await _in_thread(_service(ctx).wait_ready)
    entries = await _in_thread(index.find_table_usage, table, field)
    return _page(entries, limit, str(index.root))


async def find_callers(
    target: str,
    ctx: Context,
    limit: int = DEFAULT_CALL_SITE_LIMIT,
    programs_per_location: int = DEFAULT_PROGRAMS_PER_SITE,
) -> CallSitePage:
    """Find where the given procedure, class, or method is called (RUN, NEW, or INVOKE).

    `target` can be a procedure ("order.p", or with any part of its path), an internal
    procedure, a class ("app.Order", "Order" or its file), which includes the calls to
    its members, or a method ("app.Order:Save", or just "Save" for every class that has
    it). Case does not matter. An exact target wins over targets that end with the name.
    Check `matched_targets`: a short name can match unrelated targets. Every result
    tells in `targets` which of them it calls, and `note` names targets that were left
    out: similar names, and the same method called through an interface, base class or
    subclass. Call again with those names for a complete picture.

    Returns the locations in the source code, those affecting the most programs first.
    A call in an include file counts for every program that uses it: `program_count`
    is their number, `programs` the first `programs_per_location` of them. At most
    `limit` locations are returned; the totals always cover everything.

    An unknown name is an error that lists similar names. An empty result means that
    the name is known, but that no call to it was found, as `note` explains. That is no
    proof of disuse: RUN VALUE(...) is dynamic, so such calls are not found, and a
    method call through an interface or base class is recorded under that type.
    """
    index = await _in_thread(_service(ctx).wait_ready)
    match, sites = await _in_thread(_query_calls, index, target)
    return _call_site_page(match, sites, limit, programs_per_location)


async def find_callees(program: str, ctx: Context) -> ProgramNames:
    """List procedures, classes, or methods that the given program RUNs, NEWs, or INVOKEs.

    Dynamic calls are listed as their expression, e.g. "VALUE(lcProgram)".

    `program` is given as for get_program_xref: an exact name, the end of its path or a
    class name. The result tells which program was found; an unknown or ambiguous name
    is an error that lists similar or fitting names.
    """
    index = await _in_thread(_service(ctx).wait_ready)
    found, callees = await _in_thread(_query_program, index, program, index.find_callees)
    return {"program": found, "results": callees}


async def list_includes(program: str, ctx: Context) -> ProgramNames:
    """List include files ({...}) used by the given program or class, also nested ones.

    `program` is given as for get_program_xref: an exact name, the end of its path or a
    class name. The result tells which program was found; an unknown or ambiguous name
    is an error that lists similar or fitting names.
    """
    index = await _in_thread(_service(ctx).wait_ready)
    found, includes = await _in_thread(_query_program, index, program, index.get_includes)
    return {"program": found, "results": includes}


async def search_xref(
    query: str, ctx: Context, xref_type: str | None = None, limit: int = DEFAULT_SEARCH_LIMIT
) -> SearchPage:
    """Free-text search across all XREF entries (program, source name and detail).

    Case-insensitive.

    Returns at most `limit` results; `truncated` tells whether there are more.
    """
    index = await _in_thread(_service(ctx).wait_ready)
    limit = _clamp_limit(limit)
    # one extra result tells us whether the output is truncated, without a full scan
    results = await _in_thread(index.search, query, xref_type, limit + 1)
    root = str(index.root)
    return {
        "truncated": len(results) > limit,
        "results": [_entry_result(e, root) for e in results[:limit]],
    }


TOOLS = (
    set_xref_root,
    refresh_index,
    get_index_status,
    export_xref,
    import_xref,
    list_programs,
    get_program_xref,
    find_table_usage,
    find_callers,
    find_callees,
    list_includes,
    search_xref,
)


def create_server(config: ServiceConfig) -> FastMCP:
    """Build the MCP server; the XREF service lives for the duration of the server run."""

    @asynccontextmanager
    async def lifespan(_server: FastMCP) -> AsyncIterator[XrefService]:
        service = XrefService(config)
        service.start()
        try:
            yield service
        finally:
            await _in_thread(service.stop)

    server = FastMCP(SERVER_NAME, lifespan=lifespan)
    for tool in TOOLS:
        server.add_tool(tool)
    return server


# -------------------------------------------------------------------------- cli


def _env_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    return default if value is None else value.strip().lower() not in {"0", "false", "no", "off"}


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=SERVER_NAME, description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=os.environ.get(_ROOT_ENV_VAR, "."),
        help="Directory to scan for .xref files (default: current directory)",
    )
    parser.add_argument(
        "--watch",
        action=argparse.BooleanOptionalAction,
        default=_env_flag(_WATCH_ENV_VAR, True),
        help="Watch for .xref changes and refresh automatically (default: enabled)",
    )
    parser.add_argument(
        "--cache",
        action=argparse.BooleanOptionalAction,
        default=_env_flag(_CACHE_ENV_VAR, True),
        help="Keep parsed .xref files in an on-disk cache for fast restarts (default: enabled)",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=os.environ.get(_CACHE_DIR_ENV_VAR) or default_cache_dir(),
        help=f"Directory for the on-disk cache (default: {default_cache_dir()})",
    )
    env_roots = [p for p in os.environ.get(_ALLOWED_ROOTS_ENV_VAR, "").split(os.pathsep) if p]
    parser.add_argument(
        "--allow-root",
        dest="allowed_roots",
        type=Path,
        action="append",
        default=[Path(p) for p in env_roots],
        metavar="DIR",
        help="Directory that set_xref_root may switch to, including its subdirectories; "
        "repeatable (default: only --root and below)",
    )
    parser.add_argument(
        "--max-file-size",
        type=int,
        default=int(os.environ.get(_MAX_FILE_SIZE_ENV_VAR, DEFAULT_MAX_FILE_SIZE)),
        metavar="BYTES",
        help=f"Skip .xref files larger than this (default: {DEFAULT_MAX_FILE_SIZE}; 0 = no limit)",
    )
    return parser.parse_args(argv)


def config_from_args(argv: list[str] | None = None) -> ServiceConfig:
    args = _parse_args(argv)
    root = args.root.expanduser().resolve()
    return ServiceConfig(
        root=root,
        watch=args.watch,
        cache_dir=args.cache_dir.expanduser() if args.cache else None,
        # the startup root is always allowed, in addition to any --allow-root
        allowed_roots=(root, *args.allowed_roots) if args.allowed_roots else (),
        max_file_size=args.max_file_size or None,
    )


def main(argv: list[str] | None = None) -> None:
    create_server(config_from_args(argv)).run()


if __name__ == "__main__":
    main()
