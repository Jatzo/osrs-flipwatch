import json
import re
from collections.abc import Iterator
from dataclasses import asdict
from pathlib import Path

import pytest

from flipwatch.backtest import BacktestSettings
from flipwatch.models import Item, PriceWindow
from flipwatch.runner import (
    BacktestInput,
    BacktestInputError,
    BacktestRequest,
    BacktestRequestError,
    read_backtest_request,
    run_and_save,
)
from flipwatch.store import Store

T0 = 1_791_000_000


def make_item(item_id: int, buy_limit: int | None = 5_000) -> Item:
    return Item(item_id, f"Item {item_id}", True, buy_limit, 100, 60, 40, "")


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store.open(tmp_path / "flipwatch.sqlite3") as opened:
        opened.save_items([make_item(1), make_item(2), make_item(3, buy_limit=None)])
        for i in range(24):
            timestamp = T0 + i * 300
            windows = {
                item_id: PriceWindow(item_id, timestamp, 1_200, 1_000 * item_id, 1_000, 1_000)
                for item_id in (1, 2, 3)
            }
            opened.save_snapshot("5m", timestamp, windows, collected_at=timestamp)
        yield opened


def test_defaults_use_the_newest_data_and_most_traded_items(store: Store) -> None:
    saved = run_and_save(store, BacktestRequest(days=1), now=T0 + 10_000)

    assert saved.result.end == T0 + 24 * 300
    assert saved.result.universe == [1, 2]
    assert store.backtest_run(saved.run_id) == saved.result


def test_explicit_items_and_settings(store: Store) -> None:
    request = BacktestRequest(
        strategy="dip",
        item_ids=(1,),
        settings=BacktestSettings(starting_capital=1_000_000),
    )

    saved = run_and_save(store, request, now=T0)

    assert saved.result.strategy == "dip"
    assert saved.result.universe == [1]
    assert saved.result.settings.starting_capital == 1_000_000


@pytest.mark.parametrize(
    ("request_", "message"),
    [
        (BacktestRequest(strategy="martingale"), "unknown strategy"),
        (BacktestRequest(timestep="10m"), "unknown timestep"),
        (BacktestRequest(days=0), "days must be 1 to 3,650"),
        (BacktestRequest(days=10**20), "days must be 1 to 3,650"),
        (BacktestRequest(top=0), "top must be 1 to 10,000"),
        (BacktestRequest(top=10**20), "top must be 1 to 10,000"),
        (BacktestRequest(timestep="1h"), "no 1h data stored yet"),
        (BacktestRequest(start=T0 + 10_000, end=T0), "start must be before the end"),
        (BacktestRequest(item_ids=(3,)), "no stored item with a buy limit for ids [3]"),
        (BacktestRequest(start=T0 - 10_000, end=T0 - 5_000), "no stored data"),
        (BacktestRequest(end=0), "no stored data"),
        (BacktestRequest(start=0, end=T0), "no stored data"),
    ],
)
def test_errors(store: Store, request_: BacktestRequest, message: str) -> None:
    with pytest.raises(BacktestRequestError, match=re.escape(message)):
        run_and_save(store, request_, now=T0)


def test_runs_saved_before_the_universe_was_recorded_still_load(store: Store) -> None:
    saved = run_and_save(store, BacktestRequest(), now=T0)
    old = asdict(saved.result)
    del old["universe"]
    with store._conn:
        store._conn.execute(
            "UPDATE backtest_runs SET result = ? WHERE id = ?", (json.dumps(old), saved.run_id)
        )

    loaded = store.backtest_run(saved.run_id)

    assert loaded is not None
    assert loaded.universe == []


class TestReadBacktestRequest:
    def test_nothing_typed_gives_the_defaults(self) -> None:
        assert read_backtest_request(BacktestInput()) == BacktestRequest()

    def test_typed_values_are_converted_from_the_units_people_use(self) -> None:
        request = read_backtest_request(
            BacktestInput(
                strategy="dip",
                timestep="1h",
                days="1,000",
                start="2026-10-01",
                end="2026-10-03",
                items="4151, 11802 2",
                top="5",
                capital="1.5b",
                fill_share="5",
                offer_hours="2",
            )
        )

        assert request == BacktestRequest(
            strategy="dip",
            timestep="1h",
            days=1_000,
            start=1_790_812_800,
            end=1_790_985_600,
            item_ids=(4151, 11802, 2),
            top=5,
            settings=BacktestSettings(
                starting_capital=1_500_000_000,
                fill_share=0.05,
                offer_lifetime_seconds=7_200,
            ),
        )

    def test_surrounding_spaces_are_ignored(self) -> None:
        assert read_backtest_request(BacktestInput(days=" 3 ", capital=" 2m ")).days == 3

    @pytest.mark.parametrize(
        ("field", "typed", "message"),
        [
            ("strategy", "martingale", "must be one of margin, dip, got 'martingale'"),
            ("timestep", "10m", "must be one of 5m, 1h, 6h, 24h, got '10m'"),
            ("days", "0", "must be a whole number from 1 to 3,650, got '0'"),
            ("days", "7.5", "must be a whole number from 1 to 3,650, got '7.5'"),
            ("days", "nan", "must be a whole number from 1 to 3,650, got 'nan'"),
            ("days", str(10**20), "must be a whole number from 1 to 3,650"),
            ("days", "9" * 5_000, "must be a whole number from 1 to 3,650"),
            ("days", "1,0", "must be a whole number from 1 to 3,650, got '1,0'"),
            ("top", "0", "must be a whole number from 1 to 10,000, got '0'"),
            ("top", str(10**20), "must be a whole number from 1 to 10,000"),
            ("start", "October", "should look like 2026-10-01, got 'October'"),
            ("end", "2026-13-40", "should look like 2026-10-01, got '2026-13-40'"),
            ("items", "whip", "should be item ids separated by spaces or commas, got 'whip'"),
            ("items", "\u00b2", "should be item ids separated by spaces or commas"),
            ("items", "0", "should be item ids separated by spaces or commas, got '0'"),
            ("items", "9" * 5_000, "should be item ids separated by spaces or commas"),
            ("capital", "loads", "should look like 50m, 1.5b or 250000, got 'loads'"),
            ("capital", "0", "should look like 50m, 1.5b or 250000, got '0'"),
            ("capital", "9" * 400, "should look like 50m, 1.5b or 250000"),
            ("fill_share", "0", "must be a percentage above 0 and up to 100, got '0'"),
            ("fill_share", "150", "must be a percentage above 0 and up to 100, got '150'"),
            ("fill_share", "lots", "must be a number, got 'lots'"),
            ("items", ", ,", "should be item ids separated by spaces or commas, got ', ,'"),
            ("offer_hours", "inf", "must be a number, got 'inf'"),
            ("offer_hours", "2,5", "must be a number, got '2,5'"),
            ("offer_hours", "4_0", "must be a number, got '4_0'"),
            ("offer_hours", "0.0001", "must be from one second to 8,760 hours, got '0.0001'"),
            ("offer_hours", "1e308", "must be from one second to 8,760 hours, got '1e308'"),
        ],
    )
    def test_a_bad_value_names_its_field_and_says_what_is_allowed(
        self, field: str, typed: str, message: str
    ) -> None:
        with pytest.raises(BacktestInputError) as raised:
            read_backtest_request(BacktestInput(**{field: typed}))

        (problem,) = raised.value.problems
        assert problem.field == field
        assert problem.message.startswith(message)

    def test_a_very_long_value_is_cut_short_in_the_message(self) -> None:
        with pytest.raises(BacktestInputError) as raised:
            read_backtest_request(BacktestInput(days="9" * 5_000))

        assert raised.value.problems[0].message.endswith(f"got '{'9' * 40}...'")

    def test_every_problem_is_reported_at_once(self) -> None:
        with pytest.raises(BacktestInputError) as raised:
            read_backtest_request(BacktestInput(days="0", capital="loads", offer_hours="-1"))

        assert [p.field for p in raised.value.problems] == ["days", "capital", "offer_hours"]
