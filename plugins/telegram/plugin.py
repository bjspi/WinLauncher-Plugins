"""Telegram chats as results; choosing one opens it in Telegram Desktop.

Telegram Desktop keeps no readable chat list: its `tdata` folder is encrypted and
holds the account key, not the chats, which it downloads at every start. So this
plugin signs in as a session of its own (Telethon, with the user's api_id from
my.telegram.org) and lists the chats in Telegram's order, most recent first.

Telegram Desktop opens a chat from a `tg://` link, but only by username
(`resolve?domain=`), by phone number (`resolve?phone=`) or, for supergroups and
channels, by id (`privatepost?channel=`). It has no link for basic groups or for
people without a username whose number is hidden; those chats are left out.

Links by phone number or id only work once Telegram Desktop has loaded its chats:
before that it asks the server, which does not find people who hide their number
from such lookups, nor private groups. So a closed Telegram Desktop is started
first, and gets such a link when its chats are there.

Two filters keep the list to the chats one actually opens: large groups can be
left out by their member count, and *Choose chats…* unticks single chats for
good. The chooser lists the chats of the last refresh, so it needs no network.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import time
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from winlauncher import __version__
from winlauncher.plugins import api
from winlauncher.plugins.api import (
    Choice,
    Plugin,
    PluginCommand,
    PluginContext,
    PluginError,
    PluginItem,
    PluginOption,
    SetupRequired,
)

SESSION_NAME = "telegram"  # Telethon adds .session; the file grants access to the account.
CREDENTIALS_FILE = "api.json"
AVATAR_FOLDER = "avatars"
AVATAR_SUFFIX = ".jpg"
AVATAR_PARTIAL_SUFFIX = ".part"  # Renamed once written, so no half picture is shown.
AVATAR_SUFFIXES = frozenset({AVATAR_SUFFIX, AVATAR_PARTIAL_SUFFIX})
AVATAR_DOWNLOADS_PER_REFRESH = 40  # The rest follow in later refreshes; spares flood limits.
LISTED_FILE = "listed-chats.json"  # The chats of the last refresh, for Choose chats….
EXCLUDED_FILE = "excluded-chats.json"  # Chats the user unticked, by item key.
MEMBERS_FILE = "member-counts.json"  # Supergroup sizes Telegram's dialog list leaves out.
MEMBER_LOOKUPS_PER_REFRESH = 20  # The rest follow in later refreshes; spares flood limits.
MEMBER_COUNT_MAX_AGE_S = 24 * 60 * 60  # Groups grow and shrink; ask again after a day.
CONNECT_TIMEOUT_S = 15
# For a whole refresh, or it could hold one of WinLauncher's few workers for good. They
# usually take under a second; the slowest seen so far took 18.
REFRESH_TIMEOUT_S = 90
USERNAME_LINK = "tg://resolve?domain="
START_LINK = "tg://"  # Names no chat: only starts Telegram Desktop.
PIPES_FOLDER = "//./pipe/"
# Ends the name of the pipe every running Telegram Desktop listens on, Store and
# portable versions alike; it is how a second start finds the first.
INSTANCE_PIPE_SUFFIX = "-{87A94AB0-E370-4cde-98D3-ACC110C5967D}"
START_TIMEOUT_S = 15
START_POLL_S = 0.2
CHATS_LOAD_S = 4  # Telegram Desktop does not tell when; measured below 3 s after its start.
GROUP_KINDS = ("group", "supergroup")  # Basic groups and supergroups: both have members.
# What the running WinLauncher offers; empty before 0.22.2. "command_states" (0.23.6)
# shows Sign in or Sign out as it fits; older versions show both buttons always.
HOST_FEATURES = frozenset(getattr(api, "FEATURES", ()))
API_HELP = (
    "Create an app at https://my.telegram.org under API development tools; "
    "it shows an api_id and an api_hash."
)
_DIGITS = re.compile(r"\D")


@dataclass(frozen=True, slots=True)
class Chat:
    """What a Telegram dialog tells about its chat; built from Telethon's types."""

    kind: str  # "user", "bot", "self", "group", "supergroup" or "channel".
    id: int
    name: str
    username: str = ""
    phone: str = ""
    last_message_id: int = 0
    unread: int = 0
    photo_id: int = 0
    members: int | None = None  # Groups only; None while Telegram has not said.

    @property
    def key(self) -> str:
        """Identifies the chat across refreshes, in items and in the exclusions."""
        return f"{self.kind}:{self.id}"

    @property
    def shown_name(self) -> str:
        """The name to list it by; Telegram allows a blank one, WinLauncher does not."""
        return self.name.strip() or self.username or self.key

    @property
    def is_group(self) -> bool:
        return self.kind in GROUP_KINDS


@dataclass(frozen=True, slots=True)
class MemberCount:
    """A supergroup's size as Telegram told it, and when."""

    members: int | None  # None when the group hides it.
    checked: float  # Epoch seconds.


@dataclass(frozen=True, slots=True)
class ListedChat:
    """A chat the last refresh could list, as the chooser shows it."""

    key: str
    name: str
    detail: str


def chat_link(chat: Chat) -> str:
    """The `tg://` link Telegram Desktop opens the chat with; empty if it has none."""
    if chat.username:
        return f"{USERNAME_LINK}{chat.username}"
    if chat.kind in ("user", "bot", "self") and chat.phone:
        return f"tg://resolve?phone={_DIGITS.sub('', chat.phone)}"
    if chat.kind in ("supergroup", "channel"):
        post = f"&post={chat.last_message_id}" if chat.last_message_id else ""
        return f"tg://privatepost?channel={chat.id}{post}"
    return ""


def needs_loaded_chats(link: str) -> bool:
    """Whether Telegram Desktop finds the chat only among those it has loaded."""
    return not link.startswith(USERNAME_LINK)


def telegram_desktop_runs() -> bool:
    try:
        pipes = os.listdir(PIPES_FOLDER)
    except OSError:
        return True  # Unknown: open the link at once instead of waiting for nothing.
    return any(name.endswith(INSTANCE_PIPE_SUFFIX) for name in pipes)


def start_telegram_desktop(context: PluginContext) -> None:
    """Start Telegram Desktop and give it time to load its chats."""
    api.open_target(START_LINK)
    deadline = time.monotonic() + START_TIMEOUT_S
    while not telegram_desktop_runs():
        if time.monotonic() >= deadline:
            raise PluginError("Telegram Desktop did not start.")
        if context.cancel.wait(START_POLL_S):
            return
    context.cancel.wait(CHATS_LOAD_S)


_KIND_LABELS = {
    "user": "",
    "self": "Saved Messages",
    "bot": "Bot",
    "group": "Group",
    "supergroup": "Group",
    "channel": "Channel",
}


def chat_item(chat: Chat, avatar: Path | None) -> PluginItem | None:
    link = chat_link(chat)
    if not link:
        return None
    details = [f"@{chat.username}" if chat.username else "", _KIND_LABELS[chat.kind]]
    if chat.unread:
        details.append(f"{chat.unread} unread")
    return PluginItem(
        key=chat.key,
        name=chat.shown_name,
        target=link,
        subtitle="  ·  ".join(part for part in details if part),
        keywords=(chat.username,) if chat.username else (),
        icon=str(avatar) if avatar else "",
    )


class SessionEnded(Exception):
    """Telegram no longer accepts the stored session, or never fully signed it in."""


class TelegramPlugin(Plugin):
    id = "telegram"
    label = "Telegram"
    description = (
        "Your recent Telegram chats; choosing one opens it in Telegram Desktop. "
        "Needs the Python package Telethon and a sign-in with your own api_id."
    )
    keyword = "tg"
    refresh_minutes = 10
    icon = str(Path(__file__).with_name("assets") / "telegram.svg")
    round_icons = True
    options = (
        PluginOption("max_chats", "Chats", 200, "How many recent chats are listed.", (10, 2000)),
        PluginOption("groups", "Groups", True, "Also list groups."),
        PluginOption(
            "hide_large_groups", "Hide large groups", False, "Leave out groups from a member count."
        ),
        PluginOption(
            "large_group_members",
            "Large from (members)",
            20,
            "Groups with at least this many members count as large.",
            (2, 200_000),
        ),
        PluginOption("channels", "Channels", True, "Also list channels."),
        PluginOption("bots", "Bots", True, "Also list chats with bots."),
        PluginOption("archived", "Archived chats", False, "Also list the archive."),
        PluginOption("avatars", "Profile pictures", True, "Download small profile pictures."),
    )

    def refresh(self, context: PluginContext) -> Iterable[PluginItem]:
        credentials = _read_credentials(context.data_dir)
        if credentials is None:
            raise SetupRequired("Sign in to Telegram first.")
        try:
            return _run(self._list(context, credentials))
        except SessionEnded as exc:
            # Worthless now, and while it is there the settings card offers only Sign out.
            with contextlib.suppress(OSError):
                _session_file(context.data_dir).unlink()
            raise SetupRequired("The Telegram sign-in has ended; sign in again.") from exc

    def open(self, item: PluginItem, context: PluginContext) -> None:
        if needs_loaded_chats(item.target) and not telegram_desktop_runs():
            start_telegram_desktop(context)
            if context.cancel.is_set():
                return
        super().open(item, context)

    def commands(self) -> tuple[PluginCommand, ...]:
        if "command_states" not in HOST_FEATURES:
            return (
                PluginCommand("Sign in…", self._sign_in),
                PluginCommand("Choose chats…", choose_chats),
                PluginCommand("Sign out", self._sign_out, forgets_items=True),
            )
        return (
            PluginCommand("Sign in…", self._sign_in, shown=lambda context: not signed_in(context)),
            PluginCommand("Sign out", self._sign_out, forgets_items=True, shown=signed_in),
            PluginCommand("Choose chats…", choose_chats),  # Also brings back left-out chats.
        )

    def exclude(self, item: PluginItem, context: PluginContext) -> bool:
        """Leave the chat out, as unticking it in Choose chats… does; it brings it back."""
        excluded = read_excluded(context.data_dir)
        excluded[item.key] = item.name
        write_excluded(context.data_dir, excluded)
        return True

    async def _list(self, context: PluginContext, credentials: tuple[int, str]) -> list[PluginItem]:
        client = _client(context.data_dir, credentials)
        from telethon import errors

        try:
            async with asyncio.timeout(REFRESH_TIMEOUT_S):
                chats, avatars = await _listing(client, context)
        except errors.FloodWaitError as exc:
            raise PluginError(
                f"Telegram asks to wait {exc.seconds} s before listing again."
            ) from exc
        except errors.RPCError as exc:
            raise PluginError(f"Telegram refused: {exc}") from exc
        except (TimeoutError, OSError) as exc:
            raise PluginError(f"Telegram is not reachable: {exc or type(exc).__name__}") from exc
        finally:
            await client.disconnect()
        items = (chat_item(chat, avatars.get(chat.key)) for chat, _entity in chats)
        return [item for item in items if item is not None]

    def _sign_in(self, context: PluginContext) -> str | None:
        credentials = _read_credentials(context.data_dir)
        if credentials is None:
            credentials = _ask_credentials(context)
            if credentials is None:
                return None
        message = _run(_sign_in(context, credentials))
        if message is not None:
            _write_credentials(context.data_dir, credentials)
        return message

    def _sign_out(self, context: PluginContext) -> str | None:
        credentials = _read_credentials(context.data_dir)
        ended = not _session_file(context.data_dir).exists()
        if credentials is not None and not ended:
            ended = _run(_sign_out(context, credentials))
        _session_file(context.data_dir).unlink(missing_ok=True)
        # The chats left out stay chosen, like settings; what Telegram told goes.
        for name in (CREDENTIALS_FILE, LISTED_FILE, MEMBERS_FILE):
            (context.data_dir / name).unlink(missing_ok=True)
        _remove_avatars(context.data_dir / AVATAR_FOLDER, kept=())
        if not ended:
            return (
                "Signed out here, but Telegram did not confirm it. End the session WinLauncher "
                "in Telegram under Settings → Devices."
            )
        return "Signed out. WinLauncher no longer lists your Telegram chats."


async def _listing(client, context: PluginContext) -> tuple[list, dict[str, Path]]:
    """The chats to list, each with its Telethon entity, and their pictures by chat key.

    A cancelled refresh, which WinLauncher discards, returns early and leaves the
    chooser's list and the pictures of the listing still shown as they are.
    """
    options = context.options
    await asyncio.wait_for(client.connect(), CONNECT_TIMEOUT_S)
    if not await _is_signed_in(client):
        raise SessionEnded
    chats = await _recent_chats(client, context)
    # From here on only extras, which can wait for a later refresh. Telethon would
    # otherwise sleep through waits of up to a minute without saying so.
    client.flood_sleep_threshold = 0
    if options["hide_large_groups"]:
        counted = await _with_member_counts(client, context, chats)
        threshold = options["large_group_members"]
        chats = [(chat, entity) for chat, entity in counted if not _is_large(chat, threshold)]
    if context.cancel.is_set():
        return [], {}
    # The chooser offers what could be listed, so unticked chats can come back.
    _write_listed(context.data_dir, [chat for chat, _entity in chats])
    excluded = read_excluded(context.data_dir)
    chats = [(chat, entity) for chat, entity in chats if chat.key not in excluded]
    if not options["avatars"]:
        return chats, {}
    return chats, await _avatars(client, context.data_dir / AVATAR_FOLDER, chats, context)


async def _is_signed_in(client) -> bool:
    """Whether Telegram accepts the session.

    Not Telethon's is_user_authorized: it also says no when Telegram asks to wait or
    has a problem of its own, and the chats would be dropped over a passing error.
    """
    return await client.get_me() is not None


async def _recent_chats(client, context: PluginContext) -> list[tuple[Chat, object]]:
    """The chats Telegram Desktop can open, most recent first, with their entities."""
    options = context.options
    archived = None if options["archived"] else False
    chats = []
    async for dialog in client.iter_dialogs(
        limit=options["max_chats"], ignore_migrated=True, archived=archived
    ):
        if context.cancel.is_set():
            break
        chat = _chat(dialog)
        if chat is not None and chat_link(chat) and _wanted(chat, options):
            chats.append((chat, dialog.entity))
    return chats


def _wanted(chat: Chat, options) -> bool:
    if chat.is_group:
        return options["groups"]
    if chat.kind == "channel":
        return options["channels"]
    if chat.kind == "bot":
        return options["bots"]
    return True


def _chat(dialog) -> Chat | None:
    """Telethon's dialog as a `Chat`; None for deleted accounts and unknown peers."""
    from telethon.tl.types import Channel, User
    from telethon.tl.types import Chat as BasicGroup

    entity = dialog.entity
    if not isinstance(entity, User | Channel | BasicGroup):
        # A peer kind this Telethon does not model as one of the three, such as a
        # newer dialog type. Skipping it keeps the other chats listed.
        return None
    message = dialog.message
    common = {
        "id": entity.id,
        "last_message_id": getattr(message, "id", 0) or 0,
        "unread": dialog.unread_count or 0,
        "photo_id": getattr(getattr(entity, "photo", None), "photo_id", 0) or 0,
    }
    if isinstance(entity, User):
        if entity.deleted:
            return None
        kind = "self" if entity.is_self else "bot" if entity.bot else "user"
        name = "Saved Messages" if entity.is_self else dialog.name
        return Chat(kind, name=name, username=_username(entity), phone=entity.phone or "", **common)
    if isinstance(entity, Channel):
        kind = "channel" if entity.broadcast else "supergroup"
        members = entity.participants_count if kind == "supergroup" else None
        return Chat(kind, name=dialog.name, username=_username(entity), members=members, **common)
    return Chat("group", name=dialog.name, members=entity.participants_count, **common)


def _username(entity) -> str:
    """The main username, or the first active collectible one."""
    if entity.username:
        return entity.username
    for username in getattr(entity, "usernames", None) or ():
        if username.active:
            return username.username
    return ""


def _is_large(chat: Chat, threshold: int) -> bool:
    """A group of at least `threshold` members; one of unknown size stays listed."""
    return chat.is_group and chat.members is not None and chat.members >= threshold


async def _with_member_counts(client, context: PluginContext, chats):
    """`chats` with the member counts of supergroups, which dialogs mostly leave out.

    Telegram tells a supergroup's size only with its full info, one request per
    group. Counts are kept for a day, and a refresh asks for a limited number, so
    a long list is complete after a few refreshes instead of hitting flood limits.
    """
    known = _read_member_counts(context.data_dir)
    lookups, flood_limited = 0, False
    counted = []
    for chat, entity in chats:
        if chat.kind != "supergroup" or chat.members is not None:
            counted.append((chat, entity))
            continue
        cached = known.get(chat.id)
        is_stale = cached is None or time.time() - cached.checked >= MEMBER_COUNT_MAX_AGE_S
        may_ask = (
            lookups < MEMBER_LOOKUPS_PER_REFRESH
            and not flood_limited
            and not context.cancel.is_set()
        )
        if is_stale and may_ask:
            lookups += 1
            fetched = await _member_count(client, entity, context)
            flood_limited = fetched is None  # Telegram asks to wait: on at the next refresh.
            if fetched is not None:
                known[chat.id] = cached = fetched
        members = cached.members if cached is not None else None
        counted.append((replace(chat, members=members), entity))
    if lookups:
        _write_member_counts(context.data_dir, known)
    return counted


async def _member_count(client, entity, context: PluginContext) -> MemberCount | None:
    """The supergroup's size from its full info; None when Telegram asks to wait.

    A group whose info is refused, such as a private one, is kept as of unknown
    size, so it stays listed and is not asked about again for a day.
    """
    from telethon import errors
    from telethon.tl.functions.channels import GetFullChannelRequest

    try:
        full = await client(GetFullChannelRequest(entity))
    except errors.FloodWaitError:
        return None
    except errors.RPCError as exc:
        context.log.info("Telegram did not tell the size of a group: %s", exc)
        return MemberCount(None, time.time())
    return MemberCount(full.full_chat.participants_count, time.time())


def _read_member_counts(folder: Path) -> dict[int, MemberCount]:
    """The kept counts; a damaged file only means asking Telegram again."""
    try:
        saved = json.loads((folder / MEMBERS_FILE).read_text(encoding="utf-8"))
        return {
            int(chat_id): MemberCount(_optional_int(entry["members"]), float(entry["checked"]))
            for chat_id, entry in saved.items()
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _optional_int(value: object) -> int | None:
    return None if value is None else int(value)


def _write_member_counts(folder: Path, counts: Mapping[int, MemberCount]) -> None:
    saved = {
        str(chat_id): {"members": count.members, "checked": count.checked}
        for chat_id, count in counts.items()
    }
    _write_json(folder / MEMBERS_FILE, saved)


def choose_chats(context: PluginContext) -> str | None:
    """Untick chats to leave them out of the search; ticked ones are listed."""
    choose = getattr(context, "choose", None)
    if choose is None:
        raise PluginError("Choosing chats needs WinLauncher 0.17 or newer.")
    listed = _read_listed(context.data_dir)
    excluded = read_excluded(context.data_dir)
    if not listed and not excluded:
        return "No chats listed yet. Sign in, and choose after the next refresh."
    choices = [
        Choice(chat.key, chat.name, chat.detail, checked=chat.key not in excluded)
        for chat in listed
    ]
    listed_keys = {chat.key for chat in listed}
    # Excluded chats the last refresh no longer saw, such as one left in the archive.
    choices += [
        Choice(key, name, "Not in the recent chats", checked=False)
        for key, name in excluded.items()
        if key not in listed_keys
    ]
    ticked = choose(
        "Choose chats",
        "Ticked chats are listed in the search; untick the ones you never open here.",
        choices,
    )
    if ticked is None:
        return None
    names = {choice.key: choice.label for choice in choices}
    unticked = {key: names[key] for key in names if key not in ticked}
    write_excluded(context.data_dir, unticked)
    if not unticked:
        return "Every chat is listed again."
    chats = "1 chat" if len(unticked) == 1 else f"{len(unticked)} chats"
    return f"{chats} left out. They disappear after the next refresh."


def _listed_chat(chat: Chat) -> ListedChat:
    parts = [_KIND_LABELS[chat.kind] or "Person"]
    if chat.username:
        parts.append(f"@{chat.username}")
    if chat.members is not None:
        parts.append(f"{chat.members} members")
    return ListedChat(chat.key, chat.shown_name, "  ·  ".join(parts))


def _write_listed(folder: Path, chats: Iterable[Chat]) -> None:
    listed = [
        {"key": chat.key, "name": chat.name, "detail": chat.detail}
        for chat in map(_listed_chat, chats)
    ]
    _write_json(folder / LISTED_FILE, listed)


def _read_listed(folder: Path) -> list[ListedChat]:
    """The chats of the last refresh; nothing before the first or after damage."""
    try:
        saved = json.loads((folder / LISTED_FILE).read_text(encoding="utf-8"))
        return [ListedChat(entry["key"], entry["name"], entry["detail"]) for entry in saved]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def read_excluded(folder: Path) -> dict[str, str]:
    """Unticked chats by key, with their names; fails visibly so they stay hidden."""
    try:
        saved = json.loads((folder / EXCLUDED_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise PluginError(f"Could not read the chats left out: {exc}") from exc
    if not isinstance(saved, dict) or not all(
        isinstance(key, str) and isinstance(name, str) for key, name in saved.items()
    ):
        raise PluginError(f"{EXCLUDED_FILE} must map chat keys to names.")
    return saved


def write_excluded(folder: Path, excluded: Mapping[str, str]) -> None:
    _write_json(folder / EXCLUDED_FILE, dict(excluded))


def _write_json(path: Path, value: object) -> None:
    """Replace atomically, so an interrupted write never leaves half a file."""
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    except OSError as exc:
        raise PluginError(f"Could not save {path.name}: {exc}") from exc


async def _avatars(client, folder: Path, chats, context: PluginContext) -> dict[str, Path]:
    """Small profile pictures by chat key, downloaded once per photo; stale ones are removed.

    Pictures are a bonus: when Telegram asks to wait or the connection fails, the chats
    are listed without the missing ones, which follow at a later refresh.
    """
    from telethon import errors

    folder.mkdir(parents=True, exist_ok=True)
    avatars: dict[str, Path] = {}
    downloads, may_download = 0, True
    for chat, entity in chats:
        if not chat.photo_id or not chat_link(chat):
            continue
        path = folder / f"{chat.kind}{chat.id}_{chat.photo_id}{AVATAR_SUFFIX}"
        if not _is_downloaded(path):
            if (
                not may_download
                or downloads >= AVATAR_DOWNLOADS_PER_REFRESH
                or context.cancel.is_set()
            ):
                continue
            downloads += 1
            try:
                if not await _download_avatar(client, entity, path):
                    continue
            except (errors.FloodWaitError, TimeoutError, OSError) as exc:
                context.log.info("Profile pictures follow at the next refresh: %s", exc)
                may_download = False
                continue
            except errors.RPCError as exc:
                context.log.info("Telegram refused a profile picture: %s", exc)
                continue
        avatars[chat.key] = path
    if not context.cancel.is_set():
        _remove_avatars(folder, kept=set(avatars.values()))
    return avatars


def _is_downloaded(path: Path) -> bool:
    """Whether the picture is there; earlier versions could leave an empty file."""
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


async def _download_avatar(client, entity, path: Path) -> bool:
    """Whether the chat had a picture.

    Received in memory first: given a file, Telethon writes as it receives, and a
    broken download would leave one that looks complete.
    """
    picture = await client.download_profile_photo(entity, file=bytes, download_big=False)
    if not picture:
        return False
    partial = path.with_suffix(AVATAR_PARTIAL_SUFFIX)
    partial.write_bytes(picture)
    partial.replace(path)
    return True


def _remove_avatars(folder: Path, kept: Collection[Path]) -> None:
    """Delete every picture but `kept`; one still being shown goes at a later refresh."""
    if not folder.is_dir():
        return
    for old in folder.iterdir():
        if old.suffix in AVATAR_SUFFIXES and old not in kept:
            with contextlib.suppress(OSError):
                old.unlink()


async def _sign_in(context: PluginContext, credentials: tuple[int, str]) -> str | None:
    client = _client(context.data_dir, credentials)
    from telethon import errors

    try:
        await asyncio.wait_for(client.connect(), CONNECT_TIMEOUT_S)
        if not await client.is_user_authorized():
            phone = context.ask(
                "Sign in to Telegram",
                "Your phone number in international format, such as +49 170 1234567:",
            )
            if not phone:
                return None
            sent = await client.send_code_request(phone.strip())
            code = context.ask(
                "Sign in to Telegram", "The login code Telegram sent you, usually in the app:"
            )
            if not code:
                return None
            try:
                await client.sign_in(
                    phone=phone.strip(), code=code.strip(), phone_code_hash=sent.phone_code_hash
                )
            except errors.SessionPasswordNeededError:
                password = context.ask(
                    "Sign in to Telegram", "Your two-step verification password:", secret=True
                )
                if not password:
                    return None
                await client.sign_in(password=password)
        me = await client.get_me()
    except errors.RPCError as exc:
        raise PluginError(f"Telegram refused the sign-in: {exc}") from exc
    except (TimeoutError, OSError) as exc:
        raise PluginError(f"Telegram is not reachable: {exc or type(exc).__name__}") from exc
    finally:
        await client.disconnect()
    name = " ".join(part for part in (me.first_name, me.last_name) if part) or "your account"
    return f"Signed in as {name}. Your chats appear after the next refresh."


async def _sign_out(context: PluginContext, credentials: tuple[int, str]) -> bool:
    """Whether the session has ended on Telegram's side, too.

    Never raises: offline or without Telethon, the local session must still go.
    """
    client = None
    try:
        client = _client(context.data_dir, credentials)
        async with asyncio.timeout(CONNECT_TIMEOUT_S):
            await client.connect()
            return not await _is_signed_in(client) or bool(await client.log_out())
    except Exception as exc:
        context.log.info("Telegram sign-out only removed the local session: %s", exc)
        return False
    finally:
        if client is not None:
            await client.disconnect()


def _client(folder: Path, credentials: tuple[int, str]):
    try:
        from telethon import TelegramClient
    except ImportError as exc:
        raise SetupRequired(
            "Install the Python package Telethon: pip install telethon "
            "(pipx: pipx inject winlauncher telethon)."
        ) from exc
    api_id, api_hash = credentials
    return TelegramClient(
        str(folder / SESSION_NAME),
        api_id,
        api_hash,
        device_model="WinLauncher",
        system_version="Windows",
        app_version=__version__,
        receive_updates=False,
    )


def _run(coroutine):
    """Run Telethon on a fresh event loop of the calling worker thread."""
    return asyncio.run(coroutine)


def signed_in(context: PluginContext) -> bool:
    """Whether a sign-in is stored; quick, so the settings card may ask it any time.

    Telegram may still have ended the session: the next refresh then asks to sign in
    again, and Sign out clears what is left.
    """
    return (
        _session_file(context.data_dir).exists() and _read_credentials(context.data_dir) is not None
    )


def _session_file(folder: Path) -> Path:
    return folder / f"{SESSION_NAME}.session"


def _read_credentials(folder: Path) -> tuple[int, str] | None:
    try:
        data = json.loads((folder / CREDENTIALS_FILE).read_text(encoding="utf-8"))
        api_id, api_hash = data["api_id"], data["api_hash"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if type(api_id) is not int or not isinstance(api_hash, str) or not api_hash:
        return None
    return api_id, api_hash


def _write_credentials(folder: Path, credentials: tuple[int, str]) -> None:
    api_id, api_hash = credentials
    text = json.dumps({"api_id": api_id, "api_hash": api_hash})
    (folder / CREDENTIALS_FILE).write_text(text, encoding="utf-8")


def _ask_credentials(context: PluginContext) -> tuple[int, str] | None:
    api_id = context.ask("Telegram api_id", f"{API_HELP}\n\napi_id:")
    if not api_id:
        return None
    if not api_id.strip().isdigit():
        raise PluginError("The api_id is a number, such as 1234567.")
    api_hash = context.ask("Telegram api_hash", "api_hash:", secret=True)
    if not api_hash:
        return None
    return int(api_id.strip()), api_hash.strip()
