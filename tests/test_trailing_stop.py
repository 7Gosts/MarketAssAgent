from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.asset_catalog import clear_asset_catalog_cache
import infrastructure.persistence.paper_trading_repository as repo_module
from domain.trading.paper_trading_service import PaperTradingService
from infrastructure.persistence.models import Base
from infrastructure.persistence.paper_trading_repository import PaperTradingRepository
from tools.sim_account import simulate_open_position
from tests.test_higher_timeframe import NOW, _channel_rows

SESSION_ID = "feishu_trailing"
INTERVAL = "4h"
LAST_BAR_TIME = (NOW - timedelta(hours=8)).isoformat()


def _database(monkeypatch, tmp_path: Path):
    config_path = tmp_path / "market_config.json"
    config_path.write_text(json.dumps({
        "default_symbols": [],
        "assets": [
            {"symbol": "ETH_USDT", "name": "Ethereum", "market": "CRYPTO", "data_symbol": "ETH_USDT"},
            {"symbol": "600600.SH", "name": "Tsingtao Brewery", "market": "CN_STOCK", "data_symbol": "600600"},
        ],
    }), encoding="utf-8")
    monkeypatch.setenv("MARKETASSAGENT_MARKET_CONFIG", str(config_path))
    clear_asset_catalog_cache()
    engine = create_engine(f"sqlite:///{tmp_path / 'trailing_stop.sqlite3'}")
    TestingSession = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(repo_module, "get_session", lambda: TestingSession())
    monkeypatch.setattr("tools.plan_tracking.fetch_market_data", lambda **_: {"status": "error"})
    return TestingSession


def _open(symbol: str, direction: str, **extra):
    result = simulate_open_position(**{
        "session_id": SESSION_ID, "symbol": symbol, "direction": direction,
        "entry_price": 400.0, "stop_loss": 420.0 if direction == "short" else 380.0,
        "position_state": "open", "exit_style": "trailing_stop", "interval": INTERVAL, **extra,
    })
    assert result["status"] == "success", result
    return result


def _bars(direction: str, *, last_open: datetime | None = None):
    """按订单的分析周期（4h）给出 K 线；其他周期返回错误。"""
    def fetch(*, symbol, interval: str):
        if interval != INTERVAL:
            return {"status": "error", "message": f"unexpected interval {interval}"}
        return {"status": "success", "data": _bars_for(direction, last_open=last_open), "interval": interval}
    return fetch


def _bars_for(direction: str, *, last_open: datetime | None = None) -> list[dict]:
    """4h K 线：默认最后一根已收盘 K 线在 NOW 前 8 小时，收盘 438；ATR=3，多单跟踪位 429。"""
    step = {"long": 2.0, "short": -2.0}.get(direction, 0.0)
    last_open = last_open or NOW - timedelta(hours=8)
    rows = []
    for index in range(70):
        close = 300 + step * index
        rows.append({
            "time": (last_open - timedelta(hours=4 * (70 - 1 - index))).isoformat(),
            "open": close, "high": close + 1, "low": close - 1, "close": close, "volume": 10,
        })
    return rows


def _stop(order_id: str) -> tuple[float | None, dict]:
    repo = PaperTradingRepository()
    try:
        bundle = repo.get_order_bundle(order_id=order_id)
        return bundle.order.stop_loss, (bundle.idea.meta_json or {}).get("plan") or {}
    finally:
        repo.close()


def _set_last_price(order_id: str, price: float) -> None:
    """价格跟踪记录里的最近成交价；跟踪止损不会越过它。"""
    repo = PaperTradingRepository()
    try:
        repo.commit_tracking_state(order_id=order_id, state={
            "price_tracking": {"last_trade_id": "0", "last_price": price},
        })
    finally:
        repo.close()


def test_trailing_stop_ratchets_once_per_bar_of_the_order_interval(monkeypatch, tmp_path: Path):
    _database(monkeypatch, tmp_path)
    service = PaperTradingService()
    long_order = _open("ETH_USDT", "long")
    short_order = _open("ETH_USDT", "short")
    fixed = _open("ETH_USDT", "long", exit_style="fixed_target", take_profit=500.0)
    pending = _open("ETH_USDT", "long", position_state="pending")
    _set_last_price(long_order["order_id"], 450.0)
    _set_last_price(short_order["order_id"], 160.0)  # 空单的市价低于它的止损价 420
    for order_id in (fixed["order_id"], pending["order_id"]):
        _set_last_price(order_id, 450.0)
    try:
        # 最新一根已收盘 4h K 线收盘 438、ATR 为 3：多单止损上移到 438 - 3 × 3。
        counts = service.update_trailing_stops(market_fetcher=_bars("long"))
        assert counts["checked"] == 2  # 持仓中的跟踪止损订单；挂单和固定止盈订单不计入
        assert counts["updated"] == 1
        assert counts["items"][0]["order_id"] == long_order["order_id"]
        stop, plan = _stop(long_order["order_id"])
        assert stop == 429.0
        assert plan["trailing_stop"] == {"bar_time": LAST_BAR_TIME, "stop": 429.0}
        assert _stop(short_order["order_id"])[0] == 420.0  # 171 低于原止损，空单止损不下移

        # 换一根 4h K 线后多单的跟踪位更低，止损不回落；空单上移到 162 + 3 × 3。
        counts = service.update_trailing_stops(market_fetcher=_bars("short", last_open=NOW - timedelta(hours=4)))
        assert (counts["checked"], counts["updated"]) == (2, 1)
        assert _stop(long_order["order_id"])[0] == 429.0
        assert _stop(short_order["order_id"]) == (
            171.0, {"plan_type": "unlabeled", "trend_direction": None, "initial_stop": 420.0, "exit_style": "trailing_stop",
                    "destination": None,
                    "trailing_stop": {"bar_time": (NOW - timedelta(hours=4)).isoformat(), "stop": 171.0}},
        )

        # K 线取不到时本轮不更新，下一轮再试。
        counts = service.update_trailing_stops(market_fetcher=lambda **_: {"status": "error"})
        assert (counts["checked"], counts["updated"], counts["failed"]) == (2, 0, 2)
        assert _stop(long_order["order_id"])[0] == 429.0

        assert _stop(fixed["order_id"]) == (380.0, {
            "plan_type": "unlabeled", "trend_direction": None, "initial_stop": 380.0, "exit_style": "fixed_target",
            "destination": None,
        })
        assert "trailing_stop" not in _stop(pending["order_id"])[1]

        # 上移后的止损价由原有的价格事件平仓逻辑使用。
        repo = PaperTradingRepository()
        baseline_time = repo.get_order_bundle(order_id=long_order["order_id"]).order.created_at
        repo.close()
        counts = service.track_active_orders(
            session_id=SESSION_ID, symbol="ETHUSDT",
            trade_fetcher=lambda _symbol, last_id=None: {"status": "success", "events": [
                {"trade_id": "2", "time": (baseline_time + timedelta(seconds=1)).isoformat(), "price": 420.0},
            ]},
        )
        closed = [item for item in counts["items"] if item.get("order_id") == long_order["order_id"]]
        assert closed[0]["event_type"] == "order_closed_sl"
        assert closed[0]["order_status"] == "closed"
    finally:
        service.close()
        clear_asset_catalog_cache()


def test_trailing_stop_never_moves_past_the_latest_traded_price(monkeypatch, tmp_path: Path):
    _database(monkeypatch, tmp_path)
    service = PaperTradingService()
    dipped = _open("ETH_USDT", "long")
    fresh = _open("ETH_USDT", "long")
    # 最新 4h 收盘 438，跟踪位 429；市价已经跌到 410，这时把止损设到 429 会记下一笔并不存在的盈利。
    _set_last_price(dipped["order_id"], 410.0)
    try:
        counts = service.update_trailing_stops(market_fetcher=_bars("long"))
        assert (counts["checked"], counts["updated"]) == (2, 0)
        assert _stop(dipped["order_id"])[0] == 380.0  # 没有最近成交价的订单也先不更新

        _set_last_price(dipped["order_id"], 450.0)
        counts = service.update_trailing_stops(market_fetcher=_bars("long"))
        assert (counts["checked"], counts["updated"]) == (2, 1)
        assert _stop(dipped["order_id"])[0] == 429.0
    finally:
        service.close()
        clear_asset_catalog_cache()


def test_trailing_stop_is_limited_to_crypto_orders(monkeypatch, tmp_path: Path):
    _database(monkeypatch, tmp_path)
    stock = simulate_open_position(**{
        "session_id": SESSION_ID, "symbol": "600600.SH", "direction": "long",
        "entry_price": 70.0, "stop_loss": 65.0, "position_state": "open", "exit_style": "trailing_stop",
    })
    assert stock["status"] == "invalid"
    assert "加密货币" in stock["message"]

    # 不指定退出方式时，非加密货币的订单默认使用固定止盈。
    stock = _open("600600.SH", "long", entry_price=70.0, stop_loss=65.0, exit_style=None, take_profit=90.0)
    assert stock["exit_style"] == "fixed_target"
    clear_asset_catalog_cache()


def test_tracker_processes_price_events_then_trails_stops_then_notifies(monkeypatch):
    import asyncio

    import pytest
    import tools.plan_tracking as tracking

    calls = []
    items = [{"order_id": "T00001", "status": "changed", "event_types": ["order_filled"]}]

    class Service:
        repository = object()

        def update_trailing_stops(self):
            calls.append("trail")

        def track_active_orders(self, *, all_sessions):
            calls.append(("track", all_sessions))
            return {"items": items}

        def close(self):
            calls.append("close")

    async def cycle(*, notifier, notice_sender):
        calls.append("plans")
        return {}

    async def deliver(*, repository, notice_sender):
        calls.append(("notices", notice_sender))
        return {}

    async def sleep(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(tracking, "run_plan_monitor_cycle", cycle)
    monkeypatch.setattr(tracking, "deliver_order_notices", deliver)
    monkeypatch.setattr("domain.trading.paper_trading_service.PaperTradingService", Service)
    monkeypatch.setattr(asyncio, "sleep", sleep)

    with pytest.raises(KeyboardInterrupt):
        asyncio.run(tracking.run_plan_tracker(notifier=None, notice_sender="sender"))
    assert calls == ["plans", ("track", True), "trail", ("notices", "sender"), "close"]
