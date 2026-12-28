"""GitHub Copilot CLI local summaries and event metadata."""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from ..domain import Provider, Session, compact_title, valid_id
from .cache import MetadataScan, recent_transcripts, source_file
from .records import (
    SAMPLE_BYTES,
    message_text,
    read_database,
    sampled_records,
    text,
    timestamp,
)

try:
    import yaml
except ImportError:  # Declared in plugin.toml; without it, session names are just less exact.
    yaml = None

SUMMARY_DATABASE = "session-store.db"
WORKSPACE_FILE = "workspace.yaml"
USER_MESSAGE = "user.message"
MESSAGE_TYPES = (USER_MESSAGE, "assistant.message")
SESSION_START = "session.start"


@dataclass(frozen=True, slots=True)
class CopilotWorkspace:
    """The latest CLI metadata, including a name explicitly chosen by the user."""

    cwd: str = ""
    name: str = ""
    user_named: bool = False


@dataclass(frozen=True, slots=True)
class CopilotEvents:
    """Keep the original folder and prompt available when other metadata disappears."""

    cwd: str
    first_prompt: str
    updated: float


def copilot_sessions(
    home: Path, cancel: threading.Event, log: logging.Logger, scan: MetadataScan
) -> Iterator[Session]:
    """Only local CLI sessions with an events file can be resumed this way."""
    if yaml is None:
        log.warning("Install PyYAML for Copilot session names: pip install 'PyYAML>=6.0,<7'.")
    summaries = _saved_summaries(home / SUMMARY_DATABASE, log)
    read_workspace = partial(_read_workspace, log=log)
    paths = (
        path
        for path in (home / "session-state").glob("*/events.jsonl")
        if valid_id(path.parent.name)
    )
    for source in recent_transcripts(paths, cancel):
        if cancel.is_set():
            return
        session_id = source.path.parent.name
        events = scan.events.read(source, _read_events)
        if events is None:
            continue
        metadata = source_file(source.path.with_name(WORKSPACE_FILE))
        workspace = scan.workspaces.read(metadata, read_workspace) if metadata else None
        workspace = workspace or CopilotWorkspace()
        cwd = workspace.cwd or events.cwd
        if not cwd:
            continue
        chosen = workspace.name if workspace.user_named else ""
        title = chosen or summaries.get(session_id) or workspace.name or events.first_prompt
        yield Session(Provider.COPILOT, session_id, title, cwd, events.updated, home)


def _saved_summaries(database: Path, log: logging.Logger) -> dict[str, str]:
    if not database.is_file():
        return {}
    try:
        rows = read_database(database, "SELECT id, summary FROM sessions")
    except sqlite3.Error as exc:
        log.info("Copilot metadata unavailable; reading events: %s", exc)
        return {}
    return {text(row["id"]): text(row["summary"]) for row in rows}


def _read_events(path: Path, modified: float) -> CopilotEvents:
    """Read only the metadata supplied by the transcript itself."""
    cwd = ""
    first_prompt = ""
    last_message = 0.0
    for record in sampled_records(path):
        data = record.get("data")
        if not isinstance(data, dict):
            continue
        kind = record.get("type")
        if kind in MESSAGE_TYPES:
            last_message = max(last_message, timestamp(record.get("timestamp")))
        if kind == SESSION_START:
            cwd = cwd or _start_folder(data)
        elif kind == USER_MESSAGE and not first_prompt:
            first_prompt = message_text(data.get("content"))
    return CopilotEvents(cwd, compact_title(first_prompt), last_message or modified)


def _start_folder(data: dict[str, object]) -> str:
    context = data.get("context")
    return text(context.get("cwd")) if isinstance(context, dict) else ""


def _read_workspace(path: Path, _modified: float, log: logging.Logger) -> CopilotWorkspace:
    """Use a real YAML parser for quoted paths and multiline CLI session names."""
    if yaml is None:
        return CopilotWorkspace()
    try:
        with path.open("rb") as stream:
            content = stream.read(SAMPLE_BYTES + 1)
        if len(content) > SAMPLE_BYTES:
            return CopilotWorkspace()
        values = yaml.safe_load(content)
    except (ValueError, RecursionError, yaml.YAMLError) as exc:
        # Only the kind of error: PyYAML's message quotes the file, and so private names.
        log.info("Could not read Copilot workspace metadata: %s", type(exc).__name__)
        return CopilotWorkspace()
    if not isinstance(values, dict):
        return CopilotWorkspace()
    return CopilotWorkspace(
        cwd=text(values.get("cwd")),
        name=text(values.get("name")),
        user_named=values.get("user_named") is True,
    )
