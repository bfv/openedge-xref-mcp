"""The XREF service: one index plus its watcher, cache and lifecycle.

Kept separate from the MCP layer (server.py), so it can be used and tested
without a client, and so the server holds no module-level state.
"""

from __future__ import annotations

import gc
import logging
import threading
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from typing_extensions import TypedDict  # pydantic requires it on Python < 3.12

from .cache import IndexCache
from .exchange import (
    DEFAULT_EXPORT_NAME,
    DEFAULT_EXPORT_NAMES,
    ExchangeError,
    ImportedIndex,
    has_export_name,
    is_export,
    write_export,
)
from .indexer import DEFAULT_MAX_FILE_SIZE, XrefIndex
from .project import find_project_dir
from .watcher import XrefWatcher

logger = logging.getLogger(__name__)


class IndexSummary(TypedDict):
    root: str
    xref_files: int
    programs: int
    entries: int


class RefreshResult(IndexSummary):
    added: int
    changed: int
    removed: int
    unchanged: int


class IndexStatus(IndexSummary):
    ready: bool
    cache_file: str | None
    """The on-disk cache file in use, if the cache is enabled."""
    imported_from: str | None
    """The export file the index was loaded from; null when it comes from .xref files."""
    exported_at: str | None
    """When that export was made (UTC): the index does not reflect later changes."""
    error: str | None
    """Why the initial build failed, if it did."""


class ExportResult(TypedDict):
    path: str
    size_bytes: int
    xref_files: int
    entries: int


class ImportResult(IndexSummary):
    imported_from: str
    exported_at: str


class RootNotAllowedError(ValueError):
    """set_xref_root was given a path outside the allowed roots."""


@dataclass(frozen=True)
class ServiceConfig:
    root: Path
    watch: bool = True
    cache_dir: Path | None = None
    """Directory for the on-disk cache; None disables the cache."""
    allowed_roots: tuple[Path, ...] = ()
    """Directories that set_xref_root may switch to (or below). Empty: only `root` and below."""
    max_file_size: int | None = DEFAULT_MAX_FILE_SIZE
    """.xref files larger than this many bytes are skipped; None means no limit."""


class XrefService:
    def __init__(self, config: ServiceConfig) -> None:
        self.config = config
        root = config.root.expanduser().resolve()
        self._allowed_roots = tuple(p.expanduser().resolve() for p in config.allowed_roots) or (
            root,
        )
        self._cache = IndexCache(config.cache_dir) if config.cache_dir else None
        self._index = self._new_index(root)
        self._watcher: XrefWatcher | None = None
        self._ready = threading.Event()  # set once the initial build finished (or failed)
        self._build_error: str | None = None
        self._lifecycle_lock = threading.Lock()  # serializes root switches and watcher start/stop
        self._started = False

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        """Start watching and build the index in the background."""
        with self._lifecycle_lock:
            if self._started:
                return
            self._started = True
            # Watch before the first scan so no change is missed; the watcher
            # callback waits until the initial build is done.
            if self.config.watch:
                self._start_watcher_locked()
        threading.Thread(
            target=self._initial_build, args=(self._index,), name="xref-index-build", daemon=True
        ).start()

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._stop_watcher_locked()
        if self._cache:
            self._cache.flush()

    @property
    def index(self) -> XrefIndex:
        return self._index

    @property
    def is_ready(self) -> bool:
        return self._ready.is_set()

    def wait_ready(self, timeout: float | None = None) -> XrefIndex:
        """Block until the initial build is done; returns the current index."""
        self._ready.wait(timeout)
        return self._index

    def status(self) -> IndexStatus:
        index = self._index
        imported = index if isinstance(index, ImportedIndex) else None
        cached = self._cache and not imported
        return IndexStatus(
            **self.summary(index),
            ready=self.is_ready,
            cache_file=str(self._cache.path_for(index.root)) if cached else None,
            imported_from=str(imported.path) if imported else None,
            exported_at=imported.exported_at if imported else None,
            error=self._build_error,
        )

    def summary(self, index: XrefIndex | None = None) -> IndexSummary:
        index = index or self._index
        return IndexSummary(
            root=str(index.root),
            xref_files=index.file_count,
            programs=index.program_count,
            entries=index.entry_count,
        )

    # ---------------------------------------------------------- operations

    def refresh(self) -> RefreshResult:
        index = self.wait_ready()
        stats = index.refresh()
        self._after_refresh(index, stats)
        return RefreshResult(
            **self.summary(index),
            added=stats["added"],
            changed=stats["changed"],
            removed=stats["removed"],
            unchanged=stats["unchanged"],
        )

    def switch_root(self, path: str) -> IndexSummary:
        """Index another directory; it must be (below) one of the allowed roots."""
        root = self.check_root(path)
        self.wait_ready()
        # Build the new index completely before swapping: queries keep using the
        # old index meanwhile instead of waiting for (or seeing) a half-built one.
        new_index = self._new_index(root)
        self._populate(new_index)
        self._use_index(new_index)
        if self._cache:
            self._cache.schedule_save(new_index, delay=0)
        return self.summary(new_index)

    def export_index(
        self, path: str = DEFAULT_EXPORT_NAME, exclude_types: Collection[str] = ()
    ) -> ExportResult:
        """Write the current index to a file that import_index() can load elsewhere."""
        index = self.wait_ready()
        target = self.check_exchange_path(path, index.root)
        if target.exists() and not is_export(target):
            raise ExchangeError(f"{path!r} exists and is not an XREF export; not overwriting it")
        _version, files = index.snapshot()
        if not files:
            raise ExchangeError(f"Nothing to export: no .xref files found below {index.root}")
        entries = write_export(target, index.root, files, exclude_types)
        return ExportResult(
            path=str(target),
            size_bytes=target.stat().st_size,
            xref_files=len(files),
            entries=entries,
        )

    def import_index(self, path: str | None = None) -> ImportResult:
        """Replace the index by the contents of an export file, until set_xref_root."""
        root = self.wait_ready().root
        if path is None:
            source = self._find_default_export(root)
            if source is None:
                raise ExchangeError(
                    f"No {' or '.join(DEFAULT_EXPORT_NAMES)} found in {self._exchange_dir(root)}"
                )
        else:
            source = self.check_exchange_path(path, root)
        index = self._load_export(source, root)
        self._use_index(index)
        return ImportResult(
            **self.summary(index), imported_from=str(source), exported_at=index.exported_at
        )

    def check_exchange_path(self, path: str, root: Path) -> Path:
        """Resolve the path of an export file; relative paths start at the project directory."""
        # resolve() follows symlinks, so a link cannot be used to escape the allowed directories
        target = (self._exchange_dir(root) / Path(path).expanduser()).resolve()
        allowed_dirs = {self._exchange_dir(allowed) for allowed in self._allowed_roots}
        allowed_dirs.update(self._allowed_roots)
        if not any(target.is_relative_to(allowed) for allowed in allowed_dirs):
            raise RootNotAllowedError(
                f"{path!r} is not inside the project or an allowed root directory "
                "(see --allow-root / OPENEDGE_XREF_ALLOWED_ROOTS)"
            )
        if not has_export_name(target):
            raise ExchangeError(f"{path!r} must end in .json or .json.gz")
        return target

    def check_root(self, path: str) -> Path:
        # resolve() follows symlinks, so a link cannot be used to escape the allowlist
        root = Path(path).expanduser().resolve()
        if not any(
            root == allowed or root.is_relative_to(allowed) for allowed in self._allowed_roots
        ):
            raise RootNotAllowedError(
                f"{path!r} is not inside an allowed root directory "
                "(see --allow-root / OPENEDGE_XREF_ALLOWED_ROOTS)"
            )
        if not root.is_dir():
            raise ValueError(f"Not a directory: {path!r}")
        return root

    # ------------------------------------------------------------ internals

    @staticmethod
    def _exchange_dir(root: Path) -> Path:
        """Where export files live: the OpenEdge project directory, or else the root.

        The root usually is a build directory, which is no place for a file to keep.
        """
        return find_project_dir(root) or root

    def _find_default_export(self, root: Path) -> Path | None:
        for directory in (self._exchange_dir(root), root):
            for name in DEFAULT_EXPORT_NAMES:
                if (directory / name).is_file():
                    return directory / name
        return None

    def _load_export(self, path: Path, root: Path) -> ImportedIndex:
        index = ImportedIndex(root, path)
        index.refresh()
        self._freeze_heap()
        return index

    def _use_index(self, index: XrefIndex) -> None:
        with self._lifecycle_lock:
            self._stop_watcher_locked()
            self._index = index
            self._build_error = None
            if self.config.watch and not isinstance(index, ImportedIndex):
                self._start_watcher_locked()

    def _new_index(self, root: Path) -> XrefIndex:
        return XrefIndex(root, max_file_size=self.config.max_file_size)

    def _populate(self, index: XrefIndex) -> None:
        """Fill an empty index: from the on-disk cache plus a refresh, or a full scan."""
        if self._cache:
            self._cache.populate(index)
        else:
            index.refresh()
        self._freeze_heap()

    @staticmethod
    def _freeze_heap() -> None:
        # The index is long-lived: keep later garbage collections from walking it.
        gc.collect()
        gc.freeze()

    def _initial_build(self, index: XrefIndex) -> None:
        try:
            self._populate(index)
            logger.info("Indexed %d .xref files below %s", index.file_count, index.root)
            # Only without any .xref files: live data is never hidden by an old export.
            if not index.file_count and (export := self._find_default_export(index.root)):
                self._use_index(self._load_export(export, index.root))
                logger.info("Imported %s, as there are no .xref files", export)
        except Exception as exc:  # keep serving; reported through status()
            logger.exception("Building the XREF index failed")
            self._build_error = f"{type(exc).__name__}: {exc}"
        finally:
            self._ready.set()
        if self._cache and self._build_error is None and self._index is index:
            self._cache.save(index)  # after ready: queries need not wait for the write

    def _after_refresh(self, index: XrefIndex, stats: dict[str, int]) -> None:
        if isinstance(index, ImportedIndex):
            return  # the cache is for parsed .xref files
        if self._cache and (stats["added"] or stats["changed"] or stats["removed"]):
            self._cache.schedule_save(index)

    def _refresh_from_watcher(self, paths: set[str] | None) -> None:
        index = self.wait_ready()
        # paths outside the current root (after switch_root) are ignored
        stats = index.refresh() if paths is None else index.refresh_paths(paths)
        self._after_refresh(index, stats)

    def _start_watcher_locked(self) -> None:
        if not self._index.root.is_dir():
            # e.g. a build directory that only exists where OpenEdge is installed
            logger.warning("Not watching %s: no such directory", self._index.root)
            return
        self._watcher = XrefWatcher(self._index.root, self._refresh_from_watcher)
        self._watcher.start()

    def _stop_watcher_locked(self) -> None:
        if self._watcher:
            self._watcher.stop()
            self._watcher = None
