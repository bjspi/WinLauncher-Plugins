"""Codex metadata index with a rollout fallback for older installations."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import replace
from functools import partial
from pathlib import Path

from ..domain import Provider, Session, compact_title, valid_id
from .cache import FileEntry, MetadataScan, recent_transcripts, source_file
from .records import plain_path, read_database, sampled_records, text, timestamp

DATABASE_PREFIX = "state_"
TITLE_INDEX_FILE = "session_index.jsonl"
SESSION_META_TYPE = "session_meta"
EXEC_SOURCE = "exec"
SUBAGENT_MARKER = "subagent"
TRANSIENT_DATABASE_ERRORS = ("SQLITE_BUSY", "SQLITE_LOCKED", "SQLITE_READONLY_RECOVERY")


def codex_sessions(
    home: Path, cancel: threading.Event, log: logging.Logger, scan: MetadataScan
) -> Iterator[Session]:
    """Use Codex's metadata database, falling back to rollouts on older versions."""
    database = _latest_database(home)
    rows = _thread_rows(database, log) if database else None
    if rows is None:
        yield from _rollout_sessions(home, cancel, scan)
    else:
        yield from _database_sessions(rows, home, cancel)


def _latest_database(home: Path) -> Path | None:
    """The state database of the newest schema; Codex numbers them in the file name."""
    versions = {
        int(path.stem.removeprefix(DATABASE_PREFIX)): path
        for path in home.glob(f"{DATABASE_PREFIX}*.sqlite")
        if path.stem.removeprefix(DATABASE_PREFIX).isdigit()
    }
    return versions[max(versions)] if versions else None


def _thread_rows(database: Path, log: logging.Logger) -> list[sqlite3.Row] | None:
    """Every active thread, or None when the database cannot answer."""
    try:
        columns = {row["name"] for row in read_database(database, "PRAGMA table_info(threads)")}
        title = "COALESCE(NULLIF(name, ''), title)" if "name" in columns else "title"
        return read_database(
            database,
            f"SELECT id, {title} AS title, cwd, updated_at, source, rollout_path FROM threads "
            "WHERE archived = 0",
        )
    except sqlite3.Error as exc:
        # A temporary lock should not trigger thousands of cold transcript reads.
        if getattr(exc, "sqlite_errorname", "").startswith(TRANSIENT_DATABASE_ERRORS):
            raise
        log.info("Codex metadata unavailable; reading rollouts: %s", exc)
        return None


def _database_sessions(
    rows: list[sqlite3.Row], home: Path, cancel: threading.Event
) -> Iterator[Session]:
    by_path: dict[Path, sqlite3.Row] = {}
    for row in rows:
        if cancel.is_set():
            return
        if _is_interactive(row["source"]):
            by_path[Path(text(row["rollout_path"]))] = row
    for source in recent_transcripts(by_path, cancel):
        if cancel.is_set():
            return
        row = by_path[source.path]
        yield Session(
            Provider.CODEX,
            text(row["id"]),
            text(row["title"]),
            plain_path(text(row["cwd"])),
            timestamp(row["updated_at"]) or source.modified,
            home,
        )


def _rollout_sessions(home: Path, cancel: threading.Event, scan: MetadataScan) -> Iterator[Session]:
    extract = partial(_rollout_session, home=home)
    sessions = []
    for source in recent_transcripts((home / "sessions").glob("**/*.jsonl"), cancel):
        if cancel.is_set():
            return
        session = scan.rollouts.read(source, extract)
        if session is not None and valid_id(session.id):
            sessions.append(session)
    ids = {session.id for session in sessions}
    titles = _index_titles(home / TITLE_INDEX_FILE, ids, cancel, scan)
    for session in sessions:
        yield replace(session, title=titles.get(session.id, ""))


def _rollout_session(path: Path, modified: float, home: Path) -> Session | None:
    """Names belong to the separate index and can change independently."""
    payload = _session_metadata(path)
    if payload is None or not _is_interactive(payload.get("source")):
        return None
    session_id = text(payload.get("id")) or text(payload.get("session_id"))
    return Session(
        Provider.CODEX, session_id, "", plain_path(text(payload.get("cwd"))), modified, home
    )


def _session_metadata(path: Path) -> dict[str, object] | None:
    for record in sampled_records(path):
        if record.get("type") == SESSION_META_TYPE:
            payload = record.get("payload")
            return payload if isinstance(payload, dict) else None
    return None


def _is_interactive(source: object) -> bool:
    """Batch runs and subagents, whose source is a mapping or its JSON text, don't count."""
    if isinstance(source, dict):
        return False
    return source != EXEC_SOURCE and SUBAGENT_MARKER not in text(source)


def _index_titles(
    path: Path, ids: set[str], cancel: threading.Event, scan: MetadataScan
) -> dict[str, str]:
    """Retain names only for selected rollouts, including known missing names."""
    source = source_file(path)
    if not ids or source is None:
        return {}
    previous = scan.previous_titles
    if previous and previous.source == source and previous.value.keys() == ids:
        scan.current.titles = previous
        return previous.value
    try:
        titles = _read_titles(path, ids, cancel)
    except OSError:
        return {}
    if not cancel.is_set() and source_file(path) == source:
        scan.current.titles = FileEntry(source, titles)
    return titles


def _read_titles(path: Path, ids: set[str], cancel: threading.Event) -> dict[str, str]:
    """Read the append-only name index; the latest entry for an id wins."""
    titles = dict.fromkeys(ids, "")
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if cancel.is_set():
                break
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and text(record.get("id")) in ids:
                titles[record["id"]] = compact_title(text(record.get("thread_name")))
    return titles
