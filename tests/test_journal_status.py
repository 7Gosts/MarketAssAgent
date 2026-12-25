from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import infrastructure.persistence.paper_trading_repository as repo_module
import tools.plan_tracking as plan_tracking
from domain.trading.paper_trading_service import PaperTradingService
from domain.trading.types import OrderTransition
from infrastructure.persistence.paper_trading_repository import (
    CreateTrackedOrderCommand,
    PaperTradingRepository,
)
from infrastructure.persistence.models import Base
from tools.sim_account import get_journal_status, simulate_open_position
from tests.test_plan_tracking import _channel_payload


def test_journal_status_can_filter_symbol_and_interval(monkeypatch, tmp_path: Path):
    db_path = tmp_path / "journal_status.sqlite3"
    engine = create_engine(f"sqlite:///{db_path}")
    TestingSession = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)

    monkeypatch.setattr(repo_module, "get_session", lambda: TestingSession())

    simulate_open_position(**
        {
            "session_id": "feishu_status",
            "symbol": "BTC_USDT",
            "direction": "long",
            "entry_price": 62000.0,
            "stop_loss": 60500.0,
            "take_profit": 65000.0,
            "interval": "1h",
            "request_id": "req_status_001",
        }
    )
    simulate_open_position(**
        {
            "session_id": "feishu_status",
            "symbol": "ETH_USDT",
            "direction": "short",
            "entry_price": 3500.0,
            "stop_loss": 3600.0,
            "take_profit": 3300.0,
            "interval": "4h",
            "request_id": "req_status_002",
        }
    )

    repo = PaperTradingRepository()
    btc_order = repo.list_active_orders(session_id="feishu_status", symbol="BTCUSDT", interval="1h")[0].order
    baseline_time = btc_order.created_at
    repo.close()

    service = PaperTradingService()
    service.track_active_orders(
        session_id="feishu_status",
        symbol="BTCUSDT",
        interval="1h",
        trade_fetcher=lambda _symbol, last_id=None: {
            "status": "success",
            "events": (
                [
                    {"trade_id": "101", "time": baseline_time.isoformat(), "price": 61900.0},
                    {"trade_id": "103", "time": (baseline_time + timedelta(seconds=1)).isoformat(), "price": 62000.0},
                ] if last_id is None else
                [{"trade_id": "103", "time": (baseline_time + timedelta(seconds=1)).isoformat(), "price": 62000.0}]
                if last_id == "101" else []
            ),
        },
    )
    service.close()

    btc = get_journal_status(**{"session_id": "feishu_status", "symbol": "BTC_USDT", "interval": "1h"})
    eth = get_journal_status(**{"session_id": "feishu_status", "symbol": "ETH_USDT", "interval": "4h"})

    assert btc["status"] == "success"
    assert "session_id" not in btc
    assert btc["total_open"] == 1
    assert btc["total_pending"] == 0
    assert btc["open_positions"][0]["symbol"] == "BTC_USDT"
    assert btc["open_positions"][0]["filled_at"]
    assert btc["open_positions"][0]["filled_price"] == 62000.0
    assert {event["symbol"] for event in btc["recent_events"]} == {"BTC_USDT"}
    assert all("event_id" not in event and "idea_id" not in event for event in btc["recent_events"])

    assert eth["status"] == "success"
    assert "session_id" not in eth
    assert eth["total_open"] == 0
    assert eth["total_pending"] == 1
    assert eth["pending_orders"][0]["symbol"] == "ETH_USDT"
    assert {event["symbol"] for event in eth["recent_events"]} == {"ETH_USDT"}
    assert all("event_id" not in event and "idea_id" not in event for event in eth["recent_events"])


@pytest.fixture(autouse=True)
def _no_market_fetch(monkeypatch):
    """开模拟单时会请求该周期的 K 线以标注类型；测试不访问网络。"""
    monkeypatch.setattr(plan_tracking, "fetch_market_data", lambda **_: {"status": "error"})


def _market_fetcher(direction: str):
    return lambda **_: _channel_payload(direction)


def _close(order_id: str, *, pnl_pct: float) -> None:
    repo = PaperTradingRepository()
    try:
        bundle = repo.get_order_bundle(order_id=order_id)
        now = datetime.now(timezone.utc)
        repo.apply_transition(OrderTransition(
            idea_id=bundle.idea.idea_id,
            order_id=order_id,
            event_type="order_closed_tp" if pnl_pct > 0 else "order_closed_sl",
            old_idea_state=bundle.idea.state,
            new_idea_state="closed",
            old_order_status=bundle.order.status,
            new_order_status="closed",
            event_time=now,
            closed_at=now,
            close_reason="tp" if pnl_pct > 0 else "sl",
            realized_pnl_pct=pnl_pct,
        ))
    finally:
        repo.close()


def test_orders_are_labelled_by_their_interval_channel_and_scored_by_type(monkeypatch, tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'order_types.sqlite3'}")
    TestingSession = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(repo_module, "get_session", lambda: TestingSession())
    session_id = "feishu_order_types"

    def failing_fetcher(**_):
        raise TimeoutError("klines unavailable")

    opened = [
        simulate_open_position(**{
            "session_id": session_id, "symbol": "BTC_USDT", "direction": "long",
            "entry_price": 100.0, "stop_loss": 90.0, "position_state": "open",
            "market_fetcher": _market_fetcher("long"),
        }),
        simulate_open_position(**{
            "session_id": session_id, "symbol": "ETH_USDT", "direction": "short",
            "entry_price": 100.0, "stop_loss": 110.0, "take_profit": 70.0, "position_state": "open",
            "market_fetcher": _market_fetcher("long"),
        }),
        simulate_open_position(**{
            "session_id": session_id, "symbol": "SOL_USDT", "direction": "long",
            "entry_price": 100.0, "stop_loss": 95.0, "take_profit": 120.0, "position_state": "open",
            "market_fetcher": failing_fetcher,
        }),
    ]
    assert [order["plan_type"] for order in opened] == ["trend", "counter", "unlabeled"]
    assert opened[0]["plan_type_label"] == "顺势计划"
    assert "顺势计划" in opened[0]["message"]

    # 上线前建立的历史订单没有类型记录。
    repo = PaperTradingRepository()
    legacy = repo.create_tracked_order(CreateTrackedOrderCommand(
        session_id=session_id, symbol="XRP_USDT", direction="long",
        entry_price=100.0, stop_loss=90.0, take_profit=150.0, position_state="open",
    ))
    bundle = repo.get_order_bundle(order_id=opened[0]["order_id"])
    assert opened[0]["exit_style"] == "trailing_stop"
    assert opened[1]["exit_style"] == "fixed_target"
    assert bundle.idea.meta_json["plan"] == {
        "plan_type": "trend", "trend_direction": "long", "initial_stop": 90.0, "exit_style": "trailing_stop",
        "destination": None,
    }
    repo.close()

    assert get_journal_status(**{"session_id": session_id})["stats_by_plan_type"] == {
        "trend": {"label": "顺势计划", "count": 0, "win_rate_pct": None, "avg_pnl_pct": None, "avg_r": None, "median_r": None},
        "counter": {"label": "逆势计划", "count": 0, "win_rate_pct": None, "avg_pnl_pct": None, "avg_r": None, "median_r": None},
        "unlabeled": {"label": "未标注计划", "count": 0, "win_rate_pct": None, "avg_pnl_pct": None, "avg_r": None, "median_r": None},
    }

    _close(opened[0]["order_id"], pnl_pct=20.0)   # 止损距离 10%，+2R
    _close(opened[1]["order_id"], pnl_pct=-10.0)  # 止损距离 10%，-1R
    _close(opened[2]["order_id"], pnl_pct=5.0)    # 止损距离 5%，+1R
    _close(legacy.order.order_id, pnl_pct=-5.0)   # 没有初始止损记录，不计算 R

    stats = get_journal_status(**{"session_id": session_id})["stats_by_plan_type"]
    assert stats["trend"] == {"label": "顺势计划", "count": 1, "win_rate_pct": 100.0, "avg_pnl_pct": 20.0, "avg_r": 2.0, "median_r": 2.0}
    assert stats["counter"] == {"label": "逆势计划", "count": 1, "win_rate_pct": 0.0, "avg_pnl_pct": -10.0, "avg_r": -1.0, "median_r": -1.0}
    assert stats["unlabeled"] == {"label": "未标注计划", "count": 2, "win_rate_pct": 50.0, "avg_pnl_pct": 0.0, "avg_r": 1.0, "median_r": 1.0}
    assert get_journal_status(**{"session_id": "another_session"})["stats_by_plan_type"]["trend"]["count"] == 0
    # 分类型成绩与订单列表使用相同的筛选范围。
    btc = get_journal_status(**{"session_id": session_id, "symbol": "BTC_USDT"})["stats_by_plan_type"]
    assert [btc[plan_type]["count"] for plan_type in ("trend", "counter", "unlabeled")] == [1, 0, 0]


def test_order_type_and_interval_follow_the_orders_own_interval(monkeypatch, tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'order_interval.sqlite3'}")
    TestingSession = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(repo_module, "get_session", lambda: TestingSession())

    def by_interval(direction_by_interval: dict[str, str]):
        return lambda *, symbol, interval: _channel_payload(direction_by_interval.get(interval, "none"))

    # 4h 通道向上，1d 通道向下：订单的类型只按它自己的分析周期判断，不换周期。
    fetch = by_interval({"4h": "long", "1d": "short"})
    base = {"session_id": "feishu_interval_types", "symbol": "ETH_USDT", "direction": "long",
            "entry_price": 100.0, "stop_loss": 90.0, "position_state": "open", "market_fetcher": fetch}
    four_hour = simulate_open_position(**{**base, "interval": "4h", "request_id": "r1"})
    daily = simulate_open_position(**{**base, "interval": "1d", "take_profit": 130.0, "request_id": "r2"})
    # 没有指定分析周期：加密货币默认 4h，订单的分析周期也记录为 4h。
    defaulted = simulate_open_position(**{**base, "request_id": "r3"})

    assert (four_hour["plan_type"], daily["plan_type"], defaulted["plan_type"]) == ("trend", "counter", "trend")
    repo = PaperTradingRepository()
    try:
        assert repo.get_order_bundle(order_id=four_hour["order_id"]).order.interval == "4h"
        assert repo.get_order_bundle(order_id=daily["order_id"]).order.interval == "1d"
        assert repo.get_order_bundle(order_id=defaulted["order_id"]).order.interval == "4h"
    finally:
        repo.close()
