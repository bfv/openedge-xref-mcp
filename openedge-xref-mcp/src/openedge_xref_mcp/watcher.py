"""Filesystem watcher that refreshes an XREF index after .xref file changes."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from pathlib import Path
from threading import Lock, Timer

from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

from .indexer import is_xref_path

logger = logging.getLogger(__name__)

RefreshCallback = Callable[[set[str] | None], None]
"""Called with the changed .xref paths, or None when a full rescan is needed."""

# "opened" / "closed_no_write" are read-only accesses (also caused by our own
# parsing on Linux) and must not trigger a refresh.
_FILE_EVENTS = frozenset({"created", "modified", "deleted", "moved", "closed"})
# A created/deleted/moved directory may carry .xref files without per-file events.
_DIR_EVENTS = frozenset({"created", "deleted", "moved"})


class _XrefEventHandler(FileSystemEventHandler):
    def __init__(self, on_change: Callable[[set[str] | None], None]) -> None:
        super().__init__()
        self._on_change = on_change

    def on_any_event(self, event: FileSystemEvent) -> None:
        if event.is_directory:
            if event.event_type in _DIR_EVENTS:
                self._on_change(None)
            return
        if event.event_type not in _FILE_EVENTS:
            return
        # a rename from "x.tmp" to "x.xref" only shows up in dest_path
        paths = {os.fsdecode(event.src_path)}
        if dest := getattr(event, "dest_path", ""):
            paths.add(os.fsdecode(dest))
        xref_paths = {p for p in paths if is_xref_path(p)}
        if xref_paths:
            self._on_change(xref_paths)


class XrefWatcher:
    """Collect .xref file events, debounce them, then refresh only what changed."""

    def __init__(
        self,
        root: Path,
        refresh: RefreshCallback,
        debounce_seconds: float = 0.25,
    ) -> None:
        self._root = root
        self._refresh = refresh
        self._debounce_seconds = debounce_seconds
        self._observer = Observer()
        self._timer: Timer | None = None
        self._lock = Lock()
        self._pending: set[str] = set()
        self._full_rescan = False

    def start(self) -> None:
        self._observer.schedule(_XrefEventHandler(self._on_change), str(self._root), recursive=True)
        self._observer.start()

    def stop(self) -> None:
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
        self._observer.stop()
        self._observer.join()

    def _on_change(self, paths: set[str] | None) -> None:
        with self._lock:
            if paths is None:
                self._full_rescan = True
            else:
                self._pending |= paths
            if self._timer:
                self._timer.cancel()
            self._timer = Timer(self._debounce_seconds, self._run_refresh)
            self._timer.daemon = True
            self._timer.start()

    def _run_refresh(self) -> None:
        with self._lock:
            self._timer = None
            paths = None if self._full_rescan else self._pending
            self._pending = set()
            self._full_rescan = False
        try:
            self._refresh(paths)
        except Exception:
            logger.exception("Refreshing the XREF index failed")
