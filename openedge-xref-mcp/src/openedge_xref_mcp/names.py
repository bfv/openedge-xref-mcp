"""Matching of the names that clients use against the names in the index.

The compiler writes a program as the path it was compiled with, such as
"./src/app/Order.cls" or "C:\\dev\\src/app\\order.p", but a client usually knows it
as "app/Order.cls", "app.Order" or just "Order". Names are compared without regard to
case and kind of slash, and only on whole path (or package) segments.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from difflib import get_close_matches
from os.path import commonprefix
from typing import NamedTuple

MAX_SUGGESTIONS = 5
MAX_CANDIDATES = 20
"""Most candidates listed for an ambiguous name."""
_SIMILARITY = 0.7
_MIN_SUBSTRING = 3  # shorter names are contained in almost everything


class NameLookupError(ValueError):
    """A name cannot be resolved; the message tells the client how to go on."""


class UnknownNameError(NameLookupError):
    def __init__(self, kind: str, name: str, suggestions: Sequence[str], hint: str = "") -> None:
        self.suggestions = list(suggestions)
        message = f"Unknown {kind} {name!r}: nothing in the index has this name."
        if hint:
            message += f" {hint}"
        if suggestions:
            message += " Similar names:" + _bullets(suggestions)
        else:
            message += " There are no similar names either; try search_xref."
        super().__init__(message)


class AmbiguousNameError(NameLookupError):
    def __init__(self, name: str, candidates: Sequence[str]) -> None:
        self.candidates = list(candidates)
        shown = self.candidates[:MAX_CANDIDATES]
        message = (
            f"Ambiguous program {name!r}: it fits {len(candidates)} programs. "
            "Call again with one of these names:" + _bullets(shown)
        )
        if len(candidates) > len(shown):
            message += f"\n(and {len(candidates) - len(shown)} more; give a longer path)"
        super().__init__(message)


def _bullets(names: Iterable[str]) -> str:
    return "".join(f"\n- {name}" for name in names)


def enumerate_names(names: Sequence[str], limit: int = MAX_SUGGESTIONS) -> str:
    """A bounded, comma separated list for use in a sentence."""
    text = ", ".join(names[:limit])
    return f"{text} and {len(names) - limit} more" if len(names) > limit else text


def same_spelling(name: str) -> str:
    """Key under which spellings of one full name are equal."""
    return name.strip().replace("\\", "/").lower()


def normalize(name: str) -> str:
    """same_spelling() without a leading "./" or "/", to compare the end of a path."""
    path = same_spelling(name)
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def program_paths(name: str) -> tuple[str, ...]:
    """The normalized path ends that name may stand for: a file, or else a class."""
    path = normalize(name)
    if not path:
        return ()
    class_path = path.removesuffix(".cls")
    if "/" not in class_path:
        class_path = class_path.replace(".", "/")
    return tuple(dict.fromkeys((path, f"{class_path}.cls")))


def path_ends_with(path: str, ends: Iterable[str]) -> bool:
    """Whether a normalized path is, or ends with, one of ends on a segment boundary."""
    return any(path == end or path.endswith(f"/{end}") for end in ends)


class TargetName(NamedTuple):
    """A call target split in its class or procedure and, for a class, a member."""

    source: str
    """The class or procedure as it was given."""
    owner: str
    """source normalized; a class given as file ("app/Order.cls") as class ("app.order")."""
    member: str
    """Lowercase; empty if there is none."""

    @property
    def text(self) -> str:
        return f"{self.owner}:{self.member}" if self.member else self.owner

    @property
    def is_class_file(self) -> bool:
        return self.source.lower().endswith(".cls")

    @classmethod
    def parse(cls, name: str) -> TargetName:
        source, colon, member = name.strip().rpartition(":")
        if not colon or "/" in normalize(member):  # no member, or the colon of a drive letter
            source, member = name.strip(), ""
        owner = normalize(source)
        if owner.endswith(".cls"):
            owner = owner.removesuffix(".cls").replace("/", ".")
        return cls(source, owner, member.lower())


def shorter_names(name: str, separator: str) -> list[str]:
    """The name without its first segment, without its first two, and so on."""
    parts = name.split(separator)
    return [separator.join(parts[i:]) for i in range(1, len(parts))]


def _stem(name: str) -> str:
    """The most telling part of a name: the member, file or class, without extension."""
    last = normalize(name).rpartition("/")[2].rpartition(":")[2]
    for extension in (".cls", ".p", ".w", ".i", ".r"):
        if last.endswith(extension):
            return last.removesuffix(extension)
    return last.rpartition(".")[2]


def suggest(name: str, known: Iterable[str]) -> list[str]:
    """The few known names that look most like name, best first."""
    wanted = _stem(name)
    if not wanted:
        return []
    by_stem: dict[str, list[str]] = {}
    for candidate in known:
        by_stem.setdefault(_stem(candidate), []).append(candidate)
    stems = [wanted] if wanted in by_stem else []
    stems += get_close_matches(wanted, by_stem, n=MAX_SUGGESTIONS, cutoff=_SIMILARITY)
    if len(wanted) >= _MIN_SUBSTRING:
        stems += sorted((stem for stem in by_stem if wanted in stem), key=lambda s: (len(s), s))
    reversed_name = normalize(name)[::-1]

    def rank(candidate: str) -> tuple[int, str]:
        # names with the same stem: prefer those whose path or package agrees too
        common = commonprefix([normalize(candidate)[::-1], reversed_name])
        return -len(common), candidate

    result: list[str] = []
    for stem in dict.fromkeys(stems):
        result += sorted(by_stem[stem], key=rank)
        if len(result) >= MAX_SUGGESTIONS:
            break
    return result[:MAX_SUGGESTIONS]
