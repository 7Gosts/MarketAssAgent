from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
import pytest

import tools.plan_tracking as tracking
from core.conversation_scope import ConversationScope
from domain.market.indicators import wilder_atr
from infrastructure.persistence.models import Base, JournalEvent, JournalIdea, PaperOrder


def _database(monkeypatch, tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'plan_tracking.sqlite3'}")
    TestingSession = sessionmaker(bind=engine)
    Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(tracking, "get_session", lambda: TestingSession())
    return TestingSession


def _channel_payload(direction: str = "long", bars: int = 70) -> dict:
    """构造一段已收盘 K 线（任意周期）：long 逐根上涨并不断突破前 55 根高点，short 逐根下跌，none 横盘且从未突破。"""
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


def _market_fetcher(direction: str = "long"):
    """任何周期都返回同一段 K 线：标注类型只用监控周期自己的通道。"""
    return lambda *, symbol, interval: {**_channel_payload(direction), "interval": interval}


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
        "market_fetcher": _market_fetcher("long"),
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
        # 规则说明写出“到达后掉头”的两步和阈值来源，不再要求前一根 K 线收在区间之外；整根跳空越过观察区也算到达。
        assert "最高价到达或越过观察区下沿 2267 即为到达" in first["trigger_rule"]
        assert "整根跳空越过观察区也算" in first["trigger_rule"]
        assert "前收" not in first["trigger_rule"]
        assert "ATR 乘以 0.25 倍" in first["trigger_rule"]
        assert first["reversal_atr"] == 0.25
        # 注入的 4h K 线真实波幅恒为 3：阈值 0.25 × 3 = 0.75 点，相对最新收盘价 438 约为 0.17%。
        assert first["reversal_threshold"] == pytest.approx(0.75)
        assert first["reversal_threshold_pct"] == pytest.approx(0.75 / 438 * 100)
        # 4h 通道方向向上而计划做空：逆势计划，默认 4h、24 小时。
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
        market_fetcher=_market_fetcher("long"),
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
        market_fetcher=_market_fetcher("long"),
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
        market_fetcher=_market_fetcher("long"),
    )
    assert rejected["status"] == "error"


def test_plan_type_follows_the_monitor_interval_channel_direction(monkeypatch, tmp_path: Path):
    _database(monkeypatch, tmp_path)
    scope = ConversationScope(
        transport="feishu",
        tenant_id="tenant_1",
        visibility_scope="private",
        visibility_scope_id="ou_user_1",
        actor_id="ou_user_1",
    )

    def create(request_id, direction, market_fetcher, **extra):
        return tracking.start_plan_monitor(
            session_id="sess_1", request_id=request_id, scope=scope, symbol="ETH_USDT",
            direction=direction, entry_zone_low=2267, entry_zone_high=2282,
            market_fetcher=market_fetcher, **extra,
        )

    trend = create("req_trend", "short", _market_fetcher("short"))
    counter = create("req_counter", "long", _market_fetcher("short"))
    unlabeled = create("req_none", "short", _market_fetcher("none"))

    def failing_fetcher(*, symbol, interval):
        raise RuntimeError("market data unavailable")

    failed = create("req_failed", "short", failing_fetcher)

    # 方向与监控周期通道方向一致为顺势：默认有效期 72 小时、单笔风险 1%。
    assert (trend["plan_type"], trend["plan_type_label"], trend["risk_pct"]) == ("trend", "顺势计划", 1.0)
    trend_until = datetime.fromisoformat(trend["valid_until"])
    counter_until = datetime.fromisoformat(counter["valid_until"])
    assert abs((trend_until - counter_until) - timedelta(hours=48)) < timedelta(minutes=5)
    # 方向相反为逆势；没有方向或取不到该周期数据时为未标注，默认参数与逆势相同。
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
            interval="1d", market_fetcher=_market_fetcher(daily_direction),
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
        {"time": "2026-11-04T00:00:00+00:00", "high": 2278, "low": 2260, "close": 2270,
         "rule": "close_beyond_edge", "extreme": 2278.0, "closed_beyond_zone": False},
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
        market_fetcher=_market_fetcher("long"),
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
        market_fetcher=_market_fetcher("long"),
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


def _c(high: float, low: float, close: float) -> dict:
    return {"high": high, "low": low, "close": close}


def _reclaim(candles: list[dict], *, direction: str = "short", threshold: float = 5.0, **state) -> dict:
    return tracking.evaluate_zone_reclaim(
        direction=direction, zone_low=100.0, zone_high=110.0, extreme=None, already_touched=False,
        threshold=threshold, candles=candles, **state,
    )


def test_zone_reclaim_triggers_when_price_turns_after_arrival():
    # 到达后一根 K 线内掉头：收盘回到下沿之外即触发，并记录到达后的最高价。
    result = _reclaim([_c(108, 95, 104), _c(109, 98, 99)])
    assert result["triggered"] is True and result["rule"] == "close_beyond_edge"
    assert result["candle"]["close"] == 99 and result["extreme"] == 109
    assert result["closed_beyond_zone"] is False


def test_zone_reclaim_allows_several_candles_inside_the_zone_before_turning():
    path = [_c(105, 98, 103), _c(107, 101, 104), _c(106, 99, 102), _c(103, 94, 96)]
    # 到达后在区间内僵持多根，再掉头：收回下沿下方的那根触发，中间的 K 线不触发。
    result = _reclaim(path, threshold=10.0)
    assert result["triggered"] is True and result["rule"] == "close_beyond_edge"
    assert result["candle"]["close"] == 96 and result["extreme"] == 107
    # 阈值较小时，僵持里那根自最高价回撤 5 点的 K 线就按回撤规则触发，比收回下沿更早。
    earlier = _reclaim(path)
    assert earlier["triggered"] is True and earlier["rule"] == "retracement"
    assert earlier["candle"]["close"] == 102 and earlier["retreat"] == 5


def test_zone_reclaim_handles_a_fast_pass_through():
    # 整根 K 线跳空越过观察区（没有与区间重叠）也算到达；下一根收盘回落到下沿下方即触发，并注明曾收盘越过远端。
    result = _reclaim([_c(120, 112, 118), _c(119, 108, 99)])
    assert result["triggered"] is True and result["rule"] == "close_beyond_edge"
    assert result["closed_beyond_zone"] is True and result["extreme"] == 120

    # 冲过远端后只回落到区间内：收盘未回到下沿下方，但自最高价回撤达到阈值，按回撤规则触发。
    pullback = _reclaim([_c(120, 112, 118), _c(119, 108, 108)], threshold=10.0)
    assert pullback["triggered"] is True and pullback["rule"] == "retracement"
    assert pullback["closed_beyond_zone"] is True and pullback["retreat"] == 12


def test_zone_reclaim_fires_on_a_shallow_touch_that_closes_back_immediately():
    # 刚触及就掉头：到达的那根 K 线本身收盘回到下沿下方就触发，不比旧规则更晚。
    result = _reclaim([_c(101, 94, 97)], threshold=50.0)
    assert result["triggered"] is True and result["rule"] == "close_beyond_edge"
    assert result["zone_touched"] is True


def test_zone_reclaim_without_atr_only_fires_on_close_beyond_the_edge():
    # 阈值为 0（取不到 ATR）：只在收盘回到下沿下方时触发，回撤幅度不作为条件。
    waiting = _reclaim([_c(108, 95, 107), _c(107, 96, 101)], threshold=0.0)
    assert waiting["triggered"] is False
    assert waiting["zone_touched"] is True and waiting["extreme"] == 108
    assert _reclaim([_c(108, 95, 107), _c(107, 96, 99)], threshold=0.0)["triggered"] is True


def test_zone_reclaim_needs_a_zone_touch_first():
    # 没有到达观察区：收盘价再低也不触发，也不记录极值。
    result = _reclaim([_c(99, 94, 97), _c(98, 90, 91)])
    assert result["triggered"] is False
    assert result["zone_touched"] is False and result["extreme"] is None


def test_zone_reclaim_long_side_mirrors_the_short_rule():
    touch_only = _reclaim([_c(95, 92, 104)], direction="long", threshold=20.0)
    assert touch_only["triggered"] is False and touch_only["extreme"] == 92
    turned = _reclaim([_c(95, 92, 104), _c(112, 96, 111)], direction="long", threshold=20.0)
    assert turned["triggered"] is True and turned["rule"] == "close_beyond_edge" and turned["extreme"] == 92
    beyond = _reclaim([_c(95, 80, 85), _c(108, 84, 100)], direction="long", threshold=10.0)
    assert beyond["triggered"] is True and beyond["rule"] == "retracement"
    assert beyond["closed_beyond_zone"] is True and beyond["extreme"] == 80 and beyond["retreat"] == 20


def test_start_plan_monitor_reports_the_reversal_threshold_in_points(monkeypatch, tmp_path: Path):
    _database(monkeypatch, tmp_path)
    scope = ConversationScope(
        transport="feishu",
        tenant_id="tenant_1",
        visibility_scope="private",
        visibility_scope_id="ou_user_1",
        actor_id="ou_user_1",
    )
    # 监控周期 K 线真实波幅恒为 4：ATR 为 4，0.25 倍即 1 点，相对最新收盘价 200 为 0.5%。时间相对当前时钟构造。
    first_open = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=40)
    hourly = [
        {"time": (first_open + timedelta(hours=index)).isoformat(),
         "open": 200, "high": 202, "low": 198, "close": 200}
        for index in range(30)
    ]

    def fetcher(*, symbol, interval):
        return {"status": "success", "market": "crypto", "data": hourly} if interval == "1h" else _channel_payload("long")

    plan = tracking.start_plan_monitor(
        session_id="sess_1", request_id="req_1", scope=scope, symbol="ETH_USDT", direction="short",
        entry_zone_low=210, entry_zone_high=220, interval="1h", reversal_atr=0.25, market_fetcher=fetcher,
    )

    assert plan["status"] == "active" and plan["reversal_atr"] == 0.25
    assert plan["reversal_threshold"] == pytest.approx(1.0)
    assert plan["reversal_threshold_pct"] == pytest.approx(0.5)
    assert "ATR 乘以 0.25 倍（当前约 1 点）" in plan["trigger_rule"]
    rejected = tracking.start_plan_monitor(
        session_id="sess_1", request_id="req_2", scope=scope, symbol="ETH_USDT", direction="short",
        entry_zone_low=210, entry_zone_high=220, reversal_atr=0, market_fetcher=fetcher,
    )
    assert rejected["status"] == "error" and "回撤阈值倍数" in rejected["message"]
    # 回撤阈值倍数只对反转类有意义：突破类不校验它，也不记录和返回它。
    breakout = tracking.start_plan_monitor(
        session_id="sess_1", request_id="req_3", scope=scope, symbol="ETH_USDT", direction="long",
        entry_zone_low=210, entry_zone_high=220, condition="zone_breakout", reversal_atr=10,
        market_fetcher=fetcher,
    )
    assert breakout["status"] == "active" and "reversal_atr" not in breakout


def test_zone_reclaim_persists_arrival_and_extreme_across_cycles(monkeypatch, tmp_path: Path):
    TestingSession = _database(monkeypatch, tmp_path)
    created = datetime(2026, 11, 4, 0, 1, tzinfo=timezone.utc)
    session = TestingSession()
    session.add(JournalIdea(
        idea_id="P00001",
        session_id="sess_1",
        source_request_id="req_1",
        symbol="ETH_USDT",
        symbol_key="ETH_USDT",
        interval="1h",
        side="short",
        setup_type="plan_monitor",
        state="watch",
        entry_zone_low=150,
        entry_zone_high=160,
        valid_until=created + timedelta(hours=8),
        created_at=created,
        updated_at=created,
        meta_json={"plan_monitor": {
            "status": "active",
            "zone_touched": False,
            "last_entry_bar": "",
            "plan_type": "counter",
            "risk_pct": 0.5,
            "destination": {"receive_id": "ou_user_1", "receive_id_type": "open_id"},
        }},
    ))
    session.commit()
    session.close()

    def bar(hour: int, high: float, low: float, close: float) -> dict:
        return {"time": f"2026-11-04T{hour:02d}:00:00+00:00", "high": high, "low": low, "close": close}

    first_payload = {"status": "success", "market": "crypto", "data": [
        bar(0, 149, 140, 145),  # 未到达
        bar(1, 155, 148, 152),  # 到达，极值 155，收盘仍在区间内
    ]}
    second_payload = {"status": "success", "market": "crypto", "data": first_payload["data"] + [
        bar(2, 158, 150, 156),  # 区间内僵持，极值上移到 158
        bar(3, 157, 148, 149),  # 收盘回到下沿下方，触发
    ]}
    sent = []

    async def notify(plan, candle):
        sent.append((plan, candle))

    first = asyncio.run(tracking.run_plan_monitor_cycle(
        now=datetime(2026, 11, 4, 2, 0, tzinfo=timezone.utc),
        market_fetcher=lambda **_kwargs: first_payload, notifier=notify,
    ))
    session = TestingSession()
    try:
        monitor = session.query(JournalIdea).filter_by(idea_id="P00001").one().meta_json["plan_monitor"]
        assert first["triggered"] == 0
        assert monitor["status"] == "active"
        assert (monitor["zone_touched"], monitor["zone_extreme"], monitor["closed_beyond_zone"]) == (True, 155, False)
        assert monitor["last_entry_bar"] == "2026-11-04T01:00:00+00:00"
    finally:
        session.close()

    second = asyncio.run(tracking.run_plan_monitor_cycle(
        now=datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc),
        market_fetcher=lambda **_kwargs: second_payload, notifier=notify,
    ))
    assert second["triggered"] == 1 and len(sent) == 1
    plan, candle = sent[0]
    assert candle["close"] == 149 and candle["rule"] == "close_beyond_edge"
    assert candle["extreme"] == 158 and candle["closed_beyond_zone"] is False
    event = tracking.build_plan_monitor_event(plan, candle)
    assert "到达后最高价 158" in event and "回到 150下方" in event
    assert "冲过目标位再回落" not in event


def test_zone_reclaim_cycle_fires_on_retreat_and_keeps_state_across_cycles(monkeypatch, tmp_path: Path):
    TestingSession = _database(monkeypatch, tmp_path)
    created = datetime(2026, 11, 3, 12, 1, tzinfo=timezone.utc)
    session = TestingSession()
    session.add(JournalIdea(
        idea_id="P00001",
        session_id="sess_1",
        source_request_id="req_1",
        symbol="ETH_USDT",
        symbol_key="ETH_USDT",
        interval="1h",
        side="short",
        setup_type="plan_monitor",
        state="watch",
        entry_zone_low=150,
        entry_zone_high=160,
        valid_until=created + timedelta(hours=30),
        created_at=created,
        updated_at=created,
        meta_json={"plan_monitor": {
            "status": "active",
            "zone_touched": False,
            "last_entry_bar": "",
            "plan_type": "counter",
            "risk_pct": 0.5,
            "destination": {"receive_id": "ou_user_1", "receive_id_type": "open_id"},
        }},
    ))
    session.commit()
    session.close()

    def bar(day: int, hour: int, high: float, low: float, close: float) -> dict:
        return {"time": f"2026-11-{day:02d}T{hour:02d}:00:00+00:00", "high": high, "low": low, "close": close}

    # 建监控前 30 根波幅恒为 4 的 K 线，让 ATR 可用，阈值按默认的 0.25 倍计算。
    prelude_start = created - timedelta(hours=34)
    prelude = [
        {"time": (prelude_start + timedelta(hours=index)).isoformat(), "high": 142, "low": 138, "close": 140}
        for index in range(30)
    ]
    first_payload = {"status": "success", "market": "crypto", "data": prelude + [
        bar(3, 13, 148, 144, 145),  # 未到达
        bar(3, 14, 158, 154, 157),  # 到达，极值 158
        bar(3, 15, 164, 160, 163),  # 收盘越过区间上沿，极值 164；自极值回撤 1 点，未达阈值
    ]}
    second_payload = {"status": "success", "market": "crypto", "data": first_payload["data"] + [
        bar(3, 16, 163, 159, 160),  # 收盘仍在区间内，但自极值回撤 4 点，按回撤规则触发
    ]}
    sent = []

    async def notify(plan, candle):
        sent.append((plan, candle))

    first = asyncio.run(tracking.run_plan_monitor_cycle(
        now=datetime(2026, 11, 3, 16, 0, tzinfo=timezone.utc),
        market_fetcher=lambda **_kwargs: first_payload, notifier=notify,
    ))
    session = TestingSession()
    try:
        monitor = session.query(JournalIdea).filter_by(idea_id="P00001").one().meta_json["plan_monitor"]
        assert first["triggered"] == 0 and monitor["status"] == "active"
        assert (monitor["zone_touched"], monitor["zone_extreme"], monitor["closed_beyond_zone"]) == (True, 164, True)
    finally:
        session.close()

    second = asyncio.run(tracking.run_plan_monitor_cycle(
        now=datetime(2026, 11, 3, 17, 0, tzinfo=timezone.utc),
        market_fetcher=lambda **_kwargs: second_payload, notifier=notify,
    ))
    assert second["triggered"] == 1 and len(sent) == 1
    plan, candle = sent[0]
    expected_threshold = 0.25 * wilder_atr(second_payload["data"])
    assert candle["rule"] == "retracement" and candle["close"] == 160
    assert candle["extreme"] == 164 and candle["retreat"] == 4
    assert candle["reversal_threshold"] == pytest.approx(expected_threshold)
    assert candle["retreat_pct"] == pytest.approx(4 / 164 * 100)
    assert candle["closed_beyond_zone"] is True
    event = tracking.build_plan_monitor_event(plan, candle)
    assert f"自该极值回撤 4 点（{4 / 164 * 100:.2f}%），达到回撤阈值 {expected_threshold:g} 点" in event
    assert "冲过目标位再回落" in event


def test_monitor_event_text_reports_retracement_and_closed_beyond_zone():
    base = {"plan_id": "P00001", "symbol": "ETH_USDT", "direction": "short", "zone_low": 2274,
            "zone_high": 2283, "interval": "4h", "monitor": {}}
    candle = {
        "time": "2026-11-04T00:00:00+00:00", "high": 2280, "low": 2262, "close": 2263,
        "rule": "retracement", "extreme": 2300.0, "retreat": 37.0, "retreat_pct": 37 / 2300 * 100,
        "reversal_threshold": 18.0, "closed_beyond_zone": True,
    }

    text = tracking.build_plan_monitor_event(base, candle)

    assert "到达后最高价 2300" in text
    assert "自该极值回撤 37 点（1.61%），达到回撤阈值 18 点" in text
    assert "曾有K线收盘越过观察区远端" in text and "历史回放显示这类入场结果较差" in text
    assert "当前约 18 点" in text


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
