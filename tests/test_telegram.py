"""Links, items and dialog conversion; no test contacts Telegram.

The plugin is a folder, not an installed package, so the module is loaded the way
WinLauncher loads it: `discover_plugins` for the folder as a whole, and the module
itself by path for the helpers below it.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from telethon import errors
from telethon.tl.types import (
    Channel,
    ChatPhoto,
    ChatPhotoEmpty,
    User,
    Username,
    UserProfilePhoto,
)
from telethon.tl.types import Chat as BasicGroup
from winlauncher.plugins.api import PluginContext, PluginError, PluginItem, SetupRequired
from winlauncher.plugins.config import PluginConfig
from winlauncher.plugins.host import PluginHost
from winlauncher.plugins.registry import Discovery, discover_plugins

PLUGINS = Path(__file__).resolve().parent.parent / "plugins"
FOUND = discover_plugins([PLUGINS])


def plugin_module(found: Discovery, plugin_id: str) -> ModuleType:
    """The module WinLauncher loaded, so the tests use the real loading path."""
    plugin = next((p for p in found.plugins if p.id == plugin_id), None)
    if plugin is None:
        raise AssertionError(f"{plugin_id} did not load: {found.problems}")
    return sys.modules[type(plugin).__module__]


telegram = plugin_module(FOUND, "telegram")
Chat = telegram.Chat


def dialog(entity, name: str, *, message_id: int = 7, unread: int = 1):
    return SimpleNamespace(
        entity=entity, message=SimpleNamespace(id=message_id), unread_count=unread, name=name
    )


class DiscoveryTest(unittest.TestCase):
    def test_winlauncher_finds_the_plugin_folder_with_its_version(self):
        found = FOUND
        self.assertEqual(found.problems, [])
        self.assertIn("telegram", [plugin.id for plugin in found.plugins])
        source = found.sources["telegram"]
        self.assertEqual((source.origin, source.version), ("telegram", "1.2.2"))
        self.assertEqual(source.folder, PLUGINS / "telegram")
        plugin = next(plugin for plugin in found.plugins if plugin.id == "telegram")
        self.assertEqual((plugin.label, plugin.keyword), ("Telegram", "tg"))
        self.assertTrue(Path(plugin.icon).is_file())


class TelegramLinkTest(unittest.TestCase):
    def test_links_telegram_desktop_opens(self):
        chat_link = telegram.chat_link
        self.assertEqual(
            chat_link(Chat("user", 1, "Anna", username="anna_s", phone="49170")),
            "tg://resolve?domain=anna_s",
        )
        self.assertEqual(
            chat_link(Chat("user", 1, "Anna", phone="+49 170-123")), "tg://resolve?phone=49170123"
        )
        self.assertEqual(
            chat_link(Chat("supergroup", 77, "Team", last_message_id=9)),
            "tg://privatepost?channel=77&post=9",
        )
        self.assertEqual(chat_link(Chat("channel", 77, "News")), "tg://privatepost?channel=77")
        self.assertEqual(chat_link(Chat("group", 5, "Family")), "")
        self.assertEqual(chat_link(Chat("user", 5, "Hidden")), "")

    def test_items_carry_name_details_and_avatar(self):
        chat = Chat("bot", 3, "Helper", username="helperbot", unread=2)
        item = telegram.chat_item(chat, Path("C:/a.jpg"))
        self.assertEqual(
            (item.key, item.name, item.subtitle, item.keywords, item.icon),
            (
                "bot:3",
                "Helper",
                "@helperbot  ·  Bot  ·  2 unread",
                ("helperbot",),
                str(Path("C:/a.jpg")),
            ),
        )
        self.assertIsNone(telegram.chat_item(Chat("group", 5, "Family"), None))


class OpenTest(unittest.TestCase):
    """A closed Telegram Desktop is started before a link only its loaded chats answer."""

    PHONE_LINK = "tg://resolve?phone=49170"

    def opened(self, link: str, *, runs: list[bool]) -> list[str]:
        """The links handed to Windows; `runs` answers each look for Telegram Desktop."""
        links: list[str] = []
        context = PluginContext(data_dir=Path(), options={})
        with (
            patch.object(telegram.api, "open_target", side_effect=links.append),
            patch.object(telegram, "telegram_desktop_runs", side_effect=runs),
            patch.object(telegram, "START_POLL_S", 0),
            patch.object(telegram, "CHATS_LOAD_S", 0),
        ):
            telegram.TelegramPlugin().open(PluginItem("user:1", "Anna", link), context)
        return links

    def test_a_closed_telegram_is_started_first(self):
        for link in (self.PHONE_LINK, "tg://privatepost?channel=77"):
            with self.subTest(link):
                self.assertEqual(
                    self.opened(link, runs=[False, False, True]), [telegram.START_LINK, link]
                )

    def test_a_running_telegram_and_usernames_open_at_once(self):
        self.assertEqual(self.opened(self.PHONE_LINK, runs=[True]), [self.PHONE_LINK])
        username_link = "tg://resolve?domain=anna_s"
        self.assertEqual(self.opened(username_link, runs=[]), [username_link])

    def test_a_telegram_that_does_not_start_is_reported(self):
        with (
            patch.object(telegram, "START_TIMEOUT_S", 0),
            self.assertRaisesRegex(PluginError, "did not start"),
        ):
            self.opened(self.PHONE_LINK, runs=[False, False])

    def test_the_instance_pipe_tells_whether_telegram_runs(self):
        pipe = f"Global\\0123abcd{telegram.INSTANCE_PIPE_SUFFIX}"
        for pipes, runs in ((["other", pipe], True), (["other"], False)):
            with patch.object(telegram.os, "listdir", return_value=pipes):
                self.assertEqual(telegram.telegram_desktop_runs(), runs)


class DialogConversionTest(unittest.TestCase):
    """Telethon's own types, so a changed API breaks a test instead of the search."""

    def test_users_bots_groups_and_channels_become_chats(self):
        as_chat = telegram._chat
        user = User(
            id=11, first_name="Anna", phone="4917012", photo=UserProfilePhoto(photo_id=99, dc_id=1)
        )
        self.assertEqual(
            as_chat(dialog(user, "Anna")),
            Chat("user", 11, "Anna", phone="4917012", last_message_id=7, unread=1, photo_id=99),
        )
        group = Channel(
            id=22,
            title="Team",
            photo=ChatPhotoEmpty(),
            date=None,
            megagroup=True,
            usernames=[Username("teamx", active=True)],
        )
        self.assertEqual(
            as_chat(dialog(group, "Team")),
            Chat("supergroup", 22, "Team", username="teamx", last_message_id=7, unread=1),
        )
        basic = BasicGroup(
            id=33,
            title="Family",
            photo=ChatPhotoEmpty(),
            participants_count=3,
            date=None,
            version=1,
        )
        self.assertEqual(as_chat(dialog(basic, "Family")).kind, "group")
        me = User(id=44, is_self=True, first_name="Me", username="me_x")
        self.assertEqual(as_chat(dialog(me, "Me")).name, "Saved Messages")
        self.assertIsNone(as_chat(dialog(User(id=55, deleted=True), "Gone")))
        self.assertIsNone(as_chat(dialog(object(), "Unknown")))


def supergroup(chat_id: int, title: str, members: int | None = None) -> Channel:
    return Channel(
        id=chat_id,
        title=title,
        photo=ChatPhotoEmpty(),
        date=None,
        megagroup=True,
        participants_count=members,
    )


def person(chat_id: int, name: str) -> User:
    return User(id=chat_id, first_name=name, username=name.lower())


def pictured_person(chat_id: int):
    photo = UserProfilePhoto(photo_id=7, dc_id=1)
    return dialog(User(id=chat_id, first_name="Anna", username="anna", photo=photo), "Anna")


def pictured_channel(chat_id: int):
    photo = ChatPhoto(photo_id=7, dc_id=1)
    news = Channel(
        id=chat_id, title="News", photo=photo, date=None, broadcast=True, username="news"
    )
    return dialog(news, "News")


class FakeClient:
    """Telethon's client as far as listing uses it: dialogs and full group info."""

    def __init__(self, dialogs, sizes=None, *, refused=(), flood_after=None):
        self.dialogs, self.sizes = dialogs, sizes or {}
        self.refused, self.flood_after = set(refused), flood_after
        self.asked: list[int] = []
        self.me: object = SimpleNamespace(id=1)
        self.logs_out = True
        self.picture_error: Exception | None = None

    async def connect(self):
        return None

    async def disconnect(self):
        return None

    async def get_me(self):
        if isinstance(self.me, Exception):
            raise self.me
        return self.me

    async def log_out(self):
        return self.logs_out

    async def download_profile_photo(self, entity, file, download_big):
        if self.picture_error:
            raise self.picture_error
        return b"picture %d" % entity.id

    async def iter_dialogs(self, **_options):
        for item in self.dialogs:
            yield item

    async def __call__(self, request):
        chat_id = request.channel.id
        if self.flood_after is not None and len(self.asked) >= self.flood_after:
            raise errors.FloodWaitError(request=None, capture=30)
        self.asked.append(chat_id)
        if chat_id in self.refused:
            raise errors.ChannelPrivateError(request=None)
        return SimpleNamespace(full_chat=SimpleNamespace(participants_count=self.sizes[chat_id]))


def options(**changes):
    defaults = {option.key: option.default for option in telegram.TelegramPlugin.options}
    return {**defaults, "avatars": False, **changes}


class Chooser:
    """Stands in for `context.choose`: records the rows and ticks the given keys."""

    def __init__(self, ticked=None):
        self.ticked = ticked
        self.shown = []

    def __call__(self, title, text, choices):
        self.shown = list(choices)
        return None if self.ticked is None else frozenset(self.ticked)


class ChatFilterTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def context(self, **changes) -> PluginContext:
        return PluginContext(data_dir=self.folder, options=options(**changes))

    def listed(self, client, **changes) -> list[str]:
        """The names a refresh lists, with `client` instead of Telegram."""
        with patch.object(telegram, "_client", return_value=client):
            items = asyncio.run(telegram.TelegramPlugin()._list(self.context(**changes), (1, "h")))
        return [item.name for item in items]

    def choose(self, chooser: Chooser) -> str | None:
        return telegram.choose_chats(replace(self.context(), choose=chooser))

    def test_groups_report_their_members(self):
        basic = BasicGroup(
            id=33,
            title="Family",
            photo=ChatPhotoEmpty(),
            participants_count=3,
            date=None,
            version=1,
        )
        self.assertEqual(telegram._chat(dialog(basic, "Family")).members, 3)
        self.assertEqual(telegram._chat(dialog(supergroup(22, "Team", 40), "Team")).members, 40)
        self.assertIsNone(telegram._chat(dialog(supergroup(22, "Team"), "Team")).members)

    def test_a_group_is_large_from_the_threshold_and_unknown_stays(self):
        is_large = telegram._is_large
        self.assertTrue(is_large(Chat("supergroup", 1, "A", members=20), 20))
        self.assertFalse(is_large(Chat("supergroup", 1, "A", members=19), 20))
        self.assertFalse(is_large(Chat("supergroup", 1, "A"), 20))
        self.assertFalse(is_large(Chat("user", 1, "A", members=500), 20))

    def test_large_groups_are_left_out_only_when_switched_on(self):
        client = FakeClient(
            [
                dialog(supergroup(1, "Big", 250), "Big"),
                dialog(supergroup(2, "Small"), "Small"),
                dialog(person(3, "Anna"), "Anna"),
            ],
            sizes={2: 4},
        )
        self.assertEqual(self.listed(client), ["Big", "Small", "Anna"])
        self.assertEqual(client.asked, [])  # Off: no group is asked for its size.
        self.assertEqual(self.listed(client, hide_large_groups=True), ["Small", "Anna"])
        self.assertEqual(
            self.listed(client, hide_large_groups=True, large_group_members=4), ["Anna"]
        )
        self.assertEqual(client.asked, [2])  # Kept for a day.

    def test_a_refused_group_stays_listed(self):
        groups = [dialog(supergroup(n, f"G{n}"), f"G{n}") for n in (1, 2, 3)]
        client = FakeClient(groups, sizes={1: 50, 3: 50}, refused={2})
        self.assertEqual(self.listed(client, hide_large_groups=True), ["G2"])

    def test_member_lookups_stop_at_the_limit_and_at_a_flood_wait(self):
        groups = [dialog(supergroup(n, f"G{n}"), f"G{n}") for n in (1, 2, 3)]
        sizes = {1: 50, 2: 50, 3: 50}
        flooded = FakeClient(groups, sizes, flood_after=1)
        self.assertEqual(self.listed(flooded, hide_large_groups=True), ["G2", "G3"])
        self.assertEqual(flooded.asked, [1])
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        limited = FakeClient(groups, sizes)
        with patch.object(telegram, "MEMBER_LOOKUPS_PER_REFRESH", 1):
            self.assertEqual(self.listed(limited, hide_large_groups=True), ["G2", "G3"])
        self.assertEqual(limited.asked, [1])

    def test_stale_counts_are_asked_again(self):
        stale = time.time() - telegram.MEMBER_COUNT_MAX_AGE_S - 1
        saved = {"1": {"members": 2, "checked": stale}}
        (self.folder / telegram.MEMBERS_FILE).write_text(json.dumps(saved), encoding="utf-8")
        client = FakeClient([dialog(supergroup(1, "Grown"), "Grown")], sizes={1: 99})
        self.assertEqual(self.listed(client, hide_large_groups=True), [])
        self.assertEqual(client.asked, [1])

    def test_unticked_chats_are_left_out_and_can_be_ticked_again(self):
        client = FakeClient(
            [dialog(person(3, "Anna"), "Anna"), dialog(supergroup(2, "Team", 5), "Team")]
        )
        self.assertEqual(self.listed(client), ["Anna", "Team"])
        chooser = Chooser({"user:3"})
        self.assertIn("1 chat left out", self.choose(chooser))
        self.assertEqual(
            [(row.key, row.detail, row.checked) for row in chooser.shown],
            [("user:3", "Person  ·  @anna", True), ("supergroup:2", "Group  ·  5 members", True)],
        )
        self.assertEqual(self.listed(client), ["Anna"])
        chooser = Chooser({"user:3", "supergroup:2"})
        self.assertEqual(self.choose(chooser), "Every chat is listed again.")
        self.assertEqual([row.checked for row in chooser.shown], [True, False])
        self.assertEqual(self.listed(client), ["Anna", "Team"])

    def test_excluding_a_result_leaves_its_chat_out_until_ticked_again(self):
        client = FakeClient(
            [dialog(person(3, "Anna"), "Anna"), dialog(supergroup(2, "Team", 5), "Team")]
        )
        self.listed(client)
        item = telegram.chat_item(Chat("supergroup", 2, "Team"), None)
        self.assertTrue(telegram.TelegramPlugin.can_exclude())
        self.assertTrue(telegram.TelegramPlugin().exclude(item, self.context()))
        self.assertEqual(self.listed(client), ["Anna"])
        chooser = Chooser()
        self.choose(chooser)
        self.assertEqual(
            [(row.key, row.checked) for row in chooser.shown][1], ("supergroup:2", False)
        )

    def test_excluded_chats_outside_the_recent_list_stay_choosable(self):
        telegram.write_excluded(self.folder, {"channel:9": "Old News"})
        chooser = Chooser()
        self.assertIsNone(self.choose(chooser))
        self.assertEqual([(row.label, row.checked) for row in chooser.shown], [("Old News", False)])

    def test_choosing_needs_a_list_and_a_host_with_checklists(self):
        self.assertIn("after the next refresh", self.choose(Chooser()))
        old_host = SimpleNamespace(data_dir=self.folder, options=options())
        with self.assertRaisesRegex(PluginError, "WinLauncher 0.17"):
            telegram.choose_chats(old_host)

    def test_a_damaged_exclusion_file_fails_visibly(self):
        (self.folder / telegram.EXCLUDED_FILE).write_text("[1, 2]", encoding="utf-8")
        with self.assertRaisesRegex(PluginError, "must map chat keys"):
            telegram.read_excluded(self.folder)


class CommandTest(unittest.TestCase):
    """Sign in shows while signed out and Sign out while signed in, where WinLauncher can."""

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.context = PluginContext(data_dir=self.folder, options=options())

    def shown(self) -> list[str]:
        commands = telegram.TelegramPlugin().commands()
        return [c.label for c in commands if c.shown is None or c.shown(self.context)]

    def test_the_buttons_follow_the_sign_in(self):
        self.assertEqual(self.shown(), ["Sign in…", "Choose chats…"])
        telegram._write_credentials(self.folder, (1, "hash"))
        self.assertEqual(self.shown(), ["Sign in…", "Choose chats…"])  # No session yet.
        telegram._session_file(self.folder).write_bytes(b"session")
        self.assertEqual(self.shown(), ["Sign out", "Choose chats…"])

    def test_an_older_winlauncher_gets_every_button_without_shown(self):
        with patch.object(telegram, "HOST_FEATURES", frozenset()):
            commands = telegram.TelegramPlugin().commands()
        self.assertEqual([c.label for c in commands], ["Sign in…", "Choose chats…", "Sign out"])
        self.assertTrue(all(c.shown is None for c in commands))


class RefreshTest(unittest.TestCase):
    """What a refresh does when Telegram answers badly, on a fake client."""

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        telegram._write_credentials(self.folder, (1, "hash"))
        telegram._session_file(self.folder).write_bytes(b"session")
        self.client = FakeClient([pictured_person(5), pictured_channel(5)])
        self.enterContext(patch.object(telegram, "_client", return_value=self.client))
        self.context = PluginContext(self.folder, options(avatars=True, channels=True))
        self.plugin = telegram.TelegramPlugin()

    def pictures(self) -> list[str]:
        return sorted(path.name for path in (self.folder / telegram.AVATAR_FOLDER).iterdir())

    def test_a_chat_without_a_name_is_listed_by_its_username(self):
        self.client.dialogs = [dialog(User(id=5, first_name=" ", username="anna"), " ")]
        self.assertEqual([item.name for item in self.plugin.refresh(self.context)], ["anna"])

    def test_a_user_and_a_channel_with_one_number_keep_their_own_pictures(self):
        icons = [Path(item.icon).name for item in self.plugin.refresh(self.context)]
        self.assertEqual(icons, ["user5_7.jpg", "channel5_7.jpg"])
        self.assertEqual(self.pictures(), sorted(icons))

    def test_a_failed_picture_costs_neither_the_listing_nor_a_later_download(self):
        for error in (
            errors.FloodWaitError(request=None, capture=30),
            errors.ChannelPrivateError(request=None),
            OSError("disk"),
        ):
            with self.subTest(error=type(error).__name__):
                self.client.picture_error = error
                self.assertEqual(len(self.plugin.refresh(self.context)), 2)
                self.assertEqual(self.pictures(), [])
        self.client.picture_error = None
        self.assertTrue(all(item.icon for item in self.plugin.refresh(self.context)))

    def test_a_picture_an_earlier_refresh_left_unfinished_is_downloaded_again(self):
        folder = self.folder / telegram.AVATAR_FOLDER
        folder.mkdir()
        (folder / "user5_7.jpg").write_bytes(b"")  # As earlier versions could leave it.
        (folder / "user5_7.part").write_bytes(b"half")
        self.plugin.refresh(self.context)
        self.assertEqual((folder / "user5_7.jpg").read_bytes(), b"picture 5")

    def test_only_its_own_pictures_are_cleaned_up(self):
        folder = self.folder / telegram.AVATAR_FOLDER
        folder.mkdir()
        for name in ("user1_1.jpg", "user1_1.part", ".nobackup"):
            (folder / name).write_bytes(b"x")
        self.plugin.refresh(self.context)
        self.assertEqual(self.pictures(), [".nobackup", "channel5_7.jpg", "user5_7.jpg"])

    def test_a_cancelled_refresh_leaves_pictures_and_chooser_alone(self):
        self.plugin.refresh(self.context)
        self.client.dialogs = []
        self.context.cancel.set()
        self.assertEqual(self.plugin.refresh(self.context), [])
        self.assertEqual(self.pictures(), ["channel5_7.jpg", "user5_7.jpg"])
        self.assertEqual(len(telegram._read_listed(self.folder)), 2)

    def test_an_ended_session_brings_the_sign_in_button_back(self):
        self.client.me = None
        with self.assertRaisesRegex(SetupRequired, "sign in again"):
            self.plugin.refresh(self.context)
        self.assertFalse(telegram.signed_in(self.context))

    def test_a_passing_refusal_keeps_the_session_and_the_listing(self):
        self.client.me = errors.FloodWaitError(request=None, capture=120)
        with self.assertRaisesRegex(PluginError, "120 s") as raised:
            self.plugin.refresh(self.context)
        self.assertNotIsInstance(raised.exception, SetupRequired)
        self.assertTrue(telegram.signed_in(self.context))

    def test_a_silent_telegram_ends_the_refresh(self):
        async def never(**_options):
            await asyncio.sleep(60)
            yield

        self.client.iter_dialogs = never
        with patch.object(telegram, "REFRESH_TIMEOUT_S", 0.01):
            with self.assertRaisesRegex(PluginError, "not reachable"):
                self.plugin.refresh(self.context)


class SignOutTest(unittest.TestCase):
    """The local session always goes; the message tells whether Telegram ended it, too."""

    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        telegram._write_credentials(self.folder, (1, "hash"))
        telegram._session_file(self.folder).write_bytes(b"session")
        self.client = FakeClient([])

    def sign_out(self, **client) -> str:
        with patch.object(telegram, "_client", **(client or {"return_value": self.client})):
            message = telegram.TelegramPlugin()._sign_out(PluginContext(self.folder, options()))
        self.assertFalse(telegram._session_file(self.folder).exists())
        return message

    def test_a_session_telegram_ended_needs_no_more(self):
        self.assertNotIn("Devices", self.sign_out())

    def test_a_session_telegram_kept_is_named(self):
        self.client.logs_out = False
        self.assertIn("Devices", self.sign_out())

    def test_without_telethon_or_a_connection_the_local_session_still_goes(self):
        for error in (SetupRequired("Install Telethon"), OSError("offline")):
            with self.subTest(error=error):
                telegram._session_file(self.folder).write_bytes(b"session")
                self.assertIn("Devices", self.sign_out(side_effect=error))


class SetupTest(unittest.TestCase):
    def test_refresh_without_sign_in_asks_for_setup(self):
        with tempfile.TemporaryDirectory() as directory:
            host = PluginHost(FOUND, Path(directory))
            state = host.refresh("telegram", PluginConfig("telegram", enabled=True))
        self.assertTrue(state.needs_setup)
        self.assertIn("Sign in", state.error)


if __name__ == "__main__":
    unittest.main()
