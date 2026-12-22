from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import tools.plan_tracking as tracking
from core.conversation_scope import ConversationScope
from infrastructure.persistence.models import Base, JournalEvent, JournalIdea, PaperOrder


def _database(monkeypatch, tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'plan_tracking.sqlite3'}")
    TestingSession = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(tracking, "get_session", lambda: TestingSession())
    return TestingSession


def _daily_payload(direction: str = "long", bars: int = 70) -> dict:
    """构造一段已收盘日线：long 逐根上涨并不断突破前 55 根高点，short 逐根下跌，none 横盘且从未突破。"""
    step = {"long": 2.0, "short": -2.0}.get(direction, 0.0)
    first = datetime(2026, 10, 1, tzinfo=timezone.utc) - timedelta(days=bars)
    return {"status": "success", "market": "crypto", "data": [
        {
            "time": (first + timedelta(days=index)).isoformat(),
            "open": 300 + step * index, "high": 301 + step * index,
            "low": 299 + step * index, "close": 300 + step * index,
        }
        for index in range(bars)
    ]}


def _daily_fetcher(direction: str = "long"):
    return lambda *, symbol, interval: _daily_payload(direction) if interval == "1d" else {"status": "error"}


def test_start_plan_monitor_is_idempotent_and_does_not_create_an_order(monkeypatch, tmp_path: Path):
    TestingSession = _database(monkeypatch, tmp_path)
    scope = ConversationScope(
        transport="feishu",
        tenant_id="tenant_1",
        visibility_scope="private",
        visibility_scope_id="ou_user_1",
        actor_id="ou_user_1",
    )
    kwargs = {
        "session_id": "sess_1",
        "request_id": "req_1",
        "scope": scope,
        "symbol": "ETH_USDT",
        "direction": "short",
        "entry_zone_low": 2267,
        "entry_zone_high": 2282,
        "daily_fetcher": _daily_fetcher("long"),
    }

    first = tracking.start_plan_monitor(**kwargs)
    second = tracking.start_plan_monitor(**kwargs)
    session = TestingSession()
    try:
        assert first["plan_id"] == second["plan_id"]
        assert first["plan_id"] == "P00001"
        assert first["condition"] == "zone_reclaim"
        assert session.query(JournalIdea).count() == 1
        assert session.query(PaperOrder).count() == 0
        event = session.query(JournalEvent).filter_by(event_type="plan_monitor_created").one()
        assert event.idea_id == first["plan_id"]
        assert first["entry_zone"] == [2267, 2282]
        assert first["trigger_rule"] == (
            "做空反抽确认：①至少一根4h K线收盘价低于观察区下沿 2267；"
            "②之后一根K线的前收仍低于 2267，且最高价触及观察区 2267–2282；"
            "③该触区K线或之后的K线收盘价低于 2267 时触发。"
        )
        # 日线方向向上而计划做空：逆势计划，默认 4h、24 小时。
        assert first["interval"] == "4h"
        assert first["plan_type"] == "counter"
        assert first["risk_pct"] == 0.5
        idea = session.query(JournalIdea).one()
        assert idea.valid_until - idea.created_at == timedelta(hours=24)
    finally:
        session.close()


def test_new_plan_can_use_72_hours_and_4h_without_replacing_existing_plan(monkeypatch, tmp_path: Path):
    TestingSession = _database(monkeypatch, tmp_path)
    scope = ConversationScope(
        transport="feishu",
        tenant_id="tenant_1",
        visibility_scope="private",
        visibility_scope_id="ou_user_1",
        actor_id="ou_user_1",
    )
    first = tracking.start_plan_monitor(
        session_id="sess_1",
        request_id="req_1",
        scope=scope,
        symbol="ETH_USDT",
        direction="short",
        entry_zone_low=2267,
        entry_zone_high=2282,
        daily_fetcher=_daily_fetcher("long"),
    )
    second = tracking.start_plan_monitor(
        session_id="sess_1",
        request_id="req_2",
        scope=scope,
        symbol="ETH_USDT",
        direction="short",
        entry_zone_low=2274,
        entry_zone_high=2283,
        condition="zone_breakout",
        interval="4h",
        valid_hours=72,
        daily_fetcher=_daily_fetcher("long"),
    )

    assert first["status"] == "active"
    assert second["status"] == "active"
    assert first["plan_id"] == "P00001"
    assert second["plan_id"] == "P00002"
    assert second["interval"] == "4h"
    assert second["condition"] == "zone_breakout"
    assert "不等待之后的反抽" in second["trigger_rule"]
    session = TestingSession()
    try:
        ideas = session.query(JournalIdea).order_by(JournalIdea.created_at, JournalIdea.id).all()
        assert len(ideas) == 2
        assert [idea.interval for idea in ideas] == ["4h", "4h"]
        assert ideas[1].valid_until - ideas[1].created_at == timedelta(hours=72)
    finally:
        session.close()

    rejected = tracking.start_plan_monitor(
        session_id="sess_1",
        request_id="req_3",
        scope=scope,
        symbol="ETH_USDT",
        direction="short",
        entry_zone_low=2274,
        entry_zone_high=2283,
        interval="30m",
        valid_hours=73,
        daily_fetcher=_daily_fetcher("long"),
    )
    assert rejected["status"] == "error"


def test_plan_type_follows_daily_channel_direction(monkeypatch, tmp_path: Path):
    _database(monkeypatch, tmp_path)
    scope = ConversationScope(
        transport="feishu",
        tenant_id="tenant_1",
        visibility_scope="private",
        visibility_scope_id="ou_user_1",
        actor_id="ou_user_1",
    )

    def create(request_id, direction, daily_fetcher, **extra):
        return tracking.start_plan_monitor(
            session_id="sess_1", request_id=request_id, scope=scope, symbol="ETH_USDT",
            direction=direction, entry_zone_low=2267, entry_zone_high=2282,
            daily_fetcher=daily_fetcher, **extra,
        )

    trend = create("req_trend", "short", _daily_fetcher("short"))
    counter = create("req_counter", "long", _daily_fetcher("short"))
    unlabeled = create("req_none", "short", _daily_fetcher("none"))

    def failing_fetcher(*, symbol, interval):
        raise RuntimeError("daily data unavailable")

    failed = create("req_failed", "short", failing_fetcher)

    # 方向与日线通道方向一致为顺势：默认有效期 72 小时、单笔风险 1%。
    assert (trend["plan_type"], trend["plan_type_label"], trend["risk_pct"]) == ("trend", "顺势计划", 1.0)
    trend_until = datetime.fromisoformat(trend["valid_until"])
    counter_until = datetime.fromisoformat(counter["valid_until"])
    assert abs((trend_until - counter_until) - timedelta(hours=48)) < timedelta(minutes=5)
    # 方向相反为逆势；没有方向或取不到日线数据时为未标注，默认参数与逆势相同。
    assert counter["plan_type"] == "counter"
    assert (unlabeled["plan_type"], unlabeled["risk_pct"]) == ("unlabeled", 0.5)
    assert (failed["plan_type"], failed["status"]) == ("unlabeled", "active")


def test_daily_monitor_interval_is_limited_to_trend_plans(monkeypatch, tmp_path: Path):
    _database(monkeypatch, tmp_path)
    scope = ConversationScope(
        transport="feishu",
        tenant_id="tenant_1",
        visibility_scope="private",
        visibility_scope_id="ou_user_1",
        actor_id="ou_user_1",
    )

    def create(request_id, direction, daily_direction):
        return tracking.start_plan_monitor(
            session_id="sess_1", request_id=request_id, scope=scope, symbol="ETH_USDT",
            direction=direction, entry_zone_low=2267, entry_zone_high=2282,
            interval="1d", daily_fetcher=_daily_fetcher(daily_direction),
        )

    assert create("req_1", "short", "short")["interval"] == "1d"
    rejected = create("req_2", "short", "long")
    assert rejected["status"] == "error"
    assert "日线监控只用于顺势计划" in rejected["message"]


def test_4h_monitor_waits_for_closed_candle_and_fetches_selected_interval(monkeypatch, tmp_path: Path):
    TestingSession = _database(monkeypatch, tmp_path)
    created = datetime(2026, 11, 4, 0, 0, tzinfo=timezone.utc)
    session = TestingSession()
    session.add(JournalIdea(
        idea_id="P00001",
        session_id="sess_1",
        source_request_id="req_4h",
        symbol="ETH_USDT",
        symbol_key="ETH_USDT",
        interval="4h",
        side="short",
        setup_type="plan_monitor",
        state="watch",
        entry_zone_low=2274,
        entry_zone_high=2283,
        valid_until=created + timedelta(hours=72),
        created_at=created,
        updated_at=created,
        meta_json={"plan_monitor": {
            "status": "active",
            "zone_touched": False,
            "last_entry_bar": "",
            "destination": {"receive_id": "ou_user_1", "receive_id_type": "open_id"},
        }},
    ))
    session.add(JournalIdea(
        idea_id="P00002",
        session_id="sess_1",
        source_request_id="req_15m",
        symbol="ETH_USDT",
        symbol_key="ETH_USDT",
        interval="15m",
        side="short",
        setup_type="plan_monitor",
        state="watch",
        entry_zone_low=2274,
        entry_zone_high=2283,
        valid_until=created + timedelta(hours=8),
        created_at=created,
        updated_at=created,
        meta_json={"plan_monitor": {
            "status": "active",
            "zone_touched": False,
            "last_entry_bar": "",
            "destination": {"receive_id": "ou_user_1", "receive_id_type": "open_id"},
        }},
    ))
    session.commit()
    session.close()

    payload = {"status": "success", "market": "crypto", "data": [
        {"time": "2026-11-03T20:00:00+00:00", "high": 2265, "low": 2258, "close": 2260},
        {"time": "2026-11-04T00:00:00+00:00", "high": 2278, "low": 2260, "close": 2270},
    ]}
    fetched_intervals = []
    sent = []

    def fetcher(*, symbol, interval):
        fetched_intervals.append(interval)
        return payload if interval == "4h" else {"status": "error", "error": "unused 15m fixture"}

    async def notify(plan, candle):
        sent.append((plan["interval"], candle["close"]))

    before_close = asyncio.run(tracking.run_plan_monitor_cycle(
        now=datetime(2026, 11, 4, 3, 59, tzinfo=timezone.utc),
        market_fetcher=fetcher,
        notifier=notify,
    ))
    at_close = asyncio.run(tracking.run_plan_monitor_cycle(
        now=datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc),
        market_fetcher=fetcher,
        notifier=notify,
    ))

    assert before_close["triggered"] == 0
    assert before_close["failed"] == 1
    assert at_close["triggered"] == 1
    assert at_close["failed"] == 1
    assert fetched_intervals.count("4h") == 2
    assert fetched_intervals.count("15m") == 2
    assert sent == [("4h", 2270)]

    event = tracking.build_plan_monitor_event(
        {
            "plan_id": "P00001",
            "symbol": "ETH_USDT",
            "direction": "short",
            "zone_low": 2274,
            "zone_high": 2283,
            "interval": "4h",
        },
        {"time": "2026-11-04T00:00:00+00:00", "high": 2278, "low": 2260, "close": 2270},
    )
    assert "4h K线" in event
    assert "2026-11-04 12:00 CST" in event


def test_plan_monitor_cancellation_is_scoped_to_its_session(monkeypatch, tmp_path: Path):
    _database(monkeypatch, tmp_path)
    scope = ConversationScope(
        transport="feishu",
        tenant_id="tenant_1",
        visibility_scope="private",
        visibility_scope_id="ou_user_1",
        actor_id="ou_user_1",
    )
    plan = tracking.start_plan_monitor(
        session_id="sess_1",
        request_id="req_1",
        scope=scope,
        symbol="ETH_USDT",
        direction="short",
        entry_zone_low=2267,
        entry_zone_high=2282,
        valid_hours=8,
        daily_fetcher=_daily_fetcher("long"),
    )

    assert tracking.cancel_plan_monitor(
        session_id="other_session",
        plan_id=plan["plan_id"],
        user_instruction=f"请取消提醒 {plan['plan_id']}",
    )["status"] == "not_found"
    assert tracking.cancel_plan_monitor(
        session_id="sess_1",
        plan_id=plan["plan_id"],
        user_instruction=f"请取消提醒 {plan['plan_id']}",
    )["status"] == "cancelled"
    status = tracking.get_plan_monitors(session_id="sess_1")
    assert status["items"][0]["status"] == "cancelled"


def test_questioning_plan_does_not_cancel_it_without_explicit_user_instruction(monkeypatch, tmp_path: Path):
    TestingSession = _database(monkeypatch, tmp_path)
    scope = ConversationScope(
        transport="feishu",
        tenant_id="tenant_1",
        visibility_scope="private",
        visibility_scope_id="ou_user_1",
        actor_id="ou_user_1",
    )
    plan = tracking.start_plan_monitor(
        session_id="sess_1",
        request_id="req_1",
        scope=scope,
        symbol="ETH_USDT",
        direction="short",
        entry_zone_low=1652.32,
        entry_zone_high=1654.32,
        interval="1h",
        daily_fetcher=_daily_fetcher("long"),
    )

    result = tracking.cancel_plan_monitor(
        session_id="sess_1",
        plan_id=plan["plan_id"],
        user_instruction="ETH现价1660.97，这个设置不合理吧？",
    )

    assert result["status"] == "confirmation_required"
    session = TestingSession()
    try:
        idea = session.query(JournalIdea).filter_by(idea_id=plan["plan_id"]).one()
        assert idea.meta_json["plan_monitor"]["status"] == "active"
        assert session.query(JournalEvent).filter_by(event_type="plan_monitor_cancelled").count() == 0
    finally:
        session.close()


def test_negated_or_ambiguous_cancel_language_is_not_authorization():
    for text in (
        "这个计划不合理吧？",
        "不需要取消提醒",
        "要不要取消这个提醒？",
        "帮我解释一下为什么这个提醒这样设置",
        "请取消提醒后告诉我为什么这个计划不合理",
    ):
        assert tracking._user_explicitly_requests_cancel(text, "P00013") is False


def test_direct_cancel_command_with_plan_id_is_authorized():
    assert tracking._user_explicitly_requests_cancel("请取消提醒 P00013", "P00013") is True
    assert tracking._user_explicitly_requests_cancel("请取消这个提醒", "P00013") is True
    assert tracking._user_explicitly_requests_cancel("请停止监控 P00013", "P00013") is True
    assert tracking._user_explicitly_requests_cancel("麻烦把计划 P00013 关掉。", "P00013") is True
    assert tracking._user_explicitly_requests_cancel("先取消 P00013 再解释", "P00013") is False
    assert tracking._user_explicitly_requests_cancel("请取消提醒 P00014", "P00013") is False


def test_zone_reclaim_triggers_only_when_previous_close_is_beyond_zone():
    result = tracking.evaluate_zone_reclaim(
        direction="short",
        zone_low=1652.32,
        zone_high=1654.32,
        already_touched=False,
        previous_close=1660.97,
        candles=[
            {"high": 1661.0, "low": 1650.0, "close": 1651.8},
            {"high": 1654.0, "low": 1649.8, "close": 1652.0},
        ],
    )

    assert result["triggered"] is True
    assert result["candle"]["close"] == 1652.0

    no_break_then_retest = tracking.evaluate_zone_reclaim(
        direction="short",
        zone_low=1652.32,
        zone_high=1654.32,
        already_touched=False,
        previous_close=1660.97,
        candles=[{"high": 1654.0, "low": 1650.0, "close": 1652.0}],
    )
    assert no_break_then_retest["triggered"] is False

    waiting_for_retest = tracking.evaluate_zone_reclaim(
        direction="short",
        zone_low=1652.32,
        zone_high=1654.32,
        already_touched=False,
        previous_close=1651.8,
        candles=[{"high": 1651.9, "low": 1649.0, "close": 1650.5}],
    )
    assert waiting_for_retest["triggered"] is False


def test_monitor_notifies_once_after_zone_touch_and_rejection(monkeypatch, tmp_path: Path):
    TestingSession = _database(monkeypatch, tmp_path)
    created = datetime(2026, 11, 4, 0, 1, tzinfo=timezone.utc)
    session = TestingSession()
    session.add(JournalIdea(
        idea_id="P00001",
        session_id="sess_1",
        source_request_id="req_1",
        symbol="ETH_USDT",
        symbol_key="ETH_USDT",
        interval="15m",
        side="short",
        setup_type="plan_monitor",
        state="watch",
        entry_zone_low=2267,
        entry_zone_high=2282,
        valid_until=created + timedelta(hours=8),
        created_at=created,
        updated_at=created,
        meta_json={"plan_monitor": {
            "status": "active",
            "zone_touched": False,
            "last_entry_bar": "",
            "destination": {"receive_id": "ou_user_1", "receive_id_type": "open_id"},
        }},
    ))
    session.commit()
    session.close()

    payload = {"status": "success", "market": "crypto", "data": [
        {"time": "2026-11-04T00:00:00+00:00", "high": 2265, "low": 2258, "close": 2260},
        {"time": "2026-11-04T00:15:00+00:00", "high": 2274, "low": 2260, "close": 2270},
        {"time": "2026-11-04T00:30:00+00:00", "high": 2266, "low": 2260, "close": 2264},
    ]}
    sent = []
    attempts = 0
    attempt_numbers = []

    async def notify(plan, candle):
        nonlocal attempts
        attempts += 1
        attempt_numbers.append(plan["monitor"]["notification_attempt"])
        if attempts == 1:
            raise RuntimeError("temporary delivery failure")
        sent.append((plan["plan_id"], candle["close"]))

    first = asyncio.run(tracking.run_plan_monitor_cycle(
        now=datetime(2026, 11, 4, 0, 30, tzinfo=timezone.utc),
        market_fetcher=lambda **_kwargs: payload,
        notifier=notify,
    ))
    second = asyncio.run(tracking.run_plan_monitor_cycle(
        now=datetime(2026, 11, 4, 0, 45, tzinfo=timezone.utc),
        market_fetcher=lambda **_kwargs: payload,
        notifier=notify,
    ))
    third = asyncio.run(tracking.run_plan_monitor_cycle(
        now=datetime(2026, 11, 4, 0, 46, tzinfo=timezone.utc),
        market_fetcher=lambda **_kwargs: payload,
        notifier=notify,
    ))
    fourth = asyncio.run(tracking.run_plan_monitor_cycle(
        now=datetime(2026, 11, 4, 0, 47, tzinfo=timezone.utc),
        market_fetcher=lambda **_kwargs: payload,
        notifier=notify,
    ))
    session = TestingSession()
    try:
        idea = session.query(JournalIdea).filter_by(idea_id="P00001").one()
        assert first["triggered"] == 0
        assert second["failed"] == 1
        assert third["triggered"] == 1
        assert fourth["checked"] == 0
        assert attempts == 2
        assert attempt_numbers == [1, 2]
        assert sent == [("P00001", 2264.0)]
        assert idea.meta_json["plan_monitor"]["status"] == "triggered"
        assert session.query(JournalEvent).filter_by(event_type="plan_monitor_triggered").count() == 1
    finally:
        session.close()


def test_breakout_monitor_notifies_on_close_above_zone_from_inside(monkeypatch, tmp_path: Path):
    TestingSession = _database(monkeypatch, tmp_path)
    created = datetime(2026, 11, 4, 0, 1, tzinfo=timezone.utc)
    session = TestingSession()
    session.add(JournalIdea(
        idea_id="P00002",
        session_id="sess_1",
        source_request_id="req_breakout",
        symbol="ETH_USDT",
        symbol_key="ETH_USDT",
        interval="15m",
        side="long",
        setup_type="plan_monitor",
        state="watch",
        entry_zone_low=100,
        entry_zone_high=110,
        valid_until=created + timedelta(hours=8),
        created_at=created,
        updated_at=created,
        meta_json={"plan_monitor": {
            "status": "active",
            "condition": "zone_breakout",
            "last_entry_bar": "",
            "destination": {"receive_id": "ou_user_1", "receive_id_type": "open_id"},
        }},
    ))
    session.commit()
    session.close()

    payload = {"status": "success", "market": "crypto", "data": [
        {"time": "2026-11-04T00:00:00+00:00", "high": 107, "low": 103, "close": 105},
        {"time": "2026-11-04T00:15:00+00:00", "high": 112, "low": 104, "close": 111},
    ]}
    notices = []

    async def notify(plan, candle):
        notices.append((plan, candle))

    result = asyncio.run(tracking.run_plan_monitor_cycle(
        now=datetime(2026, 11, 4, 0, 30, tzinfo=timezone.utc),
        market_fetcher=lambda **_kwargs: payload,
        notifier=notify,
    ))

    assert result["triggered"] == 1
    assert len(notices) == 1
    plan, candle = notices[0]
    assert candle["previous_close"] == 105
    event = tracking.build_plan_monitor_event(plan, candle)
    assert "前一根收盘 105" in event
    assert "本根收盘 111 并上破观察区上沿 110" in event
    assert "前一根已收线15m K线收盘价不高于观察区上沿 110" in event

    session = TestingSession()
    try:
        idea = session.query(JournalIdea).filter_by(idea_id="P00002").one()
        monitor = idea.meta_json["plan_monitor"]
        assert monitor["status"] == "triggered"
        assert monitor["condition"] == "zone_breakout"
    finally:
        session.close()


def test_zone_reclaim_needs_a_zone_touch():
    result = tracking.evaluate_zone_reclaim(
        direction="short",
        zone_low=2267,
        zone_high=2282,
        already_touched=False,
        previous_close=2260,
        candles=[{"high": 2266, "low": 2258, "close": 2261}],
    )

    assert result["triggered"] is False
    assert result["zone_touched"] is False


def test_zone_breakout_triggers_from_inside_the_zone_in_both_directions():
    long_result = tracking.evaluate_zone_breakout(
        direction="long",
        zone_low=100,
        zone_high=110,
        previous_close=105,
        candles=[{"high": 112, "low": 104, "close": 111}],
    )
    short_result = tracking.evaluate_zone_breakout(
        direction="short",
        zone_low=100,
        zone_high=110,
        previous_close=105,
        candles=[{"high": 106, "low": 98, "close": 99}],
    )

    assert long_result["triggered"] is True
    assert long_result["previous_close"] == 105
    assert short_result["triggered"] is True
    assert short_result["previous_close"] == 105


def test_zone_breakout_requires_a_new_close_across_the_boundary():
    result = tracking.evaluate_zone_breakout(
        direction="long",
        zone_low=100,
        zone_high=110,
        previous_close=111,
        candles=[{"high": 114, "low": 110, "close": 112}],
    )

    assert result["triggered"] is False


def test_zone_breakout_does_not_trigger_on_a_wick_through_the_boundary():
    result = tracking.evaluate_zone_breakout(
        direction="long",
        zone_low=100,
        zone_high=110,
        previous_close=105,
        candles=[{"high": 114, "low": 104, "close": 109}],
    )

    assert result["triggered"] is False
