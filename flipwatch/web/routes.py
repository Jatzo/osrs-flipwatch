"""Dashboard pages."""

import re
from typing import Any

from flask import Blueprint, abort, jsonify, redirect, render_template, request, url_for
from werkzeug.wrappers import Response

from flipwatch.alerts import check_for_alerts, current_status
from flipwatch.api import ApiError
from flipwatch.config import EXCLUDED_ITEM_IDS
from flipwatch.models import Alert, Item, LatestPrice, Opportunity, PriceWindow
from flipwatch.planner import ROUND_HOURS, make_plan, plan_scan_settings
from flipwatch.runner import BACKTEST_DEFAULTS, STRATEGIES, BacktestRequestError, run_and_save
from flipwatch.scanner import ScanSettings, assess, margin_at, rank, scan
from flipwatch.store import MAX_INTEGER
from flipwatch.web import forms, market
from flipwatch.web.context import dashboard, store

bp = Blueprint("dashboard", __name__)

MAX_OPPORTUNITY_ROWS = 200
# An id too large for the database cannot exist, so the address is treated as unknown.
_ID = f"int(max={MAX_INTEGER})"
# A path on this site: a slash, then printable ASCII. Browsers drop tabs and newlines
# from an address, so "/<tab>/example.com" would otherwise leave the site.
_LOCAL_PATH = re.compile(r"/[!-~]*")

Page = str | Response | tuple[str | Response, int]


@bp.before_app_request
def refuse_cross_site_posts() -> Page | None:
    """Stop other websites from submitting the dashboard's forms through your browser.

    The dashboard has no login, so without this any page you visit could add to your
    watchlist or start a backtest. Browsers send Origin and Sec-Fetch-Site on such
    requests, so tools like curl that send neither are left alone.
    """
    if request.method != "POST":
        return None
    origin = request.headers.get("Origin")
    own_origin = request.host_url.rstrip("/")
    cross_site = request.headers.get("Sec-Fetch-Site") == "cross-site"
    if (origin is not None and origin != own_origin) or cross_site:
        return render_template("error.html", message="That request came from another site."), 403
    return None


@bp.app_context_processor
def alert_status() -> dict[str, int]:
    """The unread count for the header badge, and where the alert check should resume."""
    return {
        "unread_alerts": store().unread_alert_count(),
        "latest_alert_id": store().latest_alert_id(),
    }


@bp.get("/")
def opportunities() -> Page:
    settings, form = forms.scan_settings(request.args)
    app = dashboard()
    try:
        found = scan(
            app.client.mapping(), app.client.latest(), app.client.one_hour(), settings, app.clock()
        )
    except ApiError as exc:
        return render_template("opportunities.html", form=form, api_error=str(exc)), 502
    ranked = rank(found)
    return render_template(
        "opportunities.html",
        form=form,
        opportunities=ranked[:MAX_OPPORTUNITY_ROWS],
        total=len(ranked),
        watched=set(store().watchlist()),
    )


@bp.get("/plan")
def plan() -> Page:
    settings, free_to_play, form = forms.plan_settings(request.args)
    app = dashboard()
    try:
        found = scan(
            app.client.mapping(),
            app.client.latest(),
            app.client.one_hour(),
            plan_scan_settings(free_to_play),
            app.clock(),
        )
    except ApiError as exc:
        page = render_template("plan.html", form=form, api_error=str(exc), round_hours=ROUND_HOURS)
        return page, 502
    return render_template(
        "plan.html", form=form, plan=make_plan(found, settings), round_hours=ROUND_HOURS
    )


@bp.get(f"/item/<{_ID}:item_id>")
def item(item_id: int) -> Page:
    app = dashboard()
    chart_range = request.args.get("range", "24h")
    if chart_range not in market.CHART_RANGES:
        chart_range = "24h"
    try:
        items = app.client.mapping()
        latest = app.client.latest().get(item_id)
        hourly = app.client.one_hour().get(item_id)
    except ApiError as exc:
        return render_template("error.html", message=str(exc)), 502
    found = items.get(item_id)
    if found is None:
        abort(404)

    now = app.clock()
    opportunity, reason = assess(found, latest, hourly, ScanSettings(), now)
    history = market.item_history(
        store(), app.client, item_id, market.CHART_RANGES[chart_range], now
    )
    return render_template(
        "item.html",
        item=found,
        latest=latest,
        summary=margin_at(found, latest),
        opportunity=opportunity,
        reason=reason,
        history=history,
        chart=market.price_chart(history.windows),
        chart_range=chart_range,
        ranges=list(market.CHART_RANGES),
        watched=item_id in store().watchlist(),
    )


@bp.get("/search")
def search() -> Page:
    query = request.args.get("q", "")
    try:
        matches = market.find_items(dashboard().client.mapping(), query)
    except ApiError as exc:
        return render_template("error.html", message=str(exc)), 502
    if len(matches) == 1:
        return redirect(url_for("dashboard.item", item_id=matches[0].id))
    return render_template("search.html", query=query, matches=matches)


@bp.get("/watchlist")
def watchlist() -> Page:
    return _render_watchlist()


@bp.post("/watchlist")
def watchlist_add() -> Page:
    query = request.form.get("item", "")
    try:
        matches = market.find_items(dashboard().client.mapping(), query)
    except ApiError as exc:
        return _render_watchlist(api_error=str(exc), status=502)
    if len(matches) != 1:
        problem = "No item matches" if not matches else f"{len(matches)} items match"
        return _render_watchlist(error=f"{problem} {query!r}. Try the exact name or id.")
    return _watch(matches[0].id, url_for("dashboard.watchlist"))


@bp.post(f"/watchlist/<{_ID}:item_id>/add")
def watch_item(item_id: int) -> Page:
    return _watch(item_id, url_for("dashboard.item", item_id=item_id))


@bp.post(f"/watchlist/<{_ID}:item_id>/remove")
def unwatch_item(item_id: int) -> Page:
    store().unwatch(item_id)
    return redirect(_safe_next(url_for("dashboard.watchlist")))


@bp.get("/backtests")
def backtests() -> Page:
    _, form = forms.backtest_request({})
    return _render_backtests(form)


@bp.post("/backtests")
def start_backtest() -> Page:
    backtest, form = forms.backtest_request(request.form)
    if backtest is None:
        return _render_backtests(form, status=400)
    try:
        saved = run_and_save(store(), backtest, dashboard().clock())
    except BacktestRequestError as exc:
        form.errors.append(f"The backtest could not run: {exc}.")
        return _render_backtests(form, status=400)
    return redirect(url_for("dashboard.backtest", run_id=saved.run_id))


@bp.get(f"/backtests/<{_ID}:run_id>")
def backtest(run_id: int) -> Page:
    result = store().backtest_run(run_id)
    if result is None:
        abort(404)
    return render_template(
        "backtest.html",
        run_id=run_id,
        result=result,
        traded=[item for item in result.items if item.filled],
        chart=market.equity_chart(result.equity_curve),
    )


@bp.get("/alerts")
def alerts() -> Page:
    app = dashboard()
    history = store().alerts()
    rules = app.settings.alerts

    def judge(
        item: Item, price: LatestPrice | None, window: PriceWindow | None, now: float
    ) -> tuple[Opportunity | None, str | None]:
        return current_status(item, price, window, rules, now)

    statuses: dict[int, market.ItemStatus] = {}
    api_error = None
    try:
        statuses = market.item_statuses(
            app.client, (a.item_id for a in history), judge, app.clock()
        )
    except ApiError as exc:
        api_error = str(exc)
    rows = [{"alert": alert, "status": statuses.get(alert.item_id)} for alert in history]
    return render_template("alerts.html", rows=rows, rules=rules, api_error=api_error)


@bp.post("/alerts/read")
def mark_alerts_read() -> Page:
    store().mark_alerts_read()
    return redirect(url_for("dashboard.alerts"))


@bp.post("/alerts/check")
def check_alerts() -> Page:
    """Raise any new alerts, then return every alert after the one the page last saw."""
    app = dashboard()
    since = max(0, min(request.args.get("since", type=int, default=0), MAX_INTEGER))
    error = None
    try:
        check_for_alerts(app.client, store(), app.settings.alerts, app.clock())
    except ApiError as exc:
        error = str(exc)
    new = store().alerts_after(since)
    body = {
        "alerts": [_alert_json(alert) for alert in new],
        "unread": store().unread_alert_count(),
        "latestId": new[-1].id if new else since,
        "error": error,
    }
    return jsonify(body), 502 if error else 200


@bp.app_errorhandler(404)
def not_found(_: Exception) -> Page:
    return render_template("error.html", message="There is nothing at this address."), 404


def _render_watchlist(
    error: str | None = None, api_error: str | None = None, status: int = 200
) -> Page:
    app = dashboard()
    rows: list[market.ItemStatus] = []
    if api_error is None:
        try:
            statuses = market.item_statuses(
                app.client, store().watchlist(), _judge_by_scan_defaults, app.clock()
            )
        except ApiError as exc:
            api_error = str(exc)
        else:
            rows = list(statuses.values())
    page = render_template("watchlist.html", rows=rows, error=error, api_error=api_error)
    return page, 502 if api_error else status


def _judge_by_scan_defaults(
    item: Item, price: LatestPrice | None, window: PriceWindow | None, now: float
) -> tuple[Opportunity | None, str | None]:
    return assess(item, price, window, ScanSettings(), now)


def _watch(item_id: int, default_next: str) -> Page:
    if item_id in EXCLUDED_ITEM_IDS:
        return _render_watchlist(error="That item is excluded from tracking.", status=400)
    try:
        known = item_id in dashboard().client.mapping()
    except ApiError as exc:
        return _render_watchlist(api_error=str(exc), status=502)
    if not known:
        abort(404)
    store().watch(item_id, added_at=int(dashboard().clock()))
    return redirect(_safe_next(default_next))


def _render_backtests(form: forms.Form, status: int = 200) -> Page:
    page = render_template(
        "backtests.html",
        runs=store().backtest_runs(),
        form=form,
        strategies=list(STRATEGIES),
        defaults=BACKTEST_DEFAULTS,
    )
    return page, status


def _alert_json(alert: Alert) -> dict[str, Any]:
    return {
        "id": alert.id,
        "itemName": alert.item_name,
        "margin": alert.margin,
        "potentialProfit": alert.potential_profit,
        "confidence": alert.confidence,
        "url": url_for("dashboard.item", item_id=alert.item_id),
    }


def _safe_next(default: str) -> str:
    """Only follow a `next` value that stays on this site."""
    target = request.form.get("next", "")
    # Browsers read a backslash as a slash, so one anywhere in the path is refused.
    if _LOCAL_PATH.fullmatch(target) and not target.startswith("//") and "\\" not in target:
        return target
    return default
