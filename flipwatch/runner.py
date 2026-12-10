"""Read the backtest options a person typed, run the backtest and save the result.

Shared by the command line and the dashboard, so both accept the same values, in the
same units, with the same messages, and run backtests the same way.
"""

import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from flipwatch.api import TIMESTEP_SECONDS
from flipwatch.backtest import BacktestResult, BacktestSettings, Strategy, run_backtest
from flipwatch.coins import parse_coins
from flipwatch.config import SECONDS_PER_DAY
from flipwatch.store import Store
from flipwatch.strategies import DipBuy, MarginFlip

STRATEGIES: dict[str, Callable[[], Strategy]] = {"margin": MarginFlip, "dip": DipBuy}

# Ten years is far more history than the default retention keeps, and there are fewer
# than 10,000 tradeable items, so anything above these is a typing mistake.
MAX_DAYS = 3_650
MAX_TOP = 10_000
# The longest an offer may stay open. Anything longer is a typing mistake, and a huge
# value cannot be turned into a whole number of seconds.
MAX_OFFER_HOURS = 365 * 24

# Up to 18 digits, with commas only as thousands marks, so "1,0" is not read as 10. The
# length limit keeps every value small enough to compare and to store.
_WHOLE_NUMBER = re.compile(r"[0-9]{1,18}|[0-9]{1,3}(,[0-9]{3}){1,5}", re.ASCII)
_ITEM_ID = re.compile(r"0*[1-9][0-9]{0,17}", re.ASCII)


class BacktestRequestError(Exception):
    """Raised when a backtest cannot run with the stored data, with a message for the user."""


@dataclass(frozen=True)
class BacktestRequest:
    strategy: str = "margin"
    timestep: str = "5m"
    # Without an explicit start, the most recent `days` of data before `end` are used.
    days: int = 7
    start: int | None = None
    # Without an explicit end, the backtest runs up to the newest stored window.
    end: int | None = None
    # Without explicit items, the `top` most traded items in the period are used.
    item_ids: tuple[int, ...] = ()
    top: int = 50
    settings: BacktestSettings = field(default_factory=BacktestSettings)


@dataclass(frozen=True)
class BacktestInput:
    """The backtest options as a person typed them. An empty value means the default.

    Fill share is a percentage, offer hours are hours, capital is an amount such as 50m,
    dates are YYYY-MM-DD in UTC and items are ids separated by spaces or commas. A start
    replaces days, and items replace top.
    """

    strategy: str = ""
    timestep: str = ""
    days: str = ""
    start: str = ""
    end: str = ""
    items: str = ""
    top: str = ""
    capital: str = ""
    fill_share: str = ""
    offer_hours: str = ""


@dataclass(frozen=True)
class Problem:
    """One option that cannot be used. The message reads on from the option's name."""

    field: str
    message: str


class BacktestInputError(Exception):
    """Raised when typed options cannot be used, with one problem for each bad option."""

    def __init__(self, problems: list[Problem]) -> None:
        super().__init__("; ".join(f"{p.field} {p.message}" for p in problems))
        self.problems = problems


def _default_input() -> BacktestInput:
    request = BacktestRequest()
    return BacktestInput(
        strategy=request.strategy,
        timestep=request.timestep,
        days=str(request.days),
        top=str(request.top),
        capital=str(request.settings.starting_capital),
        fill_share=f"{request.settings.fill_share * 100:g}",
        offer_hours=f"{request.settings.offer_lifetime_seconds / 3600:g}",
    )


# The defaults in the units people type, taken from the request so the two cannot differ.
BACKTEST_DEFAULTS = _default_input()


def read_backtest_request(typed: BacktestInput) -> BacktestRequest:
    """Turn typed options into a request, or raise with every option that is wrong."""
    problems: list[Problem] = []
    strategy = _read(typed, "strategy", _one_of(list(STRATEGIES)), problems)
    timestep = _read(typed, "timestep", _one_of(list(TIMESTEP_SECONDS)), problems)
    days = _read(typed, "days", _whole_number(1, MAX_DAYS), problems)
    start = _read_optional(typed, "start", _date, problems)
    end = _read_optional(typed, "end", _date, problems)
    item_ids = _read_optional(typed, "items", _item_ids, problems)
    top = _read(typed, "top", _whole_number(1, MAX_TOP), problems)
    capital = _read(typed, "capital", _capital, problems)
    fill_share = _read(typed, "fill_share", _share_from_percent, problems)
    offer_seconds = _read(typed, "offer_hours", _seconds_from_hours, problems)
    if problems:
        raise BacktestInputError(problems)
    return BacktestRequest(
        strategy=strategy,
        timestep=timestep,
        days=days,
        start=start,
        end=end,
        item_ids=item_ids or (),
        top=top,
        settings=BacktestSettings(
            starting_capital=capital,
            fill_share=fill_share,
            offer_lifetime_seconds=offer_seconds,
        ),
    )


@dataclass(frozen=True)
class SavedRun:
    run_id: int
    result: BacktestResult


def run_and_save(store: Store, request: BacktestRequest, now: float) -> SavedRun:
    if request.strategy not in STRATEGIES:
        raise BacktestRequestError(f"unknown strategy {request.strategy!r}")
    if request.timestep not in TIMESTEP_SECONDS:
        raise BacktestRequestError(f"unknown timestep {request.timestep!r}")
    if not 1 <= request.days <= MAX_DAYS:
        raise BacktestRequestError(f"days must be 1 to {MAX_DAYS:,}, got {request.days:,}")
    if not 1 <= request.top <= MAX_TOP:
        raise BacktestRequestError(f"top must be 1 to {MAX_TOP:,}, got {request.top:,}")

    end = store.latest_window_end(request.timestep) if request.end is None else request.end
    if end is None:
        raise BacktestRequestError(f"no {request.timestep} data stored yet")
    start = end - request.days * SECONDS_PER_DAY if request.start is None else request.start
    if start >= end:
        raise BacktestRequestError("the start must be before the end")

    items = store.items()
    item_ids = list(request.item_ids) or store.top_items_by_volume(
        request.timestep, start, end, request.top
    )
    unusable = [i for i in item_ids if i not in items or items[i].buy_limit is None]
    if unusable:
        raise BacktestRequestError(f"no stored item with a buy limit for ids {unusable}")
    windows = store.windows_between(request.timestep, start, end, item_ids)
    if not windows:
        raise BacktestRequestError("no stored data for those items in that period")

    result = run_backtest(
        STRATEGIES[request.strategy](),
        windows,
        {i: items[i] for i in item_ids},
        TIMESTEP_SECONDS[request.timestep],
        start,
        end,
        request.settings,
    )
    return SavedRun(store.save_backtest(result, created_at=int(now)), result)


def _read[T](
    typed: BacktestInput, name: str, reader: Callable[[str], T], problems: list[Problem]
) -> T:
    """Read an option that has a default.

    A bad value is noted and the default stands in, so the other options are still checked.
    """
    default = getattr(BACKTEST_DEFAULTS, name)
    try:
        return reader(getattr(typed, name).strip() or default)
    except ValueError as exc:
        problems.append(Problem(name, str(exc)))
        return reader(default)


def _read_optional[T](
    typed: BacktestInput, name: str, reader: Callable[[str], T], problems: list[Problem]
) -> T | None:
    """Read an option that may be left out. A bad value is noted and treated as left out."""
    text = getattr(typed, name).strip()
    if not text:
        return None
    try:
        return reader(text)
    except ValueError as exc:
        problems.append(Problem(name, str(exc)))
        return None


def _quoted(text: str) -> str:
    """The typed value for a message, cut short so a huge paste does not fill the screen."""
    return repr(text if len(text) <= 40 else text[:40] + "...")


def _one_of(options: list[str]) -> Callable[[str], str]:
    def read(text: str) -> str:
        if text not in options:
            raise ValueError(f"must be one of {', '.join(options)}, got {_quoted(text)}")
        return text

    return read


def _whole_number(low: int, high: int) -> Callable[[str], int]:
    def read(text: str) -> int:
        digits = text.replace(",", "")
        if not _WHOLE_NUMBER.fullmatch(text) or not low <= int(digits) <= high:
            raise ValueError(
                f"must be a whole number from {low:,} to {high:,}, got {_quoted(text)}"
            )
        return int(digits)

    return read


def _date(text: str) -> int:
    try:
        day = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        raise ValueError(f"should look like 2026-10-01, got {_quoted(text)}") from None
    return int(day.timestamp())


def _item_ids(text: str) -> tuple[int, ...]:
    parts = text.replace(",", " ").split()
    if not parts or not all(_ITEM_ID.fullmatch(part) for part in parts):
        raise ValueError(f"should be item ids separated by spaces or commas, got {_quoted(text)}")
    return tuple(int(part) for part in parts)


def _capital(text: str) -> int:
    try:
        return parse_coins(text)
    except ValueError:
        raise ValueError(f"should look like 50m, 1.5b or 250000, got {_quoted(text)}") from None


def _number(text: str) -> float:
    # A comma is not removed here: in "2,5" it could be a decimal point or a thousands mark.
    # float() also reads "4_0" as 40 and digits from other scripts, which nobody means.
    try:
        number = float(text) if text.isascii() and "_" not in text else math.nan
    except ValueError:
        number = math.nan
    if not math.isfinite(number):
        raise ValueError(f"must be a number, got {_quoted(text)}")
    return number


def _share_from_percent(text: str) -> float:
    percent = _number(text)
    if not 0 < percent <= 100:
        raise ValueError(f"must be a percentage above 0 and up to 100, got {_quoted(text)}")
    return percent / 100


def _seconds_from_hours(text: str) -> int:
    hours = _number(text)
    if hours * 3600 < 1 or hours > MAX_OFFER_HOURS:
        raise ValueError(
            f"must be from one second to {MAX_OFFER_HOURS:,} hours, got {_quoted(text)}"
        )
    return round(hours * 3600)
