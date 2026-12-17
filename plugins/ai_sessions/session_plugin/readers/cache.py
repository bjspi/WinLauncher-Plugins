"""Reuse extracted metadata between scans without retaining transcript records."""

from __future__ import annotations

import heapq
import stat
import threading
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Generic, TypeVar

if TYPE_CHECKING:
    from ..domain import Session
    from .copilot import CopilotEvents, CopilotWorkspace

T = TypeVar("T")

# Separate allowances keep one large history from displacing the other providers.
MAX_TRANSCRIPTS = 5_000


@dataclass(frozen=True, slots=True)
class SourceFile:
    """The same stat result selects recent files and validates cached metadata."""

    path: Path
    size: int
    modified_ns: int
    modified: float


def source_file(path: Path) -> SourceFile | None:
    """Missing, locked or non-regular files are reconsidered on the next scan."""
    try:
        info = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return SourceFile(path, info.st_size, info.st_mtime_ns, info.st_mtime)


def recent_transcripts(paths: Iterable[Path], cancel: threading.Event) -> list[SourceFile]:
    """Bound parsing before opening any transcript. A new write brings an old file back."""

    def candidates() -> Iterator[SourceFile]:
        for path in paths:
            if cancel.is_set():
                return
            source = source_file(path)
            if source is not None:
                yield source

    return heapq.nlargest(MAX_TRANSCRIPTS, candidates(), key=lambda f: (f.modified_ns, f.path))


@dataclass(frozen=True, slots=True)
class FileEntry(Generic[T]):
    """A successful read may also establish that a transcript should be skipped."""

    source: SourceFile
    value: T


@dataclass(slots=True)
class Metadata:
    """One completed scan. Separate file formats even when provider homes overlap."""

    claude: dict[Path, FileEntry[Session | None]] = field(default_factory=dict)
    rollouts: dict[Path, FileEntry[Session | None]] = field(default_factory=dict)
    titles: FileEntry[dict[str, str]] | None = None
    events: dict[Path, FileEntry[CopilotEvents]] = field(default_factory=dict)
    workspaces: dict[Path, FileEntry[CopilotWorkspace]] = field(default_factory=dict)


class FileCache(Generic[T]):
    """Carry forward only files encountered in this scan. Retry I/O failures next time."""

    def __init__(
        self,
        previous: dict[Path, FileEntry[T]],
        current: dict[Path, FileEntry[T]],
    ) -> None:
        self._previous = previous
        self._current = current

    def read(self, source: SourceFile, extract: Callable[[Path, float], T]) -> T | None:
        """Pass the file's modification time to readers as an activity fallback."""
        entry = self._previous.get(source.path)
        if entry and entry.source == source:
            self._current[entry.source.path] = entry
            return entry.value
        try:
            value = extract(source.path, source.modified)
        except OSError:
            return None
        if source_file(source.path) == source:
            self._current[source.path] = FileEntry(source, value)
        return value


class MetadataScan:
    """Build a replacement snapshot privately so cancellation leaves the old one intact."""

    def __init__(self, previous: Metadata) -> None:
        self.current = Metadata()
        self.claude = FileCache(previous.claude, self.current.claude)
        self.rollouts = FileCache(previous.rollouts, self.current.rollouts)
        self.previous_titles = previous.titles
        self.events = FileCache(previous.events, self.current.events)
        self.workspaces = FileCache(previous.workspaces, self.current.workspaces)
