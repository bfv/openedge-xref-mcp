"""Settings taken from the OpenEdge project an .xref file belongs to."""

from __future__ import annotations

import codecs
import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

PROJECT_FILE = "openedge-project.json"
DEFAULT_ENCODING = "utf-8"


def find_project_dir(directory: Path) -> Path | None:
    """The nearest directory at or above `directory` that holds an openedge-project.json."""
    for candidate in (directory, *directory.parents):
        if (candidate / PROJECT_FILE).is_file():
            return candidate
    return None


class EncodingResolver:
    """Finds the encoding of .xref files: the `charset` of their OpenEdge project.

    The project is the nearest directory at or above the .xref file that holds an
    openedge-project.json. That may be above the indexed root, which usually is a
    build directory inside the project. Lookups are remembered per directory, so
    use a new resolver per refresh to pick up changed project files.
    """

    def __init__(self) -> None:
        self._by_directory: dict[str, str] = {}

    def encoding_for(self, xref_file: str) -> str:
        return self._for_directory(os.path.dirname(os.path.abspath(xref_file)))

    def _for_directory(self, directory: str) -> str:
        encoding = self._by_directory.get(directory)
        if encoding is None:
            project_file = os.path.join(directory, PROJECT_FILE)
            parent = os.path.dirname(directory)
            if os.path.isfile(project_file):
                encoding = _read_charset(project_file)
            elif parent == directory:  # top of the file system
                encoding = DEFAULT_ENCODING
            else:
                encoding = self._for_directory(parent)
            self._by_directory[directory] = encoding
        return encoding


def _read_charset(project_file: str) -> str:
    """The charset as a normalized Python encoding name; UTF-8 if absent or unusable."""
    try:
        with open(project_file, encoding="utf-8-sig") as fh:
            project = json.load(fh)
    except (OSError, ValueError) as exc:
        logger.warning("Cannot read %s, assuming %s: %s", project_file, DEFAULT_ENCODING, exc)
        return DEFAULT_ENCODING
    charset = project.get("charset") if isinstance(project, dict) else None
    if not charset:
        return DEFAULT_ENCODING
    try:
        b"a".decode(charset)  # also rejects codecs that are not text encodings
        return codecs.lookup(charset).name
    except (LookupError, TypeError, ValueError):
        logger.warning(
            "Unknown charset %r in %s, assuming %s", charset, project_file, DEFAULT_ENCODING
        )
        return DEFAULT_ENCODING
