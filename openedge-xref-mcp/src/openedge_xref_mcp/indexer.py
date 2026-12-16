"""In-memory index built from a directory tree of .xref files.

Every derived index is keyed per contributing .xref file, so a changed or
removed file can be dropped in time proportional to what *that* file added,
instead of re-filtering the whole index.

Queries take exact names. resolve_program() and resolve_target() translate the names
that clients use to those; they go through the distinct names, never through all entries.

Thread-safety: queries and index mutations are guarded by an internal lock.
Files are read and parsed outside that lock, so queries keep being answered
while a refresh is busy. Queries always return fresh lists, never internal state.
"""

from __future__ import annotations

import gc
import logging
import os
import stat
import threading
from bisect import bisect_right
from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import chain, islice
from pathlib import Path

from .models import (
    CALL_TYPES,
    DECLARATION_TYPES,
    TABLE_REFERENCE_TYPES,
    TYPE_DECLARATION_TYPES,
    XrefEntry,
)
from .names import (
    AmbiguousNameError,
    TargetName,
    UnknownNameError,
    enumerate_names,
    normalize,
    path_ends_with,
    program_paths,
    same_spelling,
    shorter_names,
    suggest,
)
from .parser import (
    extract_call_target,
    extract_declared_name,
    extract_supertypes,
    extract_table_field,
    is_dynamic_target,
    parse_text,
)
from .project import EncodingResolver

logger = logging.getLogger(__name__)

DEFAULT_MAX_FILE_SIZE = 64 * 1024 * 1024
""".xref files above this size are skipped rather than read into memory."""

Signature = tuple[int, int, str]
"""(st_mtime_ns, st_size, encoding) of an .xref file, used to detect changes.

The encoding is part of it so that changing the project's charset reparses files.
"""

# file key -> value contributed by that file
PerFile = dict[str, list[XrefEntry]]
PerFileSet = dict[str, dict[str, None]]


@contextmanager
def bulk_allocation() -> Iterator[None]:
    """Pause the cyclic garbage collector while creating many long-lived objects.

    Index data has no reference cycles, but allocating millions of tuples and
    lists keeps triggering collections that walk the whole (growing) heap.
    """
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


def is_xref_path(path: str) -> bool:
    return os.path.normcase(path).endswith(".xref")


def _signature(st: os.stat_result, encoding: str) -> Signature:
    return st.st_mtime_ns, st.st_size, encoding


def _scan_xref_files(root: str) -> dict[str, Signature]:
    """Recursively find .xref files below root with os.scandir.

    Symlinked directories are not followed. On Windows DirEntry.stat() is
    served from the directory listing, so no extra system call per file.
    """
    found: dict[str, Signature] = {}
    encodings = EncodingResolver()
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif is_xref_path(entry.name) and entry.is_file():
                            encoding = encodings.encoding_for(entry.path)
                            found[entry.path] = _signature(entry.stat(), encoding)
                    except OSError:
                        continue  # vanished or unreadable while scanning
        except OSError:
            continue
    return found


@dataclass(frozen=True, slots=True)
class CallSite:
    """A place in the source code with a call, and the programs compiled with it."""

    file_name: str
    line_number: int
    xref_type: str
    programs: list[str]
    """Sorted. More than one when the call is located in an include file."""
    targets: list[str]
    """Sorted. The requested targets that are called here."""


@dataclass(frozen=True, slots=True)
class TargetMatch:
    """The call targets that a name stands for."""

    targets: list[str]
    """Sorted. Empty for a known program, class or routine without (static) calls."""
    note: str | None = None
    """What the client should know about the match, such as names that were left out."""


@dataclass(slots=True)
class _FileData:
    """Everything one .xref file contributes to the index."""

    path: Path
    signature: Signature
    entries: list[XrefEntry]
    by_program: PerFile
    by_table: PerFile
    by_table_field: PerFile  # _table_field_key(table, field) -> entries
    by_target: PerFile  # lower(call target) -> entries, without dynamic targets
    declarations: list[XrefEntry]  # of classes, methods, procedures and functions
    calls: dict[str, dict[str, None]]  # program -> ordered set of call targets
    includes: dict[str, dict[str, None]]  # program -> ordered set of include names
    lower_names: dict[str, str]  # program and source names -> lowercased
    # Search support, built on first search (not at load time): the lowercased
    # details joined by "\n", plus the start offset of each entry in that blob.
    search_blob: str | None = None
    search_offsets: list[int] | None = None
    # lower(declared name) -> entries; built on the first lookup of an uncalled name
    by_declared: PerFile | None = None
    # lower(class or interface) -> its supertypes, lowercased; built on first use
    supertypes: dict[str, list[str]] | None = None

    @classmethod
    def from_entries(cls, path: Path, signature: Signature, entries: list[XrefEntry]) -> _FileData:
        # Hot path (runs for every entry on build and on cache load): look up the
        # type once and test it against the sets instead of via the properties.
        by_program: PerFile = {}
        by_table: PerFile = {}
        by_table_field: PerFile = {}
        by_target: PerFile = {}
        declarations: list[XrefEntry] = []
        calls: dict[str, dict[str, None]] = {}
        includes: dict[str, dict[str, None]] = {}
        table_types, call_types = TABLE_REFERENCE_TYPES, CALL_TYPES
        declaration_types = DECLARATION_TYPES | TYPE_DECLARATION_TYPES
        last_program: str | None = None
        program_entries: list[XrefEntry] = []
        for entry in entries:
            program = entry.program
            if program is not last_program:
                program_entries = by_program.setdefault(program, [])
                last_program = program
            program_entries.append(entry)

            xref_type = entry.xref_type
            if xref_type in table_types:
                table, field_name = extract_table_field(entry)
                if table:
                    table_key = table.lower()
                    # without database, or without class for a temp-table member
                    table_name = table_key.rpartition(":")[2].rpartition(".")[2]
                    keys = (table_key,) if table_name == table_key else (table_key, table_name)
                    for key in keys:
                        by_table.setdefault(key, []).append(entry)
                        if field_name:
                            field_key = _table_field_key(key, field_name)
                            by_table_field.setdefault(field_key, []).append(entry)
            elif xref_type == "INCLUDE":
                include_name = entry.detail.strip()
                if include_name:
                    includes.setdefault(program, {})[include_name] = None
            elif xref_type in call_types:
                target = extract_call_target(entry)
                if target:
                    calls.setdefault(program, {})[target] = None
                    # the expression of a dynamic call does not tell what is called
                    if not is_dynamic_target(target):
                        by_target.setdefault(target.lower(), []).append(entry)
            elif xref_type in declaration_types:
                declarations.append(entry)

        if len(by_program) == 1:
            # the usual case: one program per file; share the list instead of copying it
            by_program[next(iter(by_program))] = entries
        return cls(
            path=path,
            signature=signature,
            entries=entries,
            by_program=by_program,
            by_table=by_table,
            by_table_field=by_table_field,
            by_target=by_target,
            declarations=declarations,
            calls=calls,
            includes=includes,
            lower_names={
                name: name.lower()
                for name in {entry.source_name for entry in entries} | by_program.keys()
            },
        )

    def declared(self) -> PerFile:
        """Declarations by lowercased name. Callers must hold the index lock."""
        if self.by_declared is None:
            self.by_declared = {}
            for entry in self.declarations:
                name = extract_declared_name(entry)
                if name:
                    self.by_declared.setdefault(name.lower(), []).append(entry)
        return self.by_declared

    def declared_types(self) -> dict[str, list[str]]:
        """Supertypes by declared class or interface. Callers must hold the index lock."""
        if self.supertypes is None:
            self.supertypes = {}
            for entry in self.declarations:
                declared = extract_supertypes(entry)
                if declared:
                    name, supertypes = declared
                    self.supertypes[name.lower()] = [s.lower() for s in supertypes]
        return self.supertypes

    def detail_matches(self, needle: str) -> Iterator[int]:
        """Indices of entries whose lowercased detail contains needle, in order.

        Callers must hold the index lock (the search blob is built lazily).
        """
        if "\n" in needle or not self.entries:
            return
        if self.search_blob is None:
            lowered = [entry.detail.lower() for entry in self.entries]
            offsets: list[int] = []
            position = 0
            for text in lowered:
                offsets.append(position)
                position += len(text) + 1
            self.search_blob, self.search_offsets = "\n".join(lowered), offsets
        blob, offsets = self.search_blob, self.search_offsets
        assert offsets is not None
        last = len(offsets) - 1
        pos = blob.find(needle)
        while pos != -1:
            index = bisect_right(offsets, pos) - 1
            yield index
            if index == last:
                return
            pos = blob.find(needle, offsets[index + 1])


def _table_field_key(table: str, field_name: str) -> str:
    return f"{table.lower()}\0{field_name.lower()}"


def _reachable(start: str, graph: dict[str, list[str]]) -> set[str]:
    """Everything that start leads to, directly or not, without start itself."""
    found: set[str] = set()
    pending = [start]
    while pending:
        new = set(graph.get(pending.pop(), ())) - found
        found |= new
        pending += new
    return found - {start}


def _link(index: dict[str, dict], key: str, file_key: str, value: object) -> None:
    index.setdefault(key, {})[file_key] = value


def _unlink(index: dict[str, dict], key: str, file_key: str) -> None:
    per_file = index.get(key)
    if per_file is not None:
        per_file.pop(file_key, None)
        if not per_file:
            del index[key]


class XrefIndex:
    def __init__(self, root: Path, max_file_size: int | None = DEFAULT_MAX_FILE_SIZE) -> None:
        self.root = root
        self.max_file_size = max_file_size
        self._lock = threading.RLock()  # guards all index state below
        self._refresh_lock = threading.Lock()  # serializes refreshes
        self._files: dict[str, _FileData] = {}
        self._by_program: dict[str, PerFile] = {}
        self._by_table: dict[str, PerFile] = {}
        self._by_table_field: dict[str, PerFile] = {}
        self._calls: dict[str, PerFileSet] = {}
        self._includes: dict[str, PerFileSet] = {}
        self._by_target: dict[str, PerFile] = {}
        self._entry_count = 0
        # bumped on every change, so callers (the on-disk cache) can tell if they are behind
        self._version = 0

    @classmethod
    def build(cls, root: Path) -> XrefIndex:
        index = cls(root=root)
        index.refresh()
        return index

    # ------------------------------------------------------------ persistence

    @property
    def version(self) -> int:
        return self._version

    def snapshot(self) -> tuple[int, dict[str, tuple[Signature, list[XrefEntry]]]]:
        """(version, {xref file: (signature, entries)}) for saving the index elsewhere."""
        with self._lock:
            return self._version, {key: (d.signature, d.entries) for key, d in self._files.items()}

    def seed(
        self,
        files: dict[str, tuple[Signature, list[XrefEntry]]],
        remove: Collection[str] = (),
    ) -> None:
        """Load previously parsed files without reading them, and drop those in `remove`.

        Follow with refresh(): it reparses every file whose signature differs and
        drops files that no longer exist, so stale seed data never survives.
        """
        with bulk_allocation():
            prepared = {
                key: _FileData.from_entries(Path(key), signature, entries)
                for key, (signature, entries) in files.items()
            }
        with self._lock:
            for key in remove:
                self._remove_file(key)
            for key, data in prepared.items():
                self._remove_file(key)
                self._add_file(key, data)
            self._version += 1

    # ------------------------------------------------------------------ refresh

    def refresh(self) -> dict[str, int]:
        """Rescan the root directory, reparsing only new or modified .xref files.

        Removed files are dropped from the index; unchanged files are left untouched.
        Returns a summary of how many files were added/changed/removed/unchanged.
        """
        with self._refresh_lock:
            current = _scan_xref_files(os.path.normpath(str(self.root)))
            with self._lock:
                known = {key: data.signature for key, data in self._files.items()}
            removed = known.keys() - current.keys()
            stale = {key: sig for key, sig in current.items() if known.get(key) != sig}
            return self._update(known, stale, removed, total=len(current))

    def refresh_paths(self, paths: Iterable[str | os.PathLike[str]]) -> dict[str, int]:
        """Re-check only the given paths (e.g. reported by a filesystem watcher)."""
        root = os.path.normpath(str(self.root))
        with self._refresh_lock:
            with self._lock:
                known = {key: data.signature for key, data in self._files.items()}
            stale: dict[str, Signature] = {}
            removed: set[str] = set()
            encodings = EncodingResolver()
            for raw in paths:
                key = os.path.normpath(os.fspath(raw))
                if not is_xref_path(key) or not _is_below(key, root):
                    continue
                try:
                    st = os.stat(key)
                except OSError:
                    st = None
                if st is None or not stat.S_ISREG(st.st_mode):
                    if key in known:
                        removed.add(key)
                    continue
                signature = _signature(st, encodings.encoding_for(key))
                if known.get(key) != signature:
                    stale[key] = signature
            total = len(known) - len(removed) + sum(1 for key in stale if key not in known)
            return self._update(known, stale, removed, total=total)

    def _update(
        self,
        known: dict[str, Signature],
        stale: dict[str, Signature],
        removed: Collection[str],
        total: int,
    ) -> dict[str, int]:
        # Read and parse outside the index lock; the signature was taken before
        # reading, so a file that changes while being read is picked up next time.
        parsed: dict[str, _FileData] = {}
        vanished: set[str] = set()
        with bulk_allocation():
            for key in sorted(stale):
                signature = stale[key]
                if self.max_file_size is not None and signature[1] > self.max_file_size:
                    # Keep an empty record with its signature, so the file is not
                    # retried (and warned about) on every refresh until it changes.
                    logger.warning(
                        "Skipping %s: %d bytes exceeds the %d byte limit",
                        key,
                        signature[1],
                        self.max_file_size,
                    )
                    parsed[key] = _FileData.from_entries(Path(key), signature, [])
                    continue
                text = _read_text(key, signature[2])
                if text is None:
                    vanished.add(key)
                    continue
                entries = list(parse_text(text, key))
                parsed[key] = _FileData.from_entries(Path(key), signature, entries)

        removed = set(removed) | {key for key in vanished if key in known}
        with self._lock:
            for key in removed | parsed.keys():
                self._remove_file(key)
            for key, data in parsed.items():
                self._add_file(key, data)
            if removed or parsed:
                self._version += 1

        added = sum(1 for key in parsed if key not in known)
        changed = len(parsed) - added
        return {
            "added": added,
            "changed": changed,
            "removed": len(removed),
            "unchanged": total - added - changed - len(vanished),
        }

    def _add_file(self, key: str, data: _FileData) -> None:
        self._files[key] = data
        self._entry_count += len(data.entries)
        for program, entries in data.by_program.items():
            _link(self._by_program, program, key, entries)
        for table, entries in data.by_table.items():
            _link(self._by_table, table, key, entries)
        for table_field, entries in data.by_table_field.items():
            _link(self._by_table_field, table_field, key, entries)
        for program, names in data.includes.items():
            _link(self._includes, program, key, names)
        for program, targets in data.calls.items():
            _link(self._calls, program, key, targets)
        for target, entries in data.by_target.items():
            _link(self._by_target, target, key, entries)

    def _remove_file(self, key: str) -> None:
        data = self._files.pop(key, None)
        if data is None:
            return
        self._entry_count -= len(data.entries)
        for program in data.by_program:
            _unlink(self._by_program, program, key)
        for table in data.by_table:
            _unlink(self._by_table, table, key)
        for table_field in data.by_table_field:
            _unlink(self._by_table_field, table_field, key)
        for program in data.includes:
            _unlink(self._includes, program, key)
        for program in data.calls:
            _unlink(self._calls, program, key)
        for target in data.by_target:
            _unlink(self._by_target, target, key)

    # ------------------------------------------------------------------ queries

    @property
    def xref_files(self) -> list[Path]:
        with self._lock:
            return [data.path for data in self._files.values()]

    @property
    def file_count(self) -> int:
        return len(self._files)

    @property
    def program_count(self) -> int:
        return len(self._by_program)

    @property
    def entry_count(self) -> int:
        return self._entry_count

    def programs(self) -> list[str]:
        with self._lock:
            return sorted(self._by_program)

    @contextmanager
    def reading(self) -> Iterator[None]:
        """Keep the index unchanged meanwhile, to resolve a name and query it as one step."""
        with self._lock:
            yield

    def resolve_program(self, name: str) -> str:
        """The exact name of the one program that name stands for.

        An exact name wins, also when only its case or slashes differ. Otherwise name
        can be the end of a path or a class name. Raises AmbiguousNameError if several
        programs fit and UnknownNameError if none does.
        """
        with self._lock:
            programs = self._programs_named(name)
            if len(programs) > 1:
                raise AmbiguousNameError(name, programs)
            if not programs:
                similar = suggest(TargetName.parse(name).source, self._by_program)
                raise UnknownNameError("program or class", name, similar, self._empty_hint())
            return programs[0]

    def _programs_named(self, name: str) -> list[str]:
        if name in self._by_program:
            return [name]
        spelling = same_spelling(name)
        same = [program for program in self._by_program if same_spelling(program) == spelling]
        if same:
            return sorted(same)
        paths = program_paths(name)
        return sorted(p for p in self._by_program if path_ends_with(normalize(p), paths))

    def _empty_hint(self) -> str:
        return "" if self._by_program else "The index is empty; see get_index_status."

    def resolve_target(self, name: str) -> TargetMatch:
        """The call targets that name stands for; a class includes its members.

        Exact targets win. Otherwise name can be the end of a path, a class without its
        package, a member without its class, or a longer path than the one in the RUN
        statement. Raises UnknownNameError if name is not a call target and not a known
        program, class or routine either.
        """
        if is_dynamic_target(name.strip()):
            return TargetMatch([], "RUN VALUE(...) is dynamic: XREF does not tell what it calls.")
        wanted = TargetName.parse(name)
        with self._lock:
            exact, loose = self._match_targets(wanted)
            programs = self._programs_named(wanted.source)
            certain, uncertain = self._match_shorter_targets(wanted, programs)
            if exact:
                targets, others = exact, [*loose, *certain, *uncertain]
            else:
                targets, others = [*loose, *certain], uncertain
            if targets:
                note = None
            else:
                note = self._uncalled_note(name, wanted, programs)
                if wanted.member:  # a call may be recorded for an interface or a base class
                    others = [key for key in self._by_target if key.endswith(f":{wanted.member}")]
            related = self._related_targets(wanted, targets)
            if related:
                labels = sorted(self._target_label(key) for key in related)
                through = (
                    "Not included: calls that may end up here through a related class or "
                    f"interface, recorded as {enumerate_names(labels, 10)}."
                )
                note = f"{note} {through}" if note else through
            others = [key for key in others if key not in related and key not in targets]
            if others:
                labels = sorted({self._target_label(key) for key in others})
                left_out = f"Not included, but possibly also meant: {enumerate_names(labels, 10)}."
                note = f"{note} {left_out}" if note else left_out
            return TargetMatch(sorted({self._target_label(key) for key in targets}), note)

    def _related_targets(self, wanted: TargetName, targets: list[str]) -> set[str]:
        """Keys of other targets that may run the same members.

        A call is recorded under the type of the variable, so a call to Factory:Get can be
        recorded as IFactory:Get. For a method, that concerns its supertypes and subtypes;
        for a class as a whole, everything called on its supertypes.
        """
        supertypes: dict[str, list[str]] = {}
        for data in self._files.values():
            supertypes.update(data.declared_types())
        if targets:
            owners = {key.partition(":")[0] for key in targets}
        else:
            owners = {t for t in supertypes if f".{t}".endswith(f".{wanted.owner}")}
        subtypes: dict[str, list[str]] = {}
        for name, parents in supertypes.items():
            for parent in parents:
                subtypes.setdefault(parent, []).append(name)

        related: set[str] = set()
        for owner in owners:
            ancestors = _reachable(owner, supertypes)
            members = {key.partition(":")[2] for key in targets if key.startswith(f"{owner}:")}
            if wanted.member:
                members.add(wanted.member)
            for name in ancestors | _reachable(owner, subtypes):
                related.update(f"{name}:{member}" for member in members)
            if not wanted.member and wanted.owner in (owner, owner.rpartition(".")[2]):
                related.update(k for k in self._by_target if k.partition(":")[0] in ancestors)
        return {key for key in related if key in self._by_target and ":" in key} - set(targets)

    def _match_targets(self, wanted: TargetName) -> tuple[list[str], list[str]]:
        """Keys of the targets with exactly this name, and of those that end with it."""
        text = wanted.text
        exact: list[str] = []
        loose: list[str] = []
        if not text:
            return exact, loose
        needle = text.rpartition("/")[2]  # without slashes: those may differ in the key
        for key in self._by_target:
            if needle not in key:
                continue
            target = normalize(key)
            if target == text:
                exact.append(key)
            elif "/" in target:
                if target.endswith(f"/{text}"):
                    loose.append(key)
            elif ":" in target and not wanted.member:
                owner, _, member = target.partition(":")
                if owner == text:
                    exact.append(key)
                elif owner.endswith(f".{text}") or (member == text and not wanted.is_class_file):
                    loose.append(key)
            elif target.endswith(f".{text}") and not self._is_run_only(key):
                loose.append(key)  # not for RUN: "p" is not the end of the name "order.p"
        return exact, loose

    def _match_shorter_targets(
        self, wanted: TargetName, programs: list[str]
    ) -> tuple[list[str], list[str]]:
        """Keys of the targets that are only the end of the wanted name, such as RUN order.p.

        They are certain if that shorter name can only mean one of programs.
        """
        certain: list[str] = []
        uncertain: list[str] = []
        if "/" in wanted.owner:
            separator = "/"
        elif programs and all(normalize(program).endswith(".cls") for program in programs):
            separator = "."
        else:
            return certain, uncertain
        for shorter in shorter_names(wanted.owner, separator):
            keys, _ = self._match_targets(TargetName(shorter, shorter, wanted.member))
            if keys:
                fitting = self._programs_named(shorter)
                is_certain = bool(fitting) and set(fitting) <= set(programs)
                (certain if is_certain else uncertain).extend(keys)
        return certain, uncertain

    def _is_run_only(self, key: str) -> bool:
        entries = chain.from_iterable(self._by_target[key].values())
        return all(entry.xref_type == "RUN" for entry in entries)

    def _target_label(self, key: str) -> str:
        """A target as written in the source code (its first occurrence)."""
        entries = next(iter(self._by_target[key].values()))
        return extract_call_target(entries[0]) or key

    def _uncalled_note(self, name: str, wanted: TargetName, programs: list[str]) -> str:
        """Tell what is known about a name that no call target fits, or raise."""
        member = wanted.member
        declared_name = member or wanted.owner
        declarations = [
            entry
            for data in self._files.values()
            for entry in data.declared().get(declared_name, ())
            # without member a constructor is just the class, which programs covers
            if (entry.program in programs if member else entry.xref_type != "CONSTRUCTOR")
        ]
        known: list[str] = []
        if programs and not member:
            known.append(f"is a known program or class ({enumerate_names(programs)})")
        if declarations:
            spellings = {same_spelling(entry.file_name): entry.file_name for entry in declarations}
            files = sorted(spellings.values())
            types = sorted({entry.xref_type for entry in declarations})
            known.append(f"is declared as {'/'.join(types)} in {enumerate_names(files)}")
        if not known:
            hint = self._empty_hint()
            if programs:
                hint = (
                    f"{enumerate_names(programs)} is indexed, but declares no method "
                    f"{member!r}; it may be inherited."
                )
            raise UnknownNameError("call target", name, self._suggest_targets(name), hint)
        note = (
            f"{name!r} {' and '.join(known)}, but the index has no calls to it. This is no proof "
            "of disuse: dynamic calls are unknown, and a call through an interface or base class "
            "is recorded under that type."
        )
        if any(entry.xref_type.endswith("FUNCTION") for entry in declarations):
            note += " XREF files normally do not record calls to user-defined functions."
        return note

    def _suggest_targets(self, name: str) -> list[str]:
        # suggestion -> target that holds its spelling, if that is needed
        known: dict[str, str | None] = {}
        for data in self._files.values():
            for entries in data.declared().values():
                known[extract_declared_name(entries[0]) or ""] = None
        known.update(dict.fromkeys(self._by_program))
        for key in self._by_target:
            if ":" in key and "/" not in key:
                known[key.partition(":")[0]] = key  # a class of which only members are called
        known.update({key: key for key in self._by_target})
        result: list[str] = []
        for suggestion in suggest(name, known):
            key = known[suggestion]
            if key is None:
                result.append(suggestion)
            else:
                label = self._target_label(key)
                result.append(label if key == suggestion else label.partition(":")[0])
        return list(dict.fromkeys(result))

    def get_program_entries(self, program: str, xref_type: str | None = None) -> list[XrefEntry]:
        with self._lock:
            entries = chain.from_iterable(self._by_program.get(program, {}).values())
            if xref_type:
                wanted = xref_type.upper()
                return [e for e in entries if e.xref_type == wanted]
            return list(entries)

    def find_table_usage(self, table: str, field_name: str | None = None) -> list[XrefEntry]:
        key = table.lower() if field_name is None else _table_field_key(table, field_name)
        index = self._by_table if field_name is None else self._by_table_field
        with self._lock:
            return list(chain.from_iterable(index.get(key, {}).values()))

    def find_callers(self, *targets: str) -> list[str]:
        """Programs that call one of targets, directly or in one of their include files."""
        return list(dict.fromkeys(entry.program for _, entry in self._calls_to(targets)))

    def find_call_sites(self, *targets: str) -> list[CallSite]:
        """Places where one of targets is called, those that affect the most programs first."""
        sites: dict[tuple[str, int, str], tuple[str, set[str], set[str]]] = {}
        for target, entry in self._calls_to(targets):
            # the compiler may report one file in different casings on Windows
            key = (os.path.normcase(entry.file_name), entry.line_number, entry.xref_type)
            _, programs, called = sites.setdefault(key, (entry.file_name, set(), set()))
            programs.add(entry.program)
            called.add(target)
        result = [
            CallSite(file_name, line_number, xref_type, sorted(programs), sorted(called))
            for (_, line_number, xref_type), (file_name, programs, called) in sites.items()
        ]
        result.sort(key=lambda s: (-len(s.programs), s.file_name, s.line_number, s.xref_type))
        return result

    def _calls_to(self, targets: Iterable[str]) -> list[tuple[str, XrefEntry]]:
        """The calls to each target, with that target as it was given."""
        with self._lock:
            return [
                (target, entry)
                for target in targets
                for entry in chain.from_iterable(self._by_target.get(target.lower(), {}).values())
            ]

    def find_callees(self, program: str) -> list[str]:
        with self._lock:
            return list(dict.fromkeys(chain.from_iterable(self._calls.get(program, {}).values())))

    def get_includes(self, program: str) -> list[str]:
        with self._lock:
            return list(
                dict.fromkeys(chain.from_iterable(self._includes.get(program, {}).values()))
            )

    def search(
        self, text: str, xref_type: str | None = None, limit: int | None = None
    ) -> list[XrefEntry]:
        """Case-insensitive substring search in program name, source name and detail.

        Stops as soon as `limit` matches are found.
        """
        needle = text.lower()
        wanted_type = xref_type.upper() if xref_type else None
        with self._lock:
            return list(islice(self._search(needle, wanted_type), limit))

    def _search(self, needle: str, wanted_type: str | None) -> Iterator[XrefEntry]:
        for data in self._files.values():
            name_hits = {name for name, lowered in data.lower_names.items() if needle in lowered}
            if name_hits:
                if name_hits >= data.by_program.keys():
                    candidates: Iterable[XrefEntry] = data.entries
                else:
                    detail_hits = set(data.detail_matches(needle))
                    candidates = (
                        e
                        for i, e in enumerate(data.entries)
                        if e.program in name_hits or e.source_name in name_hits or i in detail_hits
                    )
            else:
                candidates = (data.entries[i] for i in data.detail_matches(needle))
            for entry in candidates:
                if wanted_type is None or entry.xref_type == wanted_type:
                    yield entry


def _read_text(key: str, encoding: str) -> str | None:
    try:
        with open(key, encoding=encoding, errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def _is_below(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:  # different drives on Windows
        return False
