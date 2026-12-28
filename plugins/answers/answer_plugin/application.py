"""WinLauncher adapter: the options, the answer to typed text, and fresh exchange rates.

The plugin lists no items. Its refresh keeps the European Central Bank's rates of
the day in the plugin's data folder and loads the places in the background; its
answer reads only those, so it stays quick on every pause in typing.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime
from http.client import HTTPException
from pathlib import Path

from winlauncher.plugins.api import (
    Answer,
    Plugin,
    PluginContext,
    PluginItem,
    PluginOption,
    PluginTip,
)

from .currency import (
    RATES_FILE,
    ExchangeRates,
    convert_currency,
    fetch_rates,
    read_rates,
    write_rates,
)
from .dates import date_answer
from .text import Reply, question
from .times import Places, time_answer
from .units import convert_units

ASSETS = Path(__file__).resolve().parent.parent / "assets"
UNITS_OPTION = "units"
CURRENCIES_OPTION = "currencies"
DATES_OPTION = "dates"
TIMES_OPTION = "times"
MAX_QUESTION_LENGTH = 100  # Longer text is pasted, not asked, and costly to match.
RATES_MAX_AGE_S = 12 * 60 * 60  # The ECB publishes once per working day.
# What `?` shows for each kind, by option; choosing a row types its example.
TIPS = {
    UNITS_OPTION: (
        PluginTip("5 km in mi", "Units, in German or English; also 100 °F in C, 1,5 GB in MB"),
    ),
    CURRENCIES_OPTION: (
        PluginTip("100 usd in eur", "Currencies at the ECB's rate of the day; also 50 € nach $"),
    ),
    DATES_OPTION: (
        PluginTip("heute + 3 wochen", "Date arithmetic; also today + 1 month"),
        PluginTip("tage bis 24.12.", "Days until or since a date; also days until 2026-12-24"),
        PluginTip("kw", "This calendar week; kw 45 or week 45 2027 for another"),
    ),
    TIMES_OPTION: (
        PluginTip("zeit in bangalore", "The time elsewhere; also tokyo time, time in utc+5:30"),
        PluginTip(
            "15:00 berlin in new york", "A time of day in another place; also 3pm pst to cet"
        ),
    ),
}


class AnswersPlugin(Plugin):
    """Answers units, currencies, dates and times elsewhere in the calculator's row."""

    id = "answers"
    label = "Answer"
    description = (
        "Converts units and currencies, counts dates and tells the time elsewhere, in the "
        "row above the results: 5 km in mi, 100 usd in eur, heute + 3 wochen, zeit in bangalore."
    )
    icon = str(ASSETS / "answers.svg")
    refresh_minutes = 360  # Fetches only when the kept rates are older than a day's half.
    options = (
        PluginOption(UNITS_OPTION, "Units", True, "5 km in mi, 100 °F in C, 1,5 GB in MB."),
        PluginOption(
            CURRENCIES_OPTION,
            "Currencies",
            True,
            "100 usd in eur, with the European Central Bank's rates, fetched once a day.",
        ),
        PluginOption(DATES_OPTION, "Dates", True, "heute + 3 wochen, days until 24.12., kw 45."),
        PluginOption(
            TIMES_OPTION, "Times elsewhere", True, "zeit in Bangalore, 15:00 Berlin in New York."
        ),
    )

    def __init__(self) -> None:
        self.places = Places()
        self.rates: ExchangeRates | None = None  # Replaced whole, so answers may read it.
        self.now: Callable[[], datetime] = lambda: datetime.now().astimezone()

    def refresh(self, context: PluginContext) -> list[PluginItem]:
        """Lists nothing: keeps the exchange rates of the day and loads the places."""
        if context.options[CURRENCIES_OPTION]:
            self.rates = _fresh_rates(context)
        if context.options[TIMES_OPTION]:
            self.places.load()
        return []

    def tips(self, context: PluginContext) -> tuple[PluginTip, ...]:
        """Examples of what the switched-on kinds understand, for the `?` help."""
        return tuple(
            tip for option, tips in TIPS.items() if context.options[option] for tip in tips
        )

    def answer(self, text: str, context: PluginContext) -> Answer | None:
        reply = self._reply(text, context)
        return Answer(reply.result, reply.detail) if reply is not None else None

    def _reply(self, text: str, context: PluginContext) -> Reply | None:
        """The first kind that understands the whole text: currencies, units, dates, times."""
        text = question(text)
        if len(text) > MAX_QUESTION_LENGTH:
            return None
        options = context.options
        now = self.now()
        if options[CURRENCIES_OPTION]:
            # Before the first refresh: what an earlier run kept. Only a refresh sets
            # self.rates, or an answer that read the old file could undo a new fetch.
            rates = self.rates or read_rates(context.data_dir)
            if found := convert_currency(text, rates, now.date()):
                return found
        if options[UNITS_OPTION] and (found := convert_units(text)):
            return found
        if options[DATES_OPTION] and (found := date_answer(text, now.date())):
            return found
        if options[TIMES_OPTION]:
            return time_answer(text, now, self.places)
        return None


def _fresh_rates(context: PluginContext) -> ExchangeRates | None:
    """The kept rates, fetched anew once they are old; offline keeps the old ones."""
    kept = read_rates(context.data_dir)
    if kept is not None and not _is_old(context.data_dir / RATES_FILE):
        return kept
    try:
        rates = fetch_rates()
        write_rates(context.data_dir, rates)
    except (OSError, HTTPException, ValueError) as exc:
        context.log.info("Exchange rates not updated, keeping those of %s: %s", _day(kept), exc)
        return kept
    context.log.info("Exchange rates of %s fetched", rates.day)
    return rates


def _is_old(path: Path) -> bool:
    try:
        return time.time() - path.stat().st_mtime >= RATES_MAX_AGE_S
    except OSError:
        return True


def _day(rates: ExchangeRates | None) -> str:
    return str(rates.day) if rates is not None else "no day"
