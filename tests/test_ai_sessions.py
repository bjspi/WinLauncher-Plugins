"""Real host loading, local metadata formats, exclusions and safe terminal resume."""

from __future__ import annotations

import base64
import importlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from winlauncher.plugins.api import PluginContext, PluginError, PluginItem
from winlauncher.plugins.host import PluginHost
from winlauncher.plugins.registry import discover_plugins
from winlauncher.plugins.search import plugin_query

PLUGINS = Path(__file__).resolve().parent.parent / "plugins"
FOUND = discover_plugins([PLUGINS])
PLUGIN = next(plugin for plugin in FOUND.plugins if plugin.id == "ai_sessions")
entry = sys.modules[type(PLUGIN).__module__]
package_name = entry._implementation.__name__
application = importlib.import_module(package_name + ".application")
domain = importlib.import_module(package_name + ".domain")
exclusions = importlib.import_module(package_name + ".exclusions")
terminal = importlib.import_module(package_name + ".terminal")
cache = importlib.import_module(package_name + ".readers.cache")
copilot = importlib.import_module(package_name + ".readers.copilot")
records = importlib.import_module(package_name + ".readers.records")
SESSION_ID = "01a18779-4b8b-7f50-9473-de3ca09ee959"
OTHER_ID = "a8a3bd94-458b-421d-b060-becba4b573b6"
SHELL_TIMEOUT_SECONDS = 60


def write_records(path: Path, records: list[object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")


class SessionTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.plugin = type(PLUGIN)()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.context = PluginContext(
            self.root,
            {
                **{option.key: option.default for option in PLUGIN.options},
                **{f"{p.value}_home": str(self.root / p.value) for p in domain.Provider},
            },
        )

    def claude_transcript(self, session_id: str = SESSION_ID) -> Path:
        path = self.root / "claude" / "projects" / "project" / f"{session_id}.jsonl"
        write_records(
            path,
            [
                {
                    "type": "user",
                    "cwd": str(self.root),
                    "sessionId": session_id,
                    "message": {"content": [{"type": "text", "text": "Fix launch bug"}]},
                },
                {"type": "ai-title", "aiTitle": "Automatic title", "sessionId": session_id},
                {
                    "type": "custom-title",
                    "customTitle": "My launcher session",
                    "sessionId": session_id,
                },
            ],
        )
        return path


class DiscoveryTest(SessionTestCase):
    def test_implementation_loads_in_isolation_without_changing_import_paths(self) -> None:
        paths = list(sys.path)
        found = discover_plugins([PLUGINS])
        self.assertEqual(found.problems, [])
        other = next(plugin for plugin in found.plugins if plugin.id == PLUGIN.id)
        other_entry = sys.modules[type(other).__module__]
        self.assertNotEqual(entry._implementation.__name__, other_entry._implementation.__name__)
        self.assertEqual(sys.path, paths)

    def test_routes_icons_manifest_and_host_search(self) -> None:
        self.assertEqual(FOUND.problems, [])
        self.assertEqual(FOUND.sources[PLUGIN.id].version, "1.2.2")
        self.assertEqual({route.id for route in PLUGIN.routes}, {p.value for p in domain.Provider})
        icons = {
            application.session_item(
                domain.Session(provider, SESSION_ID, "Test", str(self.root), 1, self.root)
            ).icon
            for provider in domain.Provider
        }
        self.assertEqual(len(icons), 3)
        self.assertTrue(all(Path(icon).is_file() for icon in icons))
        self.claude_transcript()
        host = PluginHost(FOUND, self.root / "host")
        config = replace(host.default_config(PLUGIN), options=dict(self.context.options))
        state = host.refresh(PLUGIN.id, config)
        self.assertFalse(state.error)
        query = plugin_query("@claude launcher", host.keywords([config]))
        self.assertIsNotNone(query)
        result = host.search(query, [config], 10)
        self.assertEqual([hit.item.key for hit in result.hits], [f"claude:{SESSION_ID}"])
        other_query = plugin_query("@codex launcher", host.keywords([config]))
        self.assertEqual(host.search(other_query, [config], 10).hits, [])


class ActivityChipTest(SessionTestCase):
    def item_chips(self, updated: float) -> list[str]:
        session = domain.Session(
            domain.Provider.CODEX, SESSION_ID, "Name", str(self.root), updated, self.root
        )
        return [chip.text for chip in application.session_item(session).chips]

    def test_row_shows_the_last_activity_in_local_time(self) -> None:
        updated = datetime(2020, 11, 4, 13, 9).timestamp()
        self.assertEqual(self.item_chips(updated), ["2020-11-04 13:09"])

    def test_today_and_yesterday_are_named_by_calendar_day(self) -> None:
        today = date(2026, 11, 4)
        for moment, label in [
            (datetime(2026, 11, 4, 0, 1), "Today 00:01"),
            (datetime(2026, 11, 3, 23, 59), "Yesterday 23:59"),
            (datetime(2026, 11, 3, 0, 0), "Yesterday 00:00"),
            (datetime(2026, 11, 2, 23, 59), "2026-11-02 23:59"),
            (datetime(2026, 11, 5, 8, 0), "2026-11-05 08:00"),  # A clock that ran ahead.
        ]:
            with self.subTest(moment=moment):
                self.assertEqual(application.activity_label(moment, today), label)

    def test_unknown_or_absurd_activity_shows_no_chip_and_keeps_the_item(self) -> None:
        self.assertEqual(self.item_chips(0.0), [])
        self.assertEqual(self.item_chips(1e30), [])


class ReadersTest(SessionTestCase):
    def test_missing_installations_and_corrupt_provider_do_not_stop_others(self) -> None:
        with patch.object(terminal.shutil, "which", return_value=None) as lookup:
            self.assertEqual(list(self.plugin.refresh(self.context)), [])
            self.claude_transcript()
            broken = self.root / "codex" / "state_5.sqlite"
            broken.parent.mkdir()
            broken.write_bytes(b"broken database")
            items = list(self.plugin.refresh(self.context))
        self.assertEqual([item.key for item in items], [f"claude:{SESSION_ID}"])
        lookup.assert_not_called()

    def test_claude_titles_malformed_lines_and_subagent_exclusion(self) -> None:
        path = self.claude_transcript()
        with path.open("a", encoding="utf-8") as stream:
            stream.write('{"type":')
        nested = path.parent / "subagents" / f"{OTHER_ID}.jsonl"
        write_records(nested, [{"type": "user", "cwd": str(self.root)}])
        sidechain = path.with_name(f"{OTHER_ID}.jsonl")
        write_records(sidechain, [{"type": "user", "cwd": str(self.root), "isSidechain": True}])
        found = self.plugin.current_sessions(self.context)
        self.assertEqual(len(found), 1)
        self.assertEqual((found[0].id, found[0].title), (SESSION_ID, "My launcher session"))

    def test_claude_reads_a_recent_title_after_large_tool_output(self) -> None:
        path = self.claude_transcript()
        with path.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps({"type": "assistant", "content": "x" * records.SAMPLE_BYTES * 4}) + "\n"
            )
            stream.write(
                json.dumps({"type": "custom-title", "customTitle": "Renamed recently"}) + "\n"
            )
        self.assertEqual(self.plugin.current_sessions(self.context)[0].title, "Renamed recently")

    def test_a_record_in_the_middle_of_a_file_two_samples_cover_is_kept(self) -> None:
        path = self.root / "transcript.jsonl"
        sizes = (records.SAMPLE_BYTES - 1000, 3000, 10)  # The second crosses the boundary.
        write_records(path, [{"n": n, "text": "x" * size} for n, size in enumerate(sizes)])
        self.assertEqual([r["n"] for r in records.sampled_records(path)], [0, 1, 2])

    def test_absurd_records_are_skipped_not_raised(self) -> None:
        path = self.root / "transcript.jsonl"
        path.write_text("[" * 100_000 + '\n{"n": 1}\n', encoding="utf-8")
        self.assertEqual(list(records.sampled_records(path)), [{"n": 1}])
        for absurd in (10**400, float("inf"), float("nan")):
            self.assertEqual(records.timestamp(absurd), 0.0)

    def test_claude_lists_the_project_the_transcript_belongs_to(self) -> None:
        project, below = self.root / "app", self.root / "app" / "docs"
        folder = "".join(c if c.isascii() and c.isalnum() else "-" for c in str(project))
        path = self.root / "claude" / "projects" / folder / f"{SESSION_ID}.jsonl"
        message = {"type": "user", "message": {"content": "Hello"}}
        write_records(path, [{**message, "cwd": str(project)}, {**message, "cwd": str(below)}])
        (session,) = self.plugin.current_sessions(self.context)
        self.assertEqual(session.cwd, str(project))

    def test_the_newest_copy_of_a_session_counts(self) -> None:
        older = self.claude_transcript()
        newer = self.root / "claude" / "projects" / "copy" / older.name
        entry = {"type": "user", "cwd": str(self.root), "message": {"content": "Hello"}}
        write_records(older, [{**entry, "timestamp": "2026-01-01T00:00:00Z"}])
        write_records(newer, [{**entry, "timestamp": "2026-02-01T00:00:00Z"}])
        os.utime(older, (1, 1))  # Read last, so it must not replace the newer one.
        (session,) = self.plugin.current_sessions(self.context)
        self.assertEqual(session.updated, records.timestamp("2026-02-01T00:00:00Z"))

    def test_claude_title_skips_injected_context_and_slash_commands(self) -> None:
        path = self.root / "claude" / "projects" / "project" / f"{SESSION_ID}.jsonl"
        write_records(
            path,
            [
                {
                    "type": "user",
                    "cwd": str(self.root),
                    "isMeta": True,
                    "message": {"content": "<local-command-caveat>Caveat</local-command-caveat>"},
                },
                {"type": "user", "message": {"content": "<command-name>/usage</command-name>"}},
                {"type": "user", "message": {"content": "The real question"}},
            ],
        )
        self.assertEqual(self.plugin.current_sessions(self.context)[0].title, "The real question")

    def test_claude_ignores_non_interactive_runs_and_transcripts_without_messages(self) -> None:
        folder = self.root / "claude" / "projects" / "project"
        write_records(
            folder / f"{SESSION_ID}.jsonl",
            [
                {
                    "type": "user",
                    "cwd": str(self.root),
                    "entrypoint": "sdk-cli",
                    "message": {"content": "Scripted"},
                }
            ],
        )
        write_records(
            folder / f"{OTHER_ID}.jsonl", [{"type": "permission-mode", "cwd": str(self.root)}]
        )
        self.assertEqual(self.plugin.current_sessions(self.context), [])

    def test_long_path_prefix_never_reaches_the_project_folder(self) -> None:
        self.assertEqual(records.plain_path("\\\\?\\D:\\Project"), "D:\\Project")
        self.assertEqual(records.plain_path("\\\\?\\UNC\\server\\share"), "\\\\server\\share")
        self.assertEqual(records.plain_path("D:\\Project"), "D:\\Project")
        home = self.root / "codex"
        write_records(
            home / "sessions" / "rollout.jsonl",
            [
                {
                    "type": "session_meta",
                    "payload": {"id": SESSION_ID, "cwd": "\\\\?\\D:\\Project", "source": "cli"},
                }
            ],
        )
        found = self.plugin.current_sessions(self.context)
        self.assertEqual(found[0].cwd, "D:\\Project")

    def test_codex_database_ignores_archived_and_internal_threads(self) -> None:
        home = self.root / "codex"
        home.mkdir()
        rollout = home / "rollout.jsonl"
        rollout.write_text("", encoding="utf-8")
        with closing(sqlite3.connect(home / "state_5.sqlite")) as database, database:
            database.execute(
                "CREATE TABLE threads (id TEXT, title TEXT, cwd TEXT, updated_at INTEGER, "
                "source TEXT, rollout_path TEXT, archived INTEGER)"
            )
            for source, archived, title in [
                ("cli", 0, "My Codex session"),
                ("cli", 1, "Archived"),
                ('{"subagent": {}}', 0, "Subagent"),
                ("exec", 0, "Batch job"),
            ]:
                database.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (SESSION_ID, title, str(self.root), 123, source, str(rollout), archived),
                )
        found = self.plugin.current_sessions(self.context)
        self.assertEqual([session.title for session in found], ["My Codex session"])
        self.assertEqual(found[0].updated, 123)
        with closing(sqlite3.connect(home / "state_5.sqlite")) as database, database:
            database.execute("ALTER TABLE threads ADD COLUMN name TEXT")
            database.execute("UPDATE threads SET name = 'Chosen Codex name'")
        found = self.plugin.current_sessions(self.context)
        self.assertEqual([session.title for session in found], ["Chosen Codex name"])

    def test_codex_rollout_fallback_and_last_index_title_wins(self) -> None:
        home = self.root / "codex"
        path = home / "sessions" / "2026" / "11" / "rollout.jsonl"
        write_records(
            path,
            [
                {
                    "type": "session_meta",
                    "payload": {"id": SESSION_ID, "cwd": str(self.root), "source": "cli"},
                }
            ],
        )
        write_records(
            home / "session_index.jsonl",
            [
                {"id": SESSION_ID, "thread_name": "Old name"},
                {"id": SESSION_ID, "thread_name": "Current name"},
            ],
        )
        (home / "state_8.sqlite").write_bytes(b"not a database")
        found = self.plugin.current_sessions(self.context)
        self.assertEqual([session.title for session in found], ["Current name"])

    def test_copilot_uses_summary_and_falls_back_to_first_prompt(self) -> None:
        home = self.root / "copilot"
        write_records(
            home / "session-state" / SESSION_ID / "events.jsonl",
            [
                {
                    "type": "session.start",
                    "data": {"sessionId": SESSION_ID, "context": {"cwd": str(self.root)}},
                },
                {"type": "user.message", "data": {"content": "First prompt"}},
            ],
        )
        found = self.plugin.current_sessions(self.context)
        self.assertEqual(found[0].title, "First prompt")
        with closing(sqlite3.connect(home / "session-store.db")) as database, database:
            database.execute("CREATE TABLE sessions (id TEXT, summary TEXT)")
            database.execute("INSERT INTO sessions VALUES (?, ?)", (SESSION_ID, "Saved summary"))
            database.execute(
                "INSERT INTO sessions VALUES (?, ?)", (OTHER_ID, "No local transcript")
            )
        found = self.plugin.current_sessions(self.context)
        self.assertEqual([session.title for session in found], ["Saved summary"])
        workspace = home / "session-state" / SESSION_ID / "workspace.yaml"
        workspace.write_text(
            "name: |-\n  My chosen name\n  Second line\nuser_named: true\n"
            + "cwd: "
            + json.dumps(str(self.root / "renamed project"))
            + "\n",
            encoding="utf-8",
        )
        found = self.plugin.current_sessions(self.context)
        self.assertEqual(found[0].title, "My chosen name\nSecond line")
        self.assertEqual(found[0].cwd, str(self.root / "renamed project"))

    def test_copilot_corrupt_yaml_falls_back_to_events(self) -> None:
        home = self.root / "copilot"
        folder = home / "session-state" / SESSION_ID
        write_records(
            folder / "events.jsonl",
            [
                {"type": "session.start", "data": {"context": {"cwd": str(self.root)}}},
                {"type": "user.message", "data": {"content": "Fallback title"}},
            ],
        )
        workspace = folder / "workspace.yaml"
        workspace.write_text("name: [\n", encoding="utf-8")
        found = self.plugin.current_sessions(self.context)
        self.assertEqual(found[0].title, "Fallback title")
        workspace.write_text("name: 'Custom name'\n", encoding="utf-8")
        with patch.object(copilot, "yaml", None):
            found = self.plugin.current_sessions(self.context)
        self.assertEqual(found[0].title, "Fallback title")

    def test_cancelled_refresh_returns_without_reading_sessions(self) -> None:
        self.context.cancel.set()
        self.assertEqual(list(self.plugin.refresh(self.context)), [])


class MetadataCacheTest(SessionTestCase):
    def test_disabled_provider_is_forgotten(self) -> None:
        path = self.claude_transcript()
        self.plugin.current_sessions(self.context)
        disabled = replace(self.context, options={**self.context.options, "claude": False})
        self.assertEqual(self.plugin.current_sessions(disabled), [])
        with patch.object(records, "_samples", wraps=records._samples) as samples:
            self.plugin.current_sessions(self.context)
            samples.assert_called_once_with(path)

    def test_cancelled_codex_title_index_does_not_keep_partial_names(self) -> None:
        home = self.root / "codex"
        write_records(
            home / "sessions" / "rollout.jsonl",
            [{"type": "session_meta", "payload": {"id": SESSION_ID, "cwd": "here"}}],
        )
        self.plugin.current_sessions(self.context)
        write_records(
            home / "session_index.jsonl",
            [
                {"id": SESSION_ID, "thread_name": "First"},
                {"id": SESSION_ID, "thread_name": "Latest"},
            ],
        )
        parse = json.loads

        def cancel_after_first_line(line: str) -> object:
            self.context.cancel.set()
            return parse(line)

        with patch.object(json, "loads", side_effect=cancel_after_first_line):
            self.assertEqual(list(self.plugin.refresh(self.context)), [])
        self.context.cancel.clear()
        self.assertEqual(self.plugin.current_sessions(self.context)[0].title, "Latest")

    def test_locked_codex_database_does_not_trigger_a_cold_rollout_scan(self) -> None:
        self.claude_transcript()
        home = self.root / "codex"
        write_records(home / "sessions" / "rollout.jsonl", [{"type": "session_meta"}])
        with closing(sqlite3.connect(home / "state_5.sqlite")) as db:
            db.execute("BEGIN EXCLUSIVE")
            with (
                patch.object(records, "SQLITE_TIMEOUT_SECONDS", 0),
                patch.object(records, "_samples", wraps=records._samples) as samples,
                self.assertLogs(self.context.log, level="WARNING"),
            ):
                self.assertEqual(len(self.plugin.current_sessions(self.context)), 1)
                samples.assert_called_once()

    def test_limit_is_per_provider_and_codex_names_follow_selected_rollouts(self) -> None:
        self.claude_transcript()
        home = self.root / "codex"
        first = home / "sessions" / "first.jsonl"
        second = home / "sessions" / "second.jsonl"
        for path, session_id in [(first, SESSION_ID), (second, OTHER_ID)]:
            write_records(
                path, [{"type": "session_meta", "payload": {"id": session_id, "cwd": "here"}}]
            )
        write_records(
            home / "session_index.jsonl",
            [
                {"id": SESSION_ID, "thread_name": "First"},
                {"id": OTHER_ID, "thread_name": "Second"},
            ],
        )
        os.utime(first, (100, 100))
        os.utime(second, (200, 200))
        with patch.object(cache, "MAX_TRANSCRIPTS", 1):
            titles = {session.title for session in self.plugin.current_sessions(self.context)}
            self.assertEqual(titles, {"My launcher session", "Second"})
            os.utime(first, (300, 300))
            titles = {session.title for session in self.plugin.current_sessions(self.context)}
            self.assertEqual(titles, {"My launcher session", "First"})

    def test_file_changed_during_extraction_is_retried(self) -> None:
        transcript = self.claude_transcript()
        read = records._samples

        def append_title(path: Path) -> tuple[bytes, ...]:
            chunks = read(path)
            with path.open("a", encoding="utf-8") as stream:
                stream.write('{"type":"custom-title","customTitle":"After read"}\n')
            return chunks

        with patch.object(records, "_samples", side_effect=append_title):
            self.plugin.current_sessions(self.context)
        with patch.object(records, "_samples", wraps=read) as samples:
            self.assertEqual(self.plugin.current_sessions(self.context)[0].title, "After read")
            samples.assert_called_once_with(transcript)

    def test_old_transcripts_are_only_sampled_when_they_reenter_the_recent_set(self) -> None:
        older = self.claude_transcript()
        newer = self.claude_transcript(OTHER_ID)
        os.utime(older, (100, 100))
        os.utime(newer, (200, 200))
        with (
            patch.object(cache, "MAX_TRANSCRIPTS", 1),
            patch.object(records, "_samples", wraps=records._samples) as samples,
        ):
            self.assertEqual(self.plugin.current_sessions(self.context)[0].id, OTHER_ID)
            samples.assert_called_once_with(newer)
            samples.reset_mock()
            self.assertEqual(len(self.plugin.current_sessions(self.context)), 1)
            samples.assert_not_called()
            os.utime(older, (300, 300))
            self.assertEqual(self.plugin.current_sessions(self.context)[0].id, SESSION_ID)
            samples.assert_called_once_with(older)

    def test_only_new_or_changed_transcripts_are_sampled_even_for_hidden_sessions(self) -> None:
        path = self.claude_transcript()
        skipped = path.with_name(f"{OTHER_ID}.jsonl")
        write_records(skipped, [{"isSidechain": True}])
        hidden = replace(self.context, options={**self.context.options, "excluded_names": "*"})
        self.assertEqual(list(self.plugin.refresh(hidden)), [])

        with patch.object(records, "_samples", wraps=records._samples) as samples:
            self.assertEqual(len(list(self.plugin.refresh(self.context))), 1)
            samples.assert_not_called()
            modified = path.stat().st_mtime_ns
            with path.open("a", encoding="utf-8") as stream:
                stream.write('{"type":"custom-title","customTitle":"Edited"}\n')
            os.utime(path, ns=(modified, modified))
            self.assertEqual(list(self.plugin.refresh(self.context))[0].name, "Edited")
            samples.assert_called_once_with(path)

            samples.reset_mock()
            path.write_bytes(path.read_bytes().replace(b"Edited", b"Newest"))
            later = modified + 1_000_000  # A millisecond, with the size unchanged.
            os.utime(path, ns=(later, later))
            self.assertEqual(list(self.plugin.refresh(self.context))[0].name, "Newest")
            samples.assert_called_once_with(path)

            samples.reset_mock()
            self.claude_transcript(OTHER_ID)
            self.assertEqual(len(list(self.plugin.refresh(self.context))), 2)
            samples.assert_called_once_with(skipped)

    def test_copilot_workspace_and_live_summaries_change_without_resampling_events(self) -> None:
        home = self.root / "copilot"
        folder = home / "session-state" / SESSION_ID
        events = folder / "events.jsonl"
        write_records(
            events,
            [
                {"type": "session.start", "data": {"context": {"cwd": "original"}}},
                {"type": "user.message", "data": {"content": "Prompt"}},
            ],
        )
        workspace = folder / "workspace.yaml"
        workspace.write_text("cwd: moved\nname: Workspace\n", encoding="utf-8")
        with closing(sqlite3.connect(home / "session-store.db")) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE sessions (id TEXT, summary TEXT)")
            db.execute("INSERT INTO sessions VALUES (?, ?)", (SESSION_ID, "Saved"))
            db.commit()
            original = self.plugin.current_sessions(self.context)[0]
            self.assertEqual((original.title, original.cwd), ("Saved", "moved"))
            with (
                patch.object(records, "_samples", wraps=records._samples) as samples,
                patch.object(copilot.yaml, "safe_load", wraps=copilot.yaml.safe_load) as yaml,
            ):
                db.execute("UPDATE sessions SET summary = 'New summary'")
                db.commit()
                self.assertEqual(self.plugin.current_sessions(self.context)[0].title, "New summary")
                yaml.assert_not_called()
                workspace.write_text("name: Chosen\nuser_named: true\ncwd: new\n", encoding="utf-8")
                renamed = self.plugin.current_sessions(self.context)[0]
                self.assertEqual((renamed.title, renamed.cwd), ("Chosen", "new"))
                self.assertEqual(renamed.updated, original.updated)
                workspace.unlink()
                db.execute("DELETE FROM sessions")
                db.commit()
                fallback = self.plugin.current_sessions(self.context)[0]
                self.assertEqual((fallback.title, fallback.cwd), ("Prompt", "original"))
                yaml.assert_called_once()
                samples.assert_not_called()

                with events.open("a", encoding="utf-8") as stream:
                    stream.write('{"type":"assistant.message","timestamp":123,"data":{}}\n')
                self.assertEqual(self.plugin.current_sessions(self.context)[0].updated, 123)
                samples.assert_called_once_with(events)

    def test_codex_title_index_is_cached_independently_of_rollouts(self) -> None:
        home = self.root / "codex"
        path = home / "sessions" / "rollout.jsonl"
        index = home / "session_index.jsonl"
        write_records(
            path, [{"type": "session_meta", "payload": {"id": SESSION_ID, "cwd": "here"}}]
        )
        write_records(index, [{"id": SESSION_ID, "thread_name": "First"}])
        self.assertEqual(self.plugin.current_sessions(self.context)[0].title, "First")
        with patch.object(records, "_samples", wraps=records._samples) as samples:
            with patch.object(json, "loads", wraps=json.loads) as loads:
                self.assertEqual(self.plugin.current_sessions(self.context)[0].title, "First")
                loads.assert_not_called()
            write_records(index, [{"id": SESSION_ID, "thread_name": "Renamed"}])
            self.assertEqual(self.plugin.current_sessions(self.context)[0].title, "Renamed")
            index.unlink()
            self.assertEqual(self.plugin.current_sessions(self.context)[0].title, "")
            samples.assert_not_called()

    def test_deleted_files_are_forgotten_and_transient_errors_are_retried(self) -> None:
        path = self.claude_transcript()
        modified = path.stat().st_mtime_ns
        self.assertEqual(len(self.plugin.current_sessions(self.context)), 1)
        path.unlink()
        self.assertEqual(self.plugin.current_sessions(self.context), [])
        self.claude_transcript()
        os.utime(path, ns=(modified, modified))
        with patch.object(records, "_samples", side_effect=PermissionError):
            self.assertEqual(self.plugin.current_sessions(self.context), [])
        self.assertEqual(len(self.plugin.current_sessions(self.context)), 1)

    def test_cancelled_scan_preserves_previous_metadata(self) -> None:
        self.claude_transcript()
        self.assertEqual(len(self.plugin.current_sessions(self.context)), 1)
        added = self.claude_transcript(OTHER_ID)

        def cancel_scan(path: Path) -> tuple[bytes, ...]:
            self.context.cancel.set()
            return ()

        with patch.object(records, "_samples", side_effect=cancel_scan):
            self.assertEqual(list(self.plugin.refresh(self.context)), [])
        self.context.cancel.clear()
        with patch.object(records, "_samples", wraps=records._samples) as samples:
            self.assertEqual(len(self.plugin.current_sessions(self.context)), 2)
            samples.assert_called_once_with(added)


class ActivityFilterTest(SessionTestCase):
    def test_default_fourteen_days_configurable_window_and_count_limit(self) -> None:
        now = records.timestamp("2026-11-04T12:00:00Z")
        for session_id, activity in [
            (SESSION_ID, "2026-10-25T12:00:00Z"),
            (OTHER_ID, "2026-10-10T12:00:00Z"),
        ]:
            path = self.claude_transcript(session_id)
            write_records(
                path,
                [
                    {
                        "type": "user",
                        "cwd": str(self.root),
                        "timestamp": activity,
                        "message": {"content": "Old conversation"},
                    },
                    {
                        "type": "custom-title",
                        "customTitle": "Renamed today",
                        "timestamp": "2026-11-04T12:00:00Z",
                    },
                ],
            )
        with patch.object(application.time, "time", return_value=now):
            self.assertEqual(
                [item.key for item in self.plugin.refresh(self.context)], [f"claude:{SESSION_ID}"]
            )
            recent = PluginContext(self.root, {**self.context.options, "max_age_days": 7})
            self.assertEqual(list(self.plugin.refresh(recent)), [])
            all_ages = PluginContext(self.root, {**self.context.options, "max_age_days": 0})
            self.assertEqual(len(list(self.plugin.refresh(all_ages))), 2)
            limited = PluginContext(self.root, {**all_ages.options, "limit": 1})
            self.assertEqual(
                [item.key for item in self.plugin.refresh(limited)], [f"claude:{SESSION_ID}"]
            )

    def test_copilot_uses_last_message_instead_of_later_shutdown(self) -> None:
        home = self.root / "copilot"
        write_records(
            home / "session-state" / SESSION_ID / "events.jsonl",
            [
                {"type": "session.start", "data": {"context": {"cwd": str(self.root)}}},
                {
                    "type": "user.message",
                    "timestamp": "2026-10-01T12:00:00Z",
                    "data": {"content": "Question"},
                },
                {
                    "type": "assistant.message",
                    "timestamp": "2026-10-02T12:00:00Z",
                    "data": {"content": "Answer"},
                },
                {"type": "session.shutdown", "timestamp": "2026-11-04T12:00:00Z", "data": {}},
            ],
        )
        found = self.plugin.current_sessions(self.context)
        self.assertEqual(found[0].updated, records.timestamp("2026-10-02T12:00:00Z"))


class ExclusionTest(SessionTestCase):
    def test_exclusion_survives_reload_and_can_be_restored(self) -> None:
        transcript = self.claude_transcript()
        original = transcript.read_bytes()
        answers = iter([SESSION_ID, "1"])
        context = PluginContext(
            self.root, self.context.options, ask=lambda *args, **kwargs: next(answers)
        )
        self.assertIn("excluded", self.plugin.exclude_session(context))
        self.assertEqual(list(self.plugin.refresh(self.context)), [])
        self.assertEqual(transcript.read_bytes(), original)
        self.assertIn(f"claude:{SESSION_ID}", exclusions.read_exclusions(self.root))
        answers = iter(["launcher", "1"])
        self.assertIn("restored", application.restore_session(context))
        self.assertEqual(len(list(self.plugin.refresh(self.context))), 1)
        self.assertEqual(transcript.read_bytes(), original)

    def test_cancelling_selection_does_not_exclude_anything(self) -> None:
        self.claude_transcript()
        answers = iter([SESSION_ID, None])
        context = PluginContext(
            self.root, self.context.options, ask=lambda *args, **kwargs: next(answers)
        )
        self.assertIsNone(self.plugin.exclude_session(context))
        self.assertEqual(exclusions.read_exclusions(self.root), {})

    def test_damaged_exclusions_fail_instead_of_resurfacing_sessions(self) -> None:
        (self.root / exclusions.EXCLUSIONS_FILE).write_text("{", encoding="utf-8")
        with self.assertRaisesRegex(PluginError, "excluded sessions"):
            self.plugin.refresh(self.context)

    def test_hidden_cached_item_cannot_be_opened(self) -> None:
        key = f"claude:{SESSION_ID}"
        exclusions.write_exclusions(self.root, {key: "Hidden"})
        with patch.object(application, "resume_session") as resume:
            with self.assertRaisesRegex(PluginError, "excluded"):
                self.plugin.open(PluginItem(key, "Hidden"), self.context)
        resume.assert_not_called()

    def test_name_patterns_hide_matching_sessions_ignoring_case(self) -> None:
        self.claude_transcript()  # Named "My launcher session".
        for patterns, visible in [
            ("", 1),
            ("  \n\n", 1),
            ("*LAUNCHER*", 0),
            ("my launcher session", 0),
            ("My l?uncher*", 0),
            ("launcher", 1),  # A whole name, not a substring.
            ("other\n*launcher*\n", 0),
            ("[broken", 1),  # An unclosed bracket is ordinary text, no error.
        ]:
            with self.subTest(patterns=patterns):
                options = {**self.context.options, "excluded_names": patterns}
                items = list(self.plugin.refresh(PluginContext(self.root, options)))
                self.assertEqual(len(items), visible)

    def exclude(self, item: PluginItem, ticked: set[str] | None) -> tuple[bool, list]:
        """Exclude… on `item`, ticking `ticked`; also the rows the checklist showed."""
        shown = []

        def choose(title, text, choices):
            shown.extend(choices)
            return None if ticked is None else frozenset(ticked)

        context = PluginContext(self.root, self.context.options, choose=choose)
        return self.plugin.exclude(item, context), shown

    def test_exclude_offers_the_session_and_its_project_folders(self) -> None:
        self.claude_transcript()
        (item,) = self.plugin.refresh(self.context)
        excluded, shown = self.exclude(item, None)
        self.assertFalse(excluded)
        folders = domain.project_folders(str(self.root), application.FOLDERS_OFFERED)
        self.assertEqual(
            [(row.key, row.checked) for row in shown],
            [(item.key, True), *((exclusions.folder_key(f), False) for f in folders)],
        )
        self.assertEqual(exclusions.read_exclusions(self.root), {})
        self.assertFalse(self.exclude(item, set())[0])

    def test_excluding_a_project_folder_hides_its_sessions_until_restored(self) -> None:
        self.claude_transcript()
        (item,) = self.plugin.refresh(self.context)
        folder = exclusions.folder_key(str(self.root))
        self.assertTrue(self.exclude(item, {folder})[0])
        self.assertEqual(list(self.plugin.refresh(self.context)), [])
        self.assertEqual(
            exclusions.read_exclusions(self.root), {folder: f"Every session in {self.root}"}
        )
        answers = iter(["every session", "1"])
        context = PluginContext(
            self.root, self.context.options, ask=lambda *args, **kwargs: next(answers)
        )
        self.assertIn("restored", application.restore_session(context))
        self.assertEqual(len(list(self.plugin.refresh(self.context))), 1)

    def test_folders_contain_their_subfolders_ignoring_case_and_slashes(self) -> None:
        inside = domain.is_within_folder
        self.assertTrue(inside(r"D:\Projects\App", r"d:/projects/app"))
        self.assertTrue(inside(r"D:\Projects\App\src", r"D:\Projects\App"))
        self.assertFalse(inside(r"D:\Projects\Apps", r"D:\Projects\App"))
        self.assertFalse(inside("", r"D:\Projects"))
        self.assertEqual(
            domain.project_folders(r"D:\Projects\App\src", 3),
            (r"D:\Projects\App\src", r"D:\Projects\App", r"D:\Projects"),
        )
        self.assertEqual(domain.project_folders("D:\\", 3), ())

    def test_the_project_folder_action_opens_the_sessions_folder(self) -> None:
        self.claude_transcript()
        (item,) = self.plugin.refresh(self.context)
        (action,) = self.plugin.actions(item)
        with patch.object(application.os, "startfile", create=True) as start:
            self.assertIsNone(action.run(item, self.context))
        start.assert_called_once_with(self.root)
        self.assertEqual(action.icon, "folder")
        with patch.object(application, "HOST_FEATURES", frozenset()):  # WinLauncher < 0.22.2.
            (older,) = self.plugin.actions(item)
        self.assertEqual((older.label, older.icon), (action.label, ""))
        moved = replace(item, data={**item.data, "cwd": str(self.root / "gone")})
        with self.assertRaisesRegex(PluginError, "no longer exists"):
            action.run(moved, self.context)

    def test_exclude_command_does_not_offer_sessions_a_pattern_already_hides(self) -> None:
        self.claude_transcript()
        options = {**self.context.options, "excluded_names": "*launcher*"}
        context = PluginContext(self.root, options)
        self.assertIn("no sessions", self.plugin.exclude_session(context))

    def test_choice_list_stays_short_enough_for_the_host_dialog(self) -> None:
        long_label = "Claude Code: " + "t" * 150 + " · D:\\Projects\\Python\\MyProject"
        choices = {f"claude:{number}": long_label for number in range(exclusions.CHOICE_LIMIT)}
        questions: list[str] = []

        def ask(title: str, text: str) -> str:
            questions.append(text)
            return "1" if len(questions) > 1 else "claude"

        self.assertEqual(exclusions.choose_session(ask, choices, "Exclude"), "claude:0")
        lines = questions[1].splitlines()[: exclusions.CHOICE_LIMIT]
        limit = exclusions.CHOICE_LINE_START + exclusions.CHOICE_LINE_END + len("1. …")
        self.assertTrue(all(len(line) <= limit for line in lines))
        self.assertTrue(lines[0].startswith("1. Claude Code: "))
        self.assertTrue(lines[0].endswith("Python\\MyProject"))

        choices["claude:one-more"] = long_label
        with self.assertRaisesRegex(domain.SessionError, "Too many"):
            exclusions.choose_session(lambda title, text: "claude", choices, "Exclude")

    def test_exclusions_apply_before_the_visible_limit(self) -> None:
        self.claude_transcript()
        self.claude_transcript(OTHER_ID)
        exclusions.write_exclusions(self.root, {f"claude:{SESSION_ID}": "Hidden"})
        context = PluginContext(self.root, {**self.context.options, "limit": 1})
        self.assertEqual(
            [item.key for item in self.plugin.refresh(context)], [f"claude:{OTHER_ID}"]
        )


class ResumeTest(SessionTestCase):
    def test_each_cli_gets_its_resume_command_in_a_visible_terminal(self) -> None:
        project = self.root / "project's $x; space"
        project.mkdir()
        for provider in domain.Provider:
            for use_terminal in (True, False):
                with self.subTest(provider=provider, terminal=use_terminal):
                    target = domain.ResumeTarget(provider, SESSION_ID, str(project), self.root)

                    def which(name: str, use_terminal: bool = use_terminal) -> str | None:
                        if name == "wt.exe" and not use_terminal:
                            return None
                        return f"C:/Program Files/{name}"

                    with (
                        patch.object(terminal.shutil, "which", side_effect=which),
                        patch.object(terminal.subprocess, "Popen") as launch,
                    ):
                        terminal.resume_session(target)
                    command = launch.call_args.args[0]
                    script = base64.b64decode(command[-1]).decode("utf-16-le")
                    expected = "resume" if provider == domain.Provider.CODEX else "--resume"
                    self.assertIn(f"{expected} '{SESSION_ID}'", script)
                    self.assertIn("project''s $x; space", script)
                    self.assertIn(f"$env:{provider.home_variable}", script)
                    self.assertEqual(launch.call_args.kwargs["cwd"], str(project))
                    self.assertEqual("new-tab" in command, use_terminal)
                    self.assertNotIn(str(project), command)  # wt.exe splits at its semicolon.
                    self.assertIn("-NoExit", command)
                    self.assertNotIn("shell", launch.call_args.kwargs)

    def test_default_home_keeps_the_cli_on_its_own_defaults(self) -> None:
        for provider in domain.Provider:
            target = domain.ResumeTarget(
                provider, SESSION_ID, str(self.root), provider.default_home
            )
            with self.subTest(provider=provider), patch.dict(os.environ):
                os.environ.pop(provider.home_variable, None)
                self.assertNotIn("$env:", terminal.resume_script(target, "cli.exe"))
                os.environ[provider.home_variable] = str(self.root / "elsewhere")
                self.assertIn(
                    f"$env:{provider.home_variable}", terminal.resume_script(target, "cli.exe")
                )

    @unittest.skipUnless(shutil.which("powershell.exe"), "Needs Windows PowerShell.")
    def test_script_reaches_the_cli_with_literal_arguments_in_the_project(self) -> None:
        project = self.root / "project's $x; space"
        project.mkdir()
        cli = self.root / "fake cli.cmd"
        cli.write_text("@echo %CD%^|%CODEX_HOME%^|%*\n", encoding="ascii")
        target = domain.ResumeTarget(domain.Provider.CODEX, SESSION_ID, str(project), self.root)
        script = terminal.resume_script(target, str(cli))
        encoded = base64.b64encode(script.encode(terminal.POWERSHELL_ENCODING)).decode("ascii")
        done = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            capture_output=True,
            encoding="utf-8",
            errors="replace",  # PowerShell's progress output is in no fixed code page.
            timeout=SHELL_TIMEOUT_SECONDS,
        )
        self.assertEqual(
            done.stdout.strip().casefold(),
            f"{project}|{self.root}|resume {SESSION_ID}".casefold(),
            done.stderr,
        )

    def test_every_quote_powershell_knows_is_doubled(self) -> None:
        for quote in "'\u2018\u2019\u201a\u201b":
            with self.subTest(quote=quote):
                literal = terminal._powershell_literal(f"a{quote}b")
                self.assertEqual(literal, f"'a{quote}{quote}b'")

    def test_a_folder_name_with_a_curly_quote_runs_no_code(self) -> None:
        project = self.root / "a\u2019; echo injected; \u2019b"
        project.mkdir()
        self.assertEqual(self.output_of_a_cli_started_in(project), ["started"])

    def test_a_folder_gone_meanwhile_starts_no_cli_elsewhere(self) -> None:
        self.assertEqual(self.output_of_a_cli_started_in(self.root / "gone"), [])

    def output_of_a_cli_started_in(self, project: Path) -> list[str]:
        """The lines the resume script really prints, with a stand-in for the CLI."""
        if not shutil.which("powershell.exe"):
            self.skipTest("Needs Windows PowerShell.")
        cli = self.root / "fake cli.cmd"
        cli.write_text("@echo started\n", encoding="ascii")
        target = domain.ResumeTarget(domain.Provider.CODEX, SESSION_ID, str(project), self.root)
        script = terminal.resume_script(target, str(cli))
        encoded = base64.b64encode(script.encode(terminal.POWERSHELL_ENCODING)).decode("ascii")
        done = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=SHELL_TIMEOUT_SECONDS,
        )
        return done.stdout.split()

    def test_missing_cli_or_project_gives_an_actionable_error(self) -> None:
        target = domain.ResumeTarget(domain.Provider.CODEX, SESSION_ID, str(self.root), self.root)
        with patch.object(terminal.shutil, "which", return_value=None):
            with self.assertRaisesRegex(domain.SessionError, "PATH"):
                terminal.resume_session(target)
        missing = replace(target, cwd=str(self.root / "gone"))
        with self.assertRaisesRegex(domain.SessionError, "no longer exists"):
            terminal.resume_session(missing)

    def test_cached_items_keep_their_target_and_are_validated(self) -> None:
        session = domain.Session(
            domain.Provider.CODEX, SESSION_ID, "Name", str(self.root), 0, self.root
        )
        data = application.session_item(session).data
        self.assertEqual(domain.ResumeTarget.from_data(data), session.resume_target)
        for broken, message in [
            ({"provider": "other"}, "supported CLI"),
            ({"id": "--last; echo test"}, "invalid session ID"),
            ({"cwd": ""}, "incomplete"),
            ({"home": None}, "incomplete"),
        ]:
            with self.subTest(broken=broken), self.assertRaisesRegex(domain.SessionError, message):
                domain.ResumeTarget.from_data({**data, **broken})

    def test_invalid_cached_session_never_launches_anything(self) -> None:
        item = PluginItem("bad", "Bad", data={"provider": "codex", "id": "--last; echo test"})
        with patch.object(terminal.subprocess, "Popen") as launch:
            with self.assertRaisesRegex(PluginError, "invalid session ID"):
                self.plugin.open(item, self.context)
        launch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
