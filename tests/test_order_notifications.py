from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.conversation_scope import ConversationScope
from domain.trading.paper_trading_service import PaperTradingService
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


class Trades:
    """按调用顺序给出成交记录；第一笔不晚于订单建立时间，用来建立跟踪起点。"""

    def __init__(self, baseline_time: datetime):
        self.baseline_time = baseline_time
        self.rows = [{"trade_id": "0", "time": baseline_time.isoformat(), "price": 110.0}]

    def add(self, price: float) -> None:
        self.rows.append({
            "trade_id": str(len(self.rows)),
            "time": (self.baseline_time + timedelta(seconds=len(self.rows))).isoformat(),
            "price": price,
        })

    def __call__(self, _symbol, last_id=None):
        return {"status": "success", "events": [
            row for row in self.rows if last_id is None or int(row["trade_id"]) > int(last_id)
        ]}


def _plan(order_id: str) -> dict:
    repo = PaperTradingRepository()
    try:
        return repo_module.plan_of(repo.get_order_bundle(order_id=order_id).idea)
    finally:
        repo.close()


def _monitor_status(session_factory, plan_id: str) -> str:
    session = session_factory()
    try:
        idea = session.query(JournalIdea).filter_by(idea_id=plan_id).one()
        return idea.meta_json["plan_monitor"]["status"]
    finally:
        session.close()


def test_fill_and_close_notices_from_the_session_path_are_sent_as_fixed_text(database):
    order_id = _open(position_state="pending")
    assert _plan(order_id)["destination"] == DESTINATION  # 记录下单时所在的会话，不记录计划编号
    repo = PaperTradingRepository()
    service = PaperTradingService(repository=repo)
    trades = Trades(repo.get_order_bundle(order_id=order_id).order.created_at)
    sender = Sender(fail_first=1)
    try:
        # 用户发起行情分析时，会话内的同步先于后台轮询让订单成交；通知在状态流转时就已登记。
        trades.add(99.0)
        service.track_active_orders(session_id="feishu_notices", symbol="ETHUSDT", trade_fetcher=trades)
        assert _plan(order_id)["pending_notices"] == [{"event_type": "order_filled", "attempt": 1}]

        # 第一轮发送失败：通知保留，尝试序号加一。
        counts = asyncio.run(tracking.deliver_order_notices(repository=repo, notice_sender=sender))
        assert counts == {"sent": 0, "failed": 1}
        assert _plan(order_id)["pending_notices"] == [{"event_type": "order_filled", "attempt": 2}]

        # 之后订单止损平仓：先补发上一轮失败的成交通知，再发平仓通知。
        trades.add(85.0)
        service.track_active_orders(session_id="feishu_notices", symbol="ETHUSDT", trade_fetcher=trades)
        counts = asyncio.run(tracking.deliver_order_notices(repository=repo, notice_sender=sender))
    finally:
        service.close()
    assert counts == {"sent": 2, "failed": 0}
    assert [(notice["message_id"], notice["destination"]) for notice in sender.sent] == [
        ("T00001_order_filled_2", DESTINATION),
        ("T00001_order_closed_sl_1", DESTINATION),
    ]
    assert sender.calls[0]["message_id"] == "T00001_order_filled_1"
    assert "T00001：ETH_USDT 做多 已成交，成交价 100。当前止损价 90；止盈价 130。" in sender.sent[0]["text"]
    assert "T00001：ETH_USDT 做多 已平仓，平仓价 90，盈亏 -10.00%。" in sender.sent[1]["text"]
    assert _plan(order_id)["pending_notices"] == []


def test_orders_without_a_destination_register_no_notice(database):
    legacy = _open(scope=None, position_state="pending")
    notified = _open(take_profit=None, exit_style="trailing_stop", position_state="pending")
    repo = PaperTradingRepository()
    service = PaperTradingService(repository=repo)
    trades = Trades(repo.get_order_bundle(order_id=legacy).order.created_at)
    trades.add(99.0)
    sender = Sender()
    try:
        service.track_active_orders(session_id="feishu_notices", symbol="ETHUSDT", trade_fetcher=trades)
        counts = asyncio.run(tracking.deliver_order_notices(repository=repo, notice_sender=sender))
    finally:
        service.close()
    # 上线前建立的订单没有会话信息：不登记也不发送通知，不影响其他订单。
    assert counts == {"sent": 1, "failed": 0}
    assert not _plan(legacy).get("pending_notices")
    assert _plan(notified)["pending_notices"] == []
    assert "退出方式为跟踪止损" in sender.sent[0]["text"]


def test_plan_expiry_notifies_before_marking_the_plan_expired(monkeypatch, database):
    scope = ConversationScope(
        transport="feishu", tenant_id="tenant_1", visibility_scope="group",
        visibility_scope_id="oc_team", actor_id="ou_alice",
    )
    tracking.start_plan_monitor(
        session_id="feishu_expiry", request_id="req_expiry_1", scope=scope, symbol="ETH_USDT", direction="short",
        entry_zone_low=2274.0, entry_zone_high=2283.0, valid_hours=1,
        market_fetcher=lambda **_: {"status": "error"},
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


class RejectingSender:
    """飞书拒绝了请求（例如接收方无效），重试也不会成功。"""

    def __init__(self):
        self.calls = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return {"code": -1, "msg": "400 Bad Request", "retryable": False}


def test_notice_rejected_by_feishu_is_not_retried(monkeypatch, database):
    order_id = _open(position_state="pending")
    repo = PaperTradingRepository()
    service = PaperTradingService(repository=repo)
    trades = Trades(repo.get_order_bundle(order_id=order_id).order.created_at)
    trades.add(99.0)
    try:
        service.track_active_orders(session_id="feishu_notices", symbol="ETHUSDT", trade_fetcher=trades)
        asyncio.run(tracking.deliver_order_notices(repository=repo, notice_sender=RejectingSender()))
        # 订单通知被放弃，不会每一轮都重试。
        assert _plan(order_id)["pending_notices"] == []
    finally:
        service.close()

    tracking.start_plan_monitor(
        session_id="feishu_expiry", request_id="req_expiry_rejected", scope=SCOPE, symbol="ETH_USDT", direction="short",
        entry_zone_low=2274.0, entry_zone_high=2283.0, valid_hours=1,
        market_fetcher=lambda **_: {"status": "error"},
    )
    after_expiry = datetime.now(timezone.utc) + timedelta(hours=2)
    sender = RejectingSender()
    counts = asyncio.run(tracking.run_plan_monitor_cycle(
        now=after_expiry, market_fetcher=lambda **_: {"status": "success", "data": []}, notice_sender=sender,
    ))
    # 到期通知发不出去时，计划照样过期，而不是永远停在有效状态。
    assert (counts["expired"], counts["failed"]) == (1, 0)
    assert _monitor_status(database, "P00002") == "expired"
    assert len(sender.calls) == 1


def test_notification_failure_reports_whether_a_retry_can_succeed(monkeypatch):
    import httpx

    request = httpx.Request("post", "https://open.feishu.cn/open-apis/im/v1/messages")

    async def send_text(self, text, receive_id, receive_id_type):
        if text == "rejected":
            raise httpx.HTTPStatusError("Bad Request", request=request, response=httpx.Response(400, request=request))
        if text == "server error":
            raise httpx.HTTPStatusError("Server Error", request=request, response=httpx.Response(503, request=request))
        raise TimeoutError("timed out")

    monkeypatch.setattr(FeishuAdapter, "_send_text_message", send_text)
    adapter = FeishuAdapter.__new__(FeishuAdapter)
    results = [
        asyncio.run(adapter.send_notification(text=text, receive_id="ou_alice", receive_id_type="open_id"))
        for text in ("rejected", "server error", "timed out")
    ]
    assert [result["retryable"] for result in results] == [False, True, True]
