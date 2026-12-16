"""On-disk cache of parsed .xref files, so a restart does not reparse everything.

One JSON file per indexed root. For every .xref file it stores the signature
(mtime_ns, size, encoding) and the parsed rows. On startup the index is seeded from the
cache and then refreshed as usual: files whose signature changed are reparsed
and files that disappeared are dropped. A missing, outdated or unreadable cache
is simply ignored.

JSON is used on purpose: loading a corrupt or tampered cache can only fail to
parse, never execute code or crash the interpreter (unlike pickle/marshal).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import threading
import time
import weakref
from pathlib import Path
from typing import Any

from . import __version__
from .indexer import Signature, XrefIndex, bulk_allocation, is_xref_path
from .models import XrefEntry

logger = logging.getLogger(__name__)

CACHE_FORMAT = 3
"""Bump when the cache layout or the parsing result changes."""

CachedFiles = dict[str, tuple[Signature, list[XrefEntry]]]


def default_cache_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
        return Path(base) / "openedge-xref-mcp" / "cache"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "openedge-xref-mcp"
    base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(base) / "openedge-xref-mcp"


def cache_path(cache_dir: Path, root: Path) -> Path:
    """Cache file for a root: a hash of its normalized path, so roots never collide."""
    normalized = os.path.normcase(os.path.normpath(str(root)))
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
    return cache_dir / f"{digest}.json"


def _header(root: Path) -> dict[str, Any]:
    return {
        "format": CACHE_FORMAT,
        "version": __version__,
        "root": os.path.normpath(str(root)),
    }


def load(path: Path, root: Path) -> CachedFiles | None:
    """Read the cache for root; None when it is missing, outdated or invalid."""
    try:
        with open(path, "rb") as fh, bulk_allocation():
            data = json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("Ignoring unreadable XREF cache %s: %s", path, exc)
        return None
    try:
        if not isinstance(data, dict) or data.get("header") != _header(root):
            logger.info("Ignoring XREF cache %s: made for another root or version", path)
            return None
        with bulk_allocation():
            return _decode_files(data["files"], os.path.normpath(str(root)))
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("Ignoring malformed XREF cache %s: %s", path, exc)
        return None


def _decode_files(files: dict[str, Any], root: str) -> CachedFiles:
    result: CachedFiles = {}
    for key, item in files.items():
        if not is_xref_path(key) or os.path.commonpath([key, root]) != root:
            raise ValueError(f"entry outside root: {key!r}")
        mtime_ns, size, encoding = item["sig"]
        result[key] = ((int(mtime_ns), int(size), str(encoding)), decode_entries(item, key))
    return result


def decode_entries(item: dict[str, Any], xref_file: str) -> list[XrefEntry]:
    """The inverse of encode_entries()."""
    intern = sys.intern
    names = [intern(str(name)) for name in item["names"]]
    return [
        XrefEntry(
            names[src],
            names[fname],
            int(line),
            intern(str(xtype)),
            str(detail),
            xref_file,
            names[program],
        )
        for src, fname, line, xtype, detail, program in item["rows"]
    ]


def save(path: Path, root: Path, files: CachedFiles) -> None:
    """Write the cache atomically (temp file + rename), so readers never see half a file."""
    payload = {
        "header": _header(root),
        "files": {
            key: {"sig": list(sig), **encode_entries(entries)}
            for key, (sig, entries) in files.items()
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        # json.dumps uses the C encoder; json.dump(obj, fh) streams through a much slower path
        tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def encode_entries(entries: list[XrefEntry]) -> dict[str, Any]:
    """Entries of one .xref file in a compact JSON layout; also used for exports."""
    # source and file names repeat on every line: store them once per file
    names: dict[str, int] = {}
    rows = [
        [
            names.setdefault(e.source_name, len(names)),
            names.setdefault(e.file_name, len(names)),
            e.line_number,
            e.xref_type,
            e.detail,
            names.setdefault(e.program, len(names)),
        ]
        for e in entries
    ]
    return {"names": list(names), "rows": rows}


class IndexCache:
    """Seeds indexes from the on-disk cache and keeps that cache up to date.

    Saves are debounced: after a refresh the cache is written `save_delay`
    seconds later (one write for a burst of changes), and flush() writes any
    pending change immediately, e.g. on shutdown.
    """

    def __init__(self, cache_dir: Path, save_delay: float = 60.0) -> None:
        self.cache_dir = cache_dir
        self._save_delay = save_delay
        self._lock = threading.Lock()  # serializes saves
        self._timer: threading.Timer | None = None
        self._pending: XrefIndex | None = None
        # (index, version) last written; weak so an index replaced by set_xref_root can be freed
        self._saved: tuple[weakref.ref[XrefIndex], int] | None = None

    def path_for(self, root: Path) -> Path:
        return cache_path(self.cache_dir, root)

    def populate(self, index: XrefIndex) -> dict[str, int]:
        """Seed an empty index from the cache and refresh it.

        Does not write the cache: call save() (or schedule_save()) afterwards, so
        the index can be put to use before the cache file is written.
        """
        started = time.perf_counter()
        cached = load(self.path_for(index.root), index.root)
        if cached:
            index.seed(cached)
            seeded_version = index.version
        stats = index.refresh()
        logger.info(
            "XREF index for %s ready in %.1fs (%d files from cache, %s)",
            index.root,
            time.perf_counter() - started,
            len(cached or ()),
            stats,
        )
        if cached:
            with self._lock:
                # the cache already holds exactly what was seeded
                self._saved = (weakref.ref(index), seeded_version)
        return {**stats, "from_cache": len(cached or ())}

    def save(self, index: XrefIndex) -> None:
        with self._lock:
            version, files = index.snapshot()
            if self._is_saved(index, version):
                return
            try:
                save(self.path_for(index.root), index.root, files)
            except OSError as exc:
                logger.warning("Could not write XREF cache for %s: %s", index.root, exc)
                return
            self._saved = (weakref.ref(index), version)

    def _is_saved(self, index: XrefIndex, version: int) -> bool:
        return self._saved is not None and self._saved[0]() is index and self._saved[1] == version

    def schedule_save(self, index: XrefIndex, delay: float | None = None) -> None:
        """Save in the background after `delay` (default: save_delay) seconds of quiet."""
        with self._lock:
            self._pending = index
            if self._timer:
                self._timer.cancel()
            self._timer = threading.Timer(self._save_delay if delay is None else delay, self.flush)
            self._timer.daemon = True
            self._timer.start()

    def flush(self) -> None:
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            index, self._pending = self._pending, None
        if index is not None:
            try:
                self.save(index)
            except Exception:
                logger.exception("Writing the XREF cache failed")
