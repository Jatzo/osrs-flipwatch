"""Read dashboard form input into scan and backtest settings.

Bad values fall back to the default and are reported back, so a typo in a filter shows
a message instead of an error page.
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass, field

from flipwatch.coins import parse_coins
from flipwatch.planner import PlanSettings
from flipwatch.runner import (
    BACKTEST_DEFAULTS,
    BacktestInput,
    BacktestInputError,
    BacktestRequest,
    read_backtest_request,
)
from flipwatch.scanner import NoLimitPolicy, ScanSettings

MEMBERSHIP = {"any": None, "members": True, "f2p": False}
# The name each backtest field has on the page, which starts the notice about it.
_BACKTEST_LABELS = {
    "strategy": "Strategy",
    "timestep": "Windows",
    "days": "Days",
    "start": "Start date",
    "end": "End date",
    "items": "Items",
    "top": "Top items",
    "capital": "Starting capital",
    "fill_share": "Fill share",
    "offer_hours": "Offer hours",
}


@dataclass
class Form:
    """Raw values to show back in the form, and any problems found reading them."""

    values: dict[str, str] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def number(self, args: Mapping[str, str], name: str, label: str, default: float) -> float:
        raw = args.get(name, "").strip().replace(",", "")
        self.values[name] = raw
        if not raw:
            return default
        try:
            value = float(raw)
        except ValueError:
            value = -1
        # float() also accepts "nan" and "inf", which no setting can use.
        if not math.isfinite(value) or value < 0:
            self.errors.append(f"{label} must be a number of zero or more, so it was ignored.")
            return default
        return value

    def choice(self, args: Mapping[str, str], name: str, options: list[str], default: str) -> str:
        raw = args.get(name, default)
        value = raw if raw in options else default
        self.values[name] = value
        return value


def scan_settings(args: Mapping[str, str]) -> tuple[ScanSettings, Form]:
    defaults = ScanSettings()
    form = Form()
    min_margin = form.number(args, "min_margin", "Minimum margin", defaults.min_margin)
    min_profit = form.number(args, "min_profit", "Minimum profit", defaults.min_profit)
    min_roi = form.number(args, "min_roi", "Minimum ROI", defaults.min_roi * 100)
    min_volume = form.number(args, "min_volume", "Minimum volume", defaults.min_volume)
    max_price = form.number(args, "max_price", "Maximum buy price", 0)
    membership = form.choice(args, "membership", list(MEMBERSHIP), "any")
    no_limit = form.choice(args, "no_limit", [p.value for p in NoLimitPolicy], "skip")
    settings = ScanSettings(
        min_margin=int(min_margin),
        min_profit=int(min_profit),
        min_roi=min_roi / 100,
        min_volume=int(min_volume),
        max_buy_price=int(max_price) or None,
        members=MEMBERSHIP[membership],
        no_limit_policy=NoLimitPolicy(no_limit),
    )
    return settings, form


def backtest_request(args: Mapping[str, str]) -> tuple[BacktestRequest | None, Form]:
    """Read the backtest form. Returns no request when a field is wrong."""
    form = Form(values={name: args.get(name, "").strip() for name in _BACKTEST_LABELS})
    try:
        request = read_backtest_request(BacktestInput(**form.values))
    except BacktestInputError as exc:
        form.errors += [f"{_BACKTEST_LABELS[p.field]} {p.message}." for p in exc.problems]
        request = None
    # The two drop-down lists show the default as chosen when nothing was picked.
    for name in ("strategy", "timestep"):
        form.values[name] = form.values[name] or getattr(BACKTEST_DEFAULTS, name)
    return request, form


def plan_settings(args: Mapping[str, str]) -> tuple[PlanSettings, bool, Form]:
    """Read the plan form. Returns the settings and whether to plan free to play items only."""
    defaults = PlanSettings()
    form = Form()
    capital = _capital(args, form, defaults.capital)
    slots = form.number(args, "slots", "Slots", defaults.slots)
    min_confidence = form.number(
        args, "min_confidence", "Minimum confidence", defaults.min_confidence
    )
    membership = form.choice(args, "membership", ["any", "f2p"], "any")
    if slots < 1 or min_confidence > 100:
        form.errors.append("Slots must be at least 1 and confidence 0 to 100.")
        slots, min_confidence = defaults.slots, defaults.min_confidence
    settings = PlanSettings(capital=capital, slots=int(slots), min_confidence=int(min_confidence))
    return settings, membership == "f2p", form


def _capital(args: Mapping[str, str], form: Form, default: int) -> int:
    raw = args.get("capital", "").strip()
    form.values["capital"] = raw
    if not raw:
        return default
    try:
        return parse_coins(raw)
    except ValueError:
        form.errors.append("Starting capital should look like 50m, 1.5b or 250000.")
        return default
