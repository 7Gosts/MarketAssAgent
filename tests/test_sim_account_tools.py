from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.asset_catalog import clear_asset_catalog_cache
import tools.plan_tracking as plan_tracking
import infrastructure.persistence.paper_trading_repository as repo_module
from infrastructure.persistence.models import Base
from tools.sim_account import (
    cancel_paper_order,
    get_journal_status,
    prepare_simulated_order,
    simulate_open_position,
)


@pytest.fixture(autouse=True)
def _no_market_fetch(monkeypatch):
    """开模拟单时会请求该周期的 K 线以标注类型；测试不访问网络。"""
    monkeypatch.setattr(plan_tracking, "fetch_market_data", lambda **_: {"status": "error"})


def _write_crypto_market_config(path: Path) -> None:
    path.write_text(
        """
{
  "default_symbols": [],
  "assets": [
    {
      "symbol": "ETH_USDT",
      "name": "Ethereum",
      "market": "CRYPTO",
      "data_symbol": "ETH_USDT",
      "research_keyword": "以太坊",
      "tags": ["加密货币", "ETH"]
    }
  ]
}
""".strip()
        + "\n",
        encoding="utf-8",
    )


def test_sim_account_tools_write_and_read_formal_tables(monkeypatch, tmp_path: Path):
    db_path = tmp_path / "sim_account_tools.sqlite3"
    engine = create_engine(f"sqlite:///{db_path}")
    TestingSession = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)

    monkeypatch.setattr(repo_module, "get_session", lambda: TestingSession())

    created = simulate_open_position(**
        {
            "session_id": "feishu_sim_tool",
            "symbol": "BTC_USDT",
            "direction": "long",
            "entry_price": 62000.0,
            "stop_loss": 60500.0,
            "take_profit": 65000.0,
            "interval": "1h",
            "request_id": "req_tool_001",
            "source_snapshot_id": "snap_tool_001",
        }
    )
    status = get_journal_status(**{"session_id": "feishu_sim_tool"})

    assert created["status"] == "success"
    assert created["created"] is True
    assert created["order_status"] == "pending_trigger"
    assert created["idea_id"] == "P00001"
    assert created["order_id"] == "T00001"
    assert created["position_state"] == "pending"

    assert status["status"] == "success"
    assert status["total_pending"] == 1
    assert status["total_open"] == 0
    assert status["total_records"] == 1
    assert len(status["pending_orders"]) == 1
    assert status["pending_orders"][0]["symbol"] == "BTC_USDT"
    assert status["pending_orders"][0]["order_status"] == "pending_trigger"
    assert len(status["recent_events"]) == 1
    assert status["recent_events"][0]["event_type"] == "order_created"


def test_sim_account_tools_can_create_already_open_position(monkeypatch, tmp_path: Path):
    db_path = tmp_path / "sim_account_open_position.sqlite3"
    engine = create_engine(f"sqlite:///{db_path}")
    TestingSession = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)

    monkeypatch.setattr(repo_module, "get_session", lambda: TestingSession())

    created = simulate_open_position(**
        {
            "session_id": "feishu_open_tool",
            "symbol": "ETH_USDT",
            "direction": "short",
            "entry_price": 1916.0,
            "stop_loss": 1989.0,
            "take_profit": 1845.0,
            "position_size": 0.2,
            "interval": "4h",
            "request_id": "req_tool_open_001",
            "position_state": "open",
        }
    )
    status = get_journal_status(**{"session_id": "feishu_open_tool", "symbol": "ETHUSDT"})

    assert created["status"] == "success"
    assert created["created"] is True
    assert created["position_state"] == "open"
    assert created["order_status"] == "filled"
    assert created["idea_state"] == "open"
    assert created["position_size"] == 0.2

    assert status["status"] == "success"
    assert status["total_pending"] == 0
    assert status["total_open"] == 1
    assert status["open_positions"][0]["symbol"] == "ETH_USDT"
    assert status["open_positions"][0]["order_status"] == "filled"
    assert status["open_positions"][0]["position_size"] == 0.2
    assert status["recent_events"][0]["event_type"] == "position_opened"


def test_cancel_paper_order_marks_pending_order_cancelled_and_is_idempotent(monkeypatch, tmp_path: Path):
    db_path = tmp_path / "sim_account_cancel_order.sqlite3"
    engine = create_engine(f"sqlite:///{db_path}")
    TestingSession = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)

    monkeypatch.setattr(repo_module, "get_session", lambda: TestingSession())

    created = simulate_open_position(**
        {
            "session_id": "feishu_cancel_tool",
            "symbol": "ETH_USDT",
            "direction": "long",
            "entry_price": 2438.0,
            "stop_loss": 2426.5,
            "take_profit": 2454.0,
            "position_size": 0.5,
            "interval": "4h",
            "request_id": "req_cancel_001",
        }
    )

    wrong_session = cancel_paper_order(**
        {
            "session_id": "another_session",
            "order_id": created["order_id"],
        }
    )
    cancelled = cancel_paper_order(**
        {
            "session_id": "feishu_cancel_tool",
            "order_id": created["order_id"],
            "reason": "用户确认误建参考单",
            "request_id": "req_cancel_002",
        }
    )
    repeated = cancel_paper_order(**
        {
            "session_id": "feishu_cancel_tool",
            "order_id": created["order_id"],
            "reason": "重复取消",
            "request_id": "req_cancel_003",
        }
    )
    status = get_journal_status(**{"session_id": "feishu_cancel_tool"})

    assert wrong_session["status"] == "error"
    assert "不属于当前会话" in wrong_session["message"]
    assert cancelled["status"] == "success"
    assert cancelled["order_status"] == "cancelled"
    assert cancelled["idea_state"] == "cancelled"
    assert cancelled["idempotent"] is False
    assert repeated["status"] == "success"
    assert repeated["order_status"] == "cancelled"
    assert repeated["idempotent"] is True
    assert status["total_pending"] == 0
    assert status["total_open"] == 0
    assert status["total_closed"] == 1
    assert status["recent_closed"][0]["close_reason"] == "cancelled"
    assert [event["event_type"] for event in status["recent_events"]] == [
        "order_created",
        "order_cancelled",
    ]


def test_cancel_paper_order_rejects_filled_position(monkeypatch, tmp_path: Path):
    db_path = tmp_path / "sim_account_cancel_filled.sqlite3"
    engine = create_engine(f"sqlite:///{db_path}")
    TestingSession = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)

    monkeypatch.setattr(repo_module, "get_session", lambda: TestingSession())

    created = simulate_open_position(**
        {
            "session_id": "feishu_cancel_filled",
            "symbol": "ETH_USDT",
            "direction": "short",
            "entry_price": 2412.0,
            "stop_loss": 2433.0,
            "take_profit": 2394.49,
            "position_size": 1.0,
            "position_state": "open",
            "request_id": "req_cancel_filled_001",
        }
    )

    result = cancel_paper_order(**
        {
            "session_id": "feishu_cancel_filled",
            "order_id": created["order_id"],
        }
    )

    assert result["status"] == "error"
    assert "pending_trigger" in result["message"]


def test_prepare_simulated_order_returns_confirm_required_for_natural_language_asset(monkeypatch, tmp_path: Path):
    config_path = tmp_path / "market_config.json"
    _write_crypto_market_config(config_path)
    monkeypatch.setenv("MARKETASSAGENT_MARKET_CONFIG", str(config_path))
    clear_asset_catalog_cache()

    prepared = prepare_simulated_order(**
        {
            "asset_text": "以太坊",
            "direction": "开多",
            "entry_price": 1786.0,
            "stop_loss": 1754.0,
            "take_profit": 1854.0,
            "interval": "1h",
        }
    )

    assert prepared["status"] == "confirm_required"
    assert prepared["symbol"] == "ETH_USDT"
    assert prepared["asset_text"] == "以太坊"
    assert prepared["candidates"][0]["symbol"] == "ETH_USDT"

    clear_asset_catalog_cache()


def test_prepare_simulated_order_accepts_formal_symbol_without_separator(monkeypatch, tmp_path: Path):
    config_path = tmp_path / "market_config.json"
    _write_crypto_market_config(config_path)
    monkeypatch.setenv("MARKETASSAGENT_MARKET_CONFIG", str(config_path))
    clear_asset_catalog_cache()

    prepared = prepare_simulated_order(**
        {
            "asset_text": "ETHUSDT",
            "direction": "做空",
            "entry_price": 1916.0,
            "stop_loss": 1989.0,
            "take_profit": 1845.0,
            "interval": "4h",
        }
    )

    assert prepared["status"] == "ready"
    assert prepared["symbol"] == "ETH_USDT"
    assert prepared["direction"] == "short"
    assert prepared["simulate_args"]["interval"] == "4h"

    clear_asset_catalog_cache()


def test_simulate_open_position_blocks_natural_language_asset_before_write(monkeypatch, tmp_path: Path):
    config_path = tmp_path / "market_config.json"
    _write_crypto_market_config(config_path)
    monkeypatch.setenv("MARKETASSAGENT_MARKET_CONFIG", str(config_path))
    clear_asset_catalog_cache()

    db_path = tmp_path / "sim_account_resolve_before_write.sqlite3"
    engine = create_engine(f"sqlite:///{db_path}")
    TestingSession = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(repo_module, "get_session", lambda: TestingSession())

    created = simulate_open_position(**
        {
            "session_id": "feishu_direct_order",
            "symbol": "以太坊",
            "direction": "开多",
            "entry_price": 1786.0,
            "stop_loss": 1754.0,
            "take_profit": 1854.0,
            "interval": "1h",
            "request_id": "req_direct_eth",
        }
    )
    status = get_journal_status(**{"session_id": "feishu_direct_order", "symbol": "ETH_USDT"})

    assert created["status"] == "confirm_required"
    assert created["created"] is False
    assert created["symbol"] == "ETH_USDT"
    assert status["total_pending"] == 0

    clear_asset_catalog_cache()


def test_take_profit_is_required_only_for_fixed_target_orders(monkeypatch, tmp_path: Path):
    db_path = tmp_path / "sim_exit_style.sqlite3"
    engine = create_engine(f"sqlite:///{db_path}")
    TestingSession = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(repo_module, "get_session", lambda: TestingSession())
    from tests.test_plan_tracking import _channel_payload

    order = {"session_id": "feishu_exit_style", "symbol": "ETH_USDT", "direction": "long", "entry_price": 100.0, "stop_loss": 90.0}

    # 逆势订单默认用固定止盈，不填止盈时要求补充。
    counter = simulate_open_position(**{**order, "market_fetcher": lambda **_: _channel_payload("short"), "take_profit": None})
    assert counter["status"] == "clarify"
    assert counter["missing_fields"] == ["take_profit"]

    trailing = simulate_open_position(**{
        **order, "market_fetcher": lambda **_: _channel_payload("short"), "exit_style": "trailing_stop",
    })
    assert trailing["status"] == "success"
    assert trailing["exit_style"] == "trailing_stop"
    assert trailing["take_profit"] is None

    # 未指定退出方式但填写了止盈时，按用户给的目标价固定止盈。
    with_target = simulate_open_position(**{
        **order, "market_fetcher": lambda **_: _channel_payload("long"), "take_profit": 130.0,
        "request_id": "req_exit_style",
    })
    assert with_target["exit_style"] == "fixed_target"

    # 重复请求返回已建立的订单，退出方式以订单记录为准。
    retry = simulate_open_position(**{
        **order, "market_fetcher": lambda **_: _channel_payload("long"), "take_profit": 130.0,
        "request_id": "req_exit_style", "exit_style": "trailing_stop",
    })
    assert (retry["created"], retry["order_id"], retry["exit_style"]) == (False, with_target["order_id"], "fixed_target")

    # 使用跟踪止损但填写了止盈时，价格关系仍然要校验。
    wrong_target = prepare_simulated_order(**{
        **{key: value for key, value in order.items() if key != "symbol"}, "asset_text": "ETH_USDT",
        "exit_style": "trailing_stop", "take_profit": 95.0,
    })
    assert wrong_target["status"] == "invalid"
