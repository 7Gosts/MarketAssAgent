from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.conversation_scope import ConversationScope
from domain.trading.types import OrderTransition
import infrastructure.persistence.paper_trading_repository as repo_module
from infrastructure.adapters.feishu_adapter import FeishuAdapter
from infrastructure.persistence.models import Base, JournalIdea
from infrastructure.persistence.paper_trading_repository import PaperTradingRepository
import tools.plan_tracking as tracking
from tools.sim_account import simulate_open_position

SCOPE = ConversationScope(
    transport="feishu", tenant_id="tenant_1", visibility_scope="private",
    visibility_scope_id="ou_alice", actor_id="ou_alice",
)
DESTINATION = {"receive_id": "ou_alice", "receive_id_type": "open_id"}


class Sender:
    """记录发送请求的通知发送器；fail_first 次请求返回失败。"""

    def __init__(self, *, fail_first: int = 0, fail_always: bool = False):
        self.sent: list[dict] = []
        self.calls: list[dict] = []
        self.remaining_failures = fail_first
        self.fail_always = fail_always

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail_always or self.remaining_failures > 0:
            self.remaining_failures -= 1
            return {"code": -1, "msg": "timeout"}
        self.sent.append(kwargs)
        return {"code": 0}


@pytest.fixture
def database(monkeypatch, tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'order_notices.sqlite3'}")
    TestingSession = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(repo_module, "get_session", lambda: TestingSession())
    monkeypatch.setattr(tracking, "get_session", lambda: TestingSession())
    monkeypatch.setattr(tracking, "fetch_market_data", lambda **_: {"status": "error"})
    return TestingSession


def _open(order_id: str | None = None, *, scope: SCOPE | None = SCOPE, **extra):
    result = simulate_open_position(**{
        "session_id": "feishu_notices", "symbol": "ETH_USDT", "direction": "long",
        "entry_price": 100.0, "stop_loss": 90.0, "take_profit": 130.0, "position_state": "open",
        "scope": scope, **extra,
    })
    assert result["status"] == "success", result
    return result["order_id"]


def _changed(order_id: str, *event_types: str) -> dict:
    return {"order_id": order_id, "status": "changed", "event_types": list(event_types)}


def _plan(order_id: str) -> dict:
    repo = PaperTradingRepository()
    try:
        return repo_module.plan_of(repo.get_order_bundle(order_id=order_id).idea)
    finally:
        repo.close()


def _close(order_id: str) -> None:
    repo = PaperTradingRepository()
    try:
        bundle = repo.get_order_bundle(order_id=order_id)
        now = datetime.now(timezone.utc)
        repo.apply_transition(OrderTransition(
            idea_id=bundle.idea.idea_id, order_id=order_id, event_type="order_closed_sl",
            old_idea_state="open", new_idea_state="closed",
            old_order_status="filled", new_order_status="closed",
            event_time=now, event_price=90.0, closed_at=now, closed_price=90.0,
            close_reason="sl", realized_pnl_pct=-10.0,
        ))
    finally:
        repo.close()


def _monitor_status(session_factory, plan_id: str) -> str:
    session = session_factory()
    try:
        idea = session.query(JournalIdea).filter_by(idea_id=plan_id).one()
        return idea.meta_json["plan_monitor"]["status"]
    finally:
        session.close()


def test_order_fill_and_close_notices_are_sent_as_fixed_text(monkeypatch, database):
    order_id = _open()
    assert _plan(order_id)["destination"] == DESTINATION  # 记录下单时所在的会话，不记录计划编号
    sender = Sender(fail_first=1)
    repo = PaperTradingRepository()
    try:
        # 第一轮发送失败：通知保留，尝试序号加一。
        counts = asyncio.run(tracking.deliver_order_notices(
            changed_items=[_changed(order_id, "order_filled")], repository=repo, notice_sender=sender,
        ))
        assert counts == {"sent": 0, "failed": 1}
        assert _plan(order_id)["pending_notices"] == [{"event_type": "order_filled", "attempt": 2}]
    finally:
        repo.close()
    _close(order_id)

    # 下一轮这笔订单止损平仓：先补发上一轮失败的成交通知，再发平仓通知。
    repo = PaperTradingRepository()
    try:
        counts = asyncio.run(tracking.deliver_order_notices(
            changed_items=[_changed(order_id, "order_closed_sl")], repository=repo, notice_sender=sender,
        ))
    finally:
        repo.close()
    assert counts == {"sent": 2, "failed": 0}
    assert [(notice["message_id"], notice["destination"]) for notice in sender.sent] == [
        ("T00001_order_filled_2", DESTINATION),
        ("T00001_order_closed_sl_1", DESTINATION),
    ]
    assert "T00001：ETH_USDT 做多 已成交，成交价 100。当前止损价 90；止盈价 130。" in sender.sent[0]["text"]
    assert "T00001：ETH_USDT 做多 已平仓，平仓价 90，盈亏 -10.00%。" in sender.sent[1]["text"]
    assert _plan(order_id)["pending_notices"] == []
    assert sender.calls[0]["message_id"] == "T00001_order_filled_1"


def test_orders_without_a_destination_or_sender_do_not_block_other_notices(database):
    legacy = _open(scope=None)
    notified = _open(take_profit=None, exit_style="trailing_stop")
    sender = Sender()
    repo = PaperTradingRepository()
    try:
        # 上线前建立的订单没有会话信息：不发送，直接清除待发送通知。
        counts = asyncio.run(tracking.deliver_order_notices(
            changed_items=[_changed(legacy, "order_closed_tp"), _changed(notified, "order_filled")],
            repository=repo, notice_sender=sender,
        ))
    finally:
        repo.close()
    assert counts == {"sent": 1, "failed": 0}
    assert _plan(legacy)["pending_notices"] == []
    assert "退出方式为跟踪止损" in sender.sent[0]["text"]


def test_plan_expiry_notifies_before_marking_the_plan_expired(monkeypatch, database):
    scope = ConversationScope(
        transport="feishu", tenant_id="tenant_1", visibility_scope="group",
        visibility_scope_id="oc_team", actor_id="ou_alice",
    )
    tracking.start_plan_monitor(
        session_id="feishu_expiry", request_id="req_expiry_1", scope=scope, symbol="ETH_USDT", direction="short",
        entry_zone_low=2274.0, entry_zone_high=2283.0, valid_hours=1,
        daily_fetcher=lambda **_: {"status": "error"},
    )
    after_expiry = datetime.now(timezone.utc) + timedelta(hours=2)
    sender = Sender(fail_first=1)
    market_fetcher = lambda **_: {"status": "success", "data": []}  # noqa: E731

    counts = asyncio.run(tracking.run_plan_monitor_cycle(
        now=after_expiry, market_fetcher=market_fetcher, notice_sender=sender,
    ))
    assert (counts["expired"], counts["failed"]) == (0, 1)
    assert _monitor_status(database, "P00001") == "active"

    counts = asyncio.run(tracking.run_plan_monitor_cycle(
        now=after_expiry, market_fetcher=market_fetcher, notice_sender=sender,
    ))
    assert (counts["expired"], counts["failed"]) == (1, 0)
    assert _monitor_status(database, "P00001") == "expired"
    assert len(sender.sent) == 1
    assert sender.sent[0]["message_id"] == "P00001_expired_2"
    assert "P00001：ETH_USDT 做空" in sender.sent[0]["text"]
    assert sender.sent[0]["destination"] == {"receive_id": "oc_team", "receive_id_type": "chat_id"}


def test_feishu_adapter_sends_notification_without_the_model(monkeypatch):
    sent = []

    async def send_text(self, text, receive_id, receive_id_type):
        if text == "failing":
            raise TimeoutError("timed out")
        sent.append((text, receive_id, receive_id_type))

    monkeypatch.setattr(FeishuAdapter, "_send_text_message", send_text)
    adapter = FeishuAdapter.__new__(FeishuAdapter)
    assert asyncio.run(adapter.send_notification(text="hello", receive_id="ou_alice", receive_id_type="open_id"))["code"] == 0
    failed = asyncio.run(adapter.send_notification(text="failing", receive_id="ou_alice", receive_id_type="open_id"))
    assert failed["code"] != 0
    assert sent == [("hello", "ou_alice", "open_id")]
