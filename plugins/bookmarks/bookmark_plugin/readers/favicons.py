"""Read the icons a browser cached for the sites it showed, without contacting any site."""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

from ..domain import BookmarkError, IconFormat, IconImage, IconStore, site_of
from .snapshot import SnapshotChanging, database_copy, unreadable

PREFERRED_PIXELS = 32  # A result row's icon, sharp on a screen scaled to 200 %.
FIREFOX_VECTOR_WIDTH = 65535  # The width Firefox gives an SVG icon, which fits any size.

KeyT = TypeVar("KeyT")


@dataclass(frozen=True, slots=True)
class IconQueries:
    """How one browser's icon cache is read.

    A cache covers the whole history, tens of thousands of pages for a few hundred
    bookmarks. Pages and icons are therefore matched by number, and only the images
    of the chosen icons are read.
    """

    bitmaps: str  # Icon, row and width of every stored image, one per size.
    page_icons: str  # Page address and icon.
    image: str  # The image data of one row.
    site_icons: str = ""  # Icon address and icon, for icons that serve a whole site.


QUERIES = {
    IconFormat.CHROMIUM_FAVICONS: IconQueries(
        bitmaps="""
            SELECT icon_id, id, width FROM favicon_bitmaps
            WHERE typeof(image_data) = 'blob' AND length(image_data) > 0
        """,
        page_icons="SELECT page_url, icon_id FROM icon_mapping",
        image="SELECT image_data FROM favicon_bitmaps WHERE id = ?",
    ),
    # Firefox keeps each size as an icon of its own; a site's /favicon.ico is a root icon.
    IconFormat.FIREFOX_FAVICONS: IconQueries(
        bitmaps="""
            SELECT id, id, width FROM moz_icons
            WHERE typeof(data) = 'blob' AND length(data) > 0
        """,
        page_icons="""
            SELECT p.page_url, t.icon_id
            FROM moz_pages_w_icons AS p JOIN moz_icons_to_pages AS t ON t.page_id = p.id
        """,
        image="SELECT data FROM moz_icons WHERE id = ?",
        site_icons="SELECT icon_url, id FROM moz_icons WHERE root = 1",
    ),
}


@dataclass(frozen=True, slots=True)
class IconChoice:
    """An icon to show: its row in the cache and the width stored with it."""

    row: int
    width: int

    @property
    def misfit(self) -> int:
        """How far the icon is from the size a result row shows; a vector icon fits exactly."""
        if self.width == FIREFOX_VECTOR_WIDTH:
            return 0
        return abs(self.width - PREFERRED_PIXELS)


@dataclass(slots=True)
class SiteIcons:
    """The best icon per page address, and per site for pages the browser holds none of."""

    pages: dict[str, IconImage] = field(default_factory=dict)
    sites: dict[str, IconImage] = field(default_factory=dict)

    def for_url(self, url: str) -> IconImage | None:
        return self.pages.get(url) or self.sites.get(site_of(url))


def read_favicons(store: IconStore, work_dir: Path, urls: Collection[str]) -> SiteIcons:
    """The icons for `urls`, kept to those, as a browser caches icons for its whole history."""
    try:
        with database_copy(store.path, work_dir) as database:
            return _best_icons(urls, database, QUERIES[store.format])
    except (OSError, sqlite3.Error, SnapshotChanging) as exc:
        raise BookmarkError(unreadable(store.path, exc)) from exc


def _best_icons(
    urls: Collection[str], database: sqlite3.Connection, queries: IconQueries
) -> SiteIcons:
    """Choose per page and site first, then read the image of the chosen icons only."""
    wanted_sites = {site_of(url) for url in urls}
    icons: dict[int, IconChoice] = {}
    for icon, row, width in database.execute(queries.bitmaps):
        _keep_better(icons, icon, IconChoice(row, width if isinstance(width, int) else 0))
    pages: dict[str, IconChoice] = {}
    sites: dict[str, IconChoice] = {}
    known_sites = _SiteByOrigin()
    for url, icon in _addressed(database.execute(queries.page_icons), icons):
        if url in urls:
            _keep_better(pages, url, icon)
        if (site := known_sites[_origin(url)]) in wanted_sites:
            _keep_better(sites, site, icon)
    if queries.site_icons:
        for icon_url, icon in _addressed(database.execute(queries.site_icons), icons):
            if (site := site_of(icon_url)) in wanted_sites:
                _keep_better(sites, site, icon)
    images = {
        icon: IconImage(database.execute(queries.image, (icon.row,)).fetchone()[0], icon.width)
        for icon in {*pages.values(), *sites.values()}
    }
    return SiteIcons(
        {url: images[icon] for url, icon in pages.items()},
        {site: images[icon] for site, icon in sites.items()},
    )


class _SiteByOrigin(dict[str, str]):
    """The site by the start of an address: a history names the same hosts over and over."""

    def __missing__(self, origin: str) -> str:
        self[origin] = site = site_of(origin)
        return site


def _origin(url: str) -> str:
    """The address up to its path, which holds all that `site_of` looks at."""
    return "/".join(url.split("/", 3)[:3])


def _addressed(
    rows: Iterable[tuple[object, int]], icons: Mapping[int, IconChoice]
) -> Iterable[tuple[str, IconChoice]]:
    """Addresses with a stored icon; anything else a damaged database holds is skipped."""
    for address, number in rows:
        icon = icons.get(number)
        if icon is not None and isinstance(address, str):
            yield address, icon


def _keep_better(found: dict[KeyT, IconChoice], key: KeyT, icon: IconChoice) -> None:
    current = found.get(key)
    if current is None or icon.misfit < current.misfit:
        found[key] = icon
