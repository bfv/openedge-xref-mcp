"""Export files: a portable copy of an index, for machines without .xref files.

Unlike the on-disk cache, an export does not depend on the machine or the server
version that made it: paths are relative to the indexed root, and it has a format
version of its own. It is JSON, gzip-compressed when the file name ends in ".gz".
"""

from __future__ import annotations

import gzip
import json
import os
import zlib
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from . import __version__
from .cache import CachedFiles, decode_entries, encode_entries
from .indexer import XrefIndex, bulk_allocation, is_xref_path

DEFAULT_EXPORT_NAME = ".openedge-xref.json"
DEFAULT_EXPORT_NAMES = (DEFAULT_EXPORT_NAME, f"{DEFAULT_EXPORT_NAME}.gz")
"""Names that are picked up automatically, in order of preference."""

EXPORT_FORMAT = "openedge-xref-export"
EXPORT_VERSION = 1
"""Bump when the layout changes, including the rows written by encode_entries()."""

_GZIP_MAGIC = b"\x1f\x8b"
# every export starts with this; see is_export()
_PREFIX = f'{{"format":"{EXPORT_FORMAT}",'.encode()


class ExchangeError(ValueError):
    """An export file cannot be written or read."""


@dataclass(frozen=True, slots=True)
class Export:
    exported_at: str
    files: CachedFiles


def has_export_name(path: Path) -> bool:
    return path.name.lower().endswith((".json", ".json.gz"))


def is_export(path: Path) -> bool:
    """Whether an existing file was written by write_export() (looks at its start only)."""
    try:
        with open(path, "rb") as fh:
            compressed = fh.read(2) == _GZIP_MAGIC
        with gzip.open(path, "rb") if compressed else open(path, "rb") as fh:
            return fh.read(len(_PREFIX)) == _PREFIX
    except (OSError, EOFError, zlib.error):
        return False


def write_export(
    path: Path, root: Path, files: CachedFiles, exclude_types: Collection[str] = ()
) -> int:
    """Write files (from XrefIndex.snapshot()) to path; returns the number of entries written."""
    excluded = {xref_type.strip().upper() for xref_type in exclude_types}
    base = os.path.normpath(str(root))
    exported: dict[str, Any] = {}
    count = 0
    for key, (_signature, entries) in sorted(files.items()):
        kept = [e for e in entries if e.xref_type not in excluded] if excluded else entries
        exported[Path(os.path.relpath(key, base)).as_posix()] = encode_entries(kept)
        count += len(kept)
    payload = {
        "format": EXPORT_FORMAT,  # must stay first, see _PREFIX
        "format_version": EXPORT_VERSION,
        "server_version": __version__,
        "exported_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "excluded_types": sorted(excluded),
        "files": exported,
    }
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if path.name.lower().endswith(".gz"):
        data = gzip.compress(data, compresslevel=6)
    # temp file + rename, so a failed export never damages an earlier one
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except OSError as exc:
        raise ExchangeError(f"Cannot write {path.name!r}: {exc.strerror or exc}") from exc
    finally:
        tmp.unlink(missing_ok=True)
    return count


def read_export(path: Path, root: Path) -> Export:
    """Read an export; its files are placed below root, where they need not exist."""
    try:
        data = path.read_bytes()
        if data.startswith(_GZIP_MAGIC):
            data = gzip.decompress(data)
        with bulk_allocation():
            payload = json.loads(data)
    except OSError as exc:
        raise ExchangeError(f"Cannot read {path.name!r}: {exc.strerror or exc}") from exc
    except (EOFError, zlib.error, ValueError, RecursionError) as exc:
        raise ExchangeError(f"{path.name!r} is damaged or not an XREF export: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("format") != EXPORT_FORMAT:
        raise ExchangeError(f"{path.name!r} is not an XREF export")
    if payload.get("format_version") != EXPORT_VERSION:
        raise ExchangeError(
            f"{path.name!r} has export format version {payload.get('format_version')!r}, "
            f"but this server supports version {EXPORT_VERSION}"
        )
    base = os.path.normpath(str(root))
    files: CachedFiles = {}
    try:
        with bulk_allocation():
            for name, item in payload["files"].items():
                if not _is_safe_relative(name):
                    raise ValueError(f"unexpected file name {name!r}")
                key = os.path.normpath(os.path.join(base, name))
                # no signature: these files are never compared with the file system
                files[key] = ((0, 0, "utf-8"), decode_entries(item, key))
        return Export(exported_at=str(payload["exported_at"]), files=files)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise ExchangeError(f"{path.name!r} is a malformed XREF export: {exc}") from exc


def _is_safe_relative(name: str) -> bool:
    windows = PureWindowsPath(name)
    return (
        is_xref_path(name)
        and not PurePosixPath(name).is_absolute()
        and not windows.drive
        and not windows.root
        and ".." not in windows.parts
    )


class ImportedIndex(XrefIndex):
    """An index filled from an export file instead of from .xref files.

    root only serves to make paths relative again; it need not hold any .xref files.
    """

    def __init__(self, root: Path, path: Path) -> None:
        super().__init__(root)
        self.path = path
        self.exported_at = ""

    def refresh(self) -> dict[str, int]:
        """Read the export file again. If that fails, the index keeps its contents."""
        with self._refresh_lock:
            export = read_export(self.path, self.root)
            _version, known = self.snapshot()
            added = export.files.keys() - known.keys()
            removed = known.keys() - export.files.keys()
            changed = {
                key
                for key, (_signature, entries) in export.files.items()
                if key in known and known[key][1] != entries
            }
            self.seed({key: export.files[key] for key in added | changed}, remove=removed)
            self.exported_at = export.exported_at
        return {
            "added": len(added),
            "changed": len(changed),
            "removed": len(removed),
            "unchanged": len(export.files) - len(added) - len(changed),
        }

    def refresh_paths(self, paths: Iterable[str | os.PathLike[str]]) -> dict[str, int]:
        """Does nothing: .xref files on disk are not the source of this index."""
        return {"added": 0, "changed": 0, "removed": 0, "unchanged": self.file_count}
