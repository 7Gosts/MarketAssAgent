from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from domain.market import indicators as indicators_module
from domain.market.analysis_service import analyze_market
from domain.market.indicators import (
    channel_direction,
    closed_klines,
    channel_facts,
    wilder_atr,
)
import tools.plan_tracking as tracking
from core.message_protocol import tool_message


NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def _channel_rows(direction: str, count: int = 70, *, last_open: datetime | None = None) -> list[dict]:
    """direction 为 long 时逐根上涨并突破前 55 根高点，short 时逐根下跌，none 时横盘。"""
    # 每根收盘价都高于（或低于）之前 55 根的最高价（最低价）；真实波幅恒为 3。
    step = {"long": 2.0, "short": -2.0}.get(direction, 0.0)
    last_open = last_open or NOW - timedelta(days=2)
    rows = []
    for index in range(count):
        close = 300 + step * index
        rows.append({
            "time": (last_open - timedelta(days=count - 1 - index)).isoformat(),
            "open": close, "high": close + 1, "low": close - 1, "close": close, "volume": 10,
        })
    return rows


def test_channel_direction_is_the_side_of_the_latest_breakout():
    assert channel_direction(_channel_rows("long")) == "long"
    assert channel_direction(_channel_rows("short")) == "short"
    # 横盘时从未突破过 55 根通道，没有方向。
    assert channel_direction(_channel_rows("none")) is None
    # K 线不足以形成一根完整的通道时不给出方向。
    assert channel_direction(_channel_rows("long", count=55)) is None


def test_wilder_atr_uses_true_range_and_needs_enough_bars():
    rows = [
        {"high": 11, "low": 9, "close": 10},
        {"high": 12, "low": 9, "close": 11},  # 前收 10：真实波幅 = max(3, 2, 1) = 3
        {"high": 13, "low": 11, "close": 12},
    ]
    assert wilder_atr(rows, period=2) == pytest.approx((3 + 2) / 2)
    assert wilder_atr(rows, period=22) is None
    assert wilder_atr([{"high": 1, "low": 0}] * 3 + [{"low": 0}] * 22, period=22) is None


def test_closed_klines_excludes_the_unclosed_bar_and_keeps_rows_without_time():
    rows = _channel_rows("long", count=3, last_open=NOW - timedelta(days=1))
    rows.append({**rows[-1], "high": 999})  # 没有时间字段，按已收盘处理
    rows.append({"time": (NOW - timedelta(hours=1)).isoformat(), "high": 5, "low": 1, "close": 2})
    closed = closed_klines(rows, now=NOW, period=timedelta(days=1))
    assert [row["high"] for row in closed] == [301, 303, 305, 999]


def test_channel_facts_reports_direction_channel_and_atr():
    facts = channel_facts(_channel_rows("short"), now=NOW, period=timedelta(days=1))
    # 最后 55 根已收盘 K 线：最高价来自其中最早的一根，最低价来自最后一根。
    assert facts == {
        "direction": "short", "high": 271, "low": 161, "atr": 3.0, "lookback": 55,
    }
    assert channel_facts(_channel_rows("long", count=50), now=NOW, period=timedelta(days=1)) is None


@patch("tools.market_data.fetch_market_data")
def test_each_analysis_period_carries_its_own_channel_and_presents_direction_in_chinese(mock_fetch, monkeypatch):
    monkeypatch.setattr(indicators_module, "get_ma_system", lambda: {
        "crypto": {"short": 8, "mid": 21, "long": 55}, "equity": {"short": 13, "mid": 34, "long": 89},
    })
    # 行情分析使用真实时钟判断 K 线是否收盘，测试数据的时间要相对当前时间构造。
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = _channel_rows("long", count=80, last_open=today - timedelta(days=2))
    # 当天尚未收盘的日线：不参与通道计算。
    rows.append({"time": today.isoformat(), "open": 460, "high": 1000, "low": 459, "close": 500, "volume": 1})
    mock_fetch.return_value = {"data": rows, "market": "crypto"}

    daily = analyze_market(**{"symbol": "ETHUSDT", "interval": "1d"})["items"][0]["analysis"]

    assert daily["channel"]["direction"] == "long"
    assert daily["channel"]["atr"] == 3.0
    # 最后一根未收盘的日线不参与通道计算：通道上沿来自最后一根已收盘 K 线。
    assert daily["channel"]["high"] == rows[-2]["high"] == 459
    assert daily["channel"] == {"direction": "long", "high": rows[-2]["high"], "low": rows[-56]["low"], "atr": 3.0, "lookback": 55}

    message = tool_message(tool_call_id="c1", name="analyze_market", result={"items": [{"analysis": daily}]})
    assert '"direction":"向上"' in message.content
    # 展示层原样保留数值字段，只翻译方向。
    assert '"atr":3.0' in message.content and '"high":459' in message.content
    # 展示层不能修改传入的原始结果。
    assert daily["channel"]["direction"] == "long"


@patch("tools.market_data.fetch_market_data")
def test_each_period_uses_only_its_own_candles_and_marks_direction_separately(mock_fetch, monkeypatch):
    monkeypatch.setattr(indicators_module, "get_ma_system", lambda: {
        "crypto": {"short": 8, "mid": 21, "long": 55},
    })
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    # 日线通道向下，4 小时通道向上：一次分析里各自按自己的 K 线判断，不互相替代。
    daily_rows = _channel_rows("short", count=70, last_open=today - timedelta(days=2))
    four_hour_start = today - timedelta(hours=4 * 82)
    four_hour_rows = [
        {"time": (four_hour_start + timedelta(hours=4 * index)).isoformat(),
         "open": 100 + 2 * index, "high": 101 + 2 * index, "low": 99 + 2 * index, "close": 100 + 2 * index, "volume": 1}
        for index in range(80)
    ]
    calls: list[tuple[str, str]] = []

    def fetch(*, symbol, interval):
        calls.append((symbol, interval))
        return {"data": daily_rows if interval == "1d" else four_hour_rows, "market": "crypto"}

    mock_fetch.side_effect = fetch
    result = analyze_market(**{"requests": [
        {"symbol": "ETHUSDT", "interval": "1d"}, {"symbol": "ETHUSDT", "interval": "4h"},
    ]})
    daily, four_hour = [item["analysis"] for item in result["items"]]

    # 每次分析只请求所分析的周期，不再额外请求日线。
    assert calls == [("ETHUSDT", "1d"), ("ETHUSDT", "4h")]
    assert daily["channel"]["direction"] == "short"
    assert four_hour["channel"]["direction"] == "long"
    assert four_hour["channel"]["high"] == 101 + 2 * 79 and four_hour["channel"]["low"] == 99 + 2 * (80 - 55)
    assert four_hour["channel"]["atr"] == 3.0
    assert "higher_timeframe" not in four_hour and "atr" not in four_hour


def _flat_candles(count: int, *, range_: float) -> list[dict]:
    return [{"high": 100 + range_, "low": 100 - range_, "close": 100} for _ in range(count)]


def _plan(plan_type: str, *, direction: str = "short", zone_high: float = 101.0) -> dict:
    monitor = {"plan_type": plan_type, "risk_pct": tracking.PLAN_TYPE_DEFAULTS[plan_type]["risk_pct"]}
    return {
        "plan_id": "P00001", "symbol": "ETH_USDT", "direction": direction, "interval": "4h",
        "zone_low": 99.0, "zone_high": zone_high, "monitor": monitor,
    }


def test_trigger_facts_for_every_plan_type_use_the_monitor_interval_atr():
    # 监控周期 K 线的 ATR 为 4（真实波幅 2 倍）；顺势、逆势和未标注都用同一个监控周期计算。
    for plan_type in ("trend", "counter", "unlabeled"):
        facts = tracking.build_trigger_facts(
            _plan(plan_type), close=100.0, monitor_candles=_flat_candles(30, range_=2),
        )
        assert facts["atr"] == 4 and facts["atr_source"] == "4h K线 22 根"
    # 顺势和未标注：只按 3 倍 ATR 止损，100 + 3×4 = 112。
    for plan_type in ("trend", "unlabeled"):
        facts = tracking.build_trigger_facts(
            _plan(plan_type), close=100.0, monitor_candles=_flat_candles(30, range_=2),
        )
        assert facts["stop"] == 112 and facts["notional_ratio"] == pytest.approx(1.0 / 12 if plan_type == "trend" else 0.5 / 12)
    # 逆势：观察区另一侧（101）比 ATR 止损（112）更近，取较宽的 112。
    facts = tracking.build_trigger_facts(
        _plan("counter"), close=100.0, monitor_candles=_flat_candles(30, range_=2),
    )
    assert facts["stop"] == 112 and facts["notional_ratio"] == pytest.approx(0.005 / 0.12)
    wider_zone = tracking.build_trigger_facts(
        _plan("counter", zone_high=120.0), close=100.0, monitor_candles=_flat_candles(30, range_=2),
    )
    assert wider_zone["stop"] == 120


def test_trigger_facts_cap_notional_size():
    # 止损距离只有 0.3%：按 0.5% 风险算出的仓位超过账户资金，上限取 100%。
    capped = tracking.build_trigger_facts(
        _plan("counter", zone_high=100.2), close=100.0, monitor_candles=_flat_candles(30, range_=0.05),
    )
    assert capped["stop_distance_pct"] == pytest.approx(0.003)
    assert capped["notional_ratio"] == 1.0


def test_monitor_event_text_reports_program_facts():
    candle = {
        "time": "2026-11-04T00:00:00+00:00", "high": 2278, "low": 2260, "close": 2270,
        "rule": "close_beyond_edge", "extreme": 2278.0, "closed_beyond_zone": False,
    }
    base = {"plan_id": "P00001", "symbol": "ETH_USDT", "direction": "short", "zone_low": 2274,
            "zone_high": 2283, "interval": "4h"}
    facts = {
        "plan_type": "counter", "entry": 2270.0, "risk_pct": 0.5, "atr": 5.0, "atr_source": "4h K线 22 根",
        "stop": 2285.0, "stop_distance_pct": 0.0304, "notional_ratio": 0.164,
    }

    text = tracking.build_plan_monitor_event({**base, "monitor": {"trigger_facts": facts}}, candle)
    assert "计划类型：逆势计划" in text
    assert "监控周期的 55 根通道方向" in text
    assert "参考入场价：2270" in text
    assert "止损参考价：2285" in text
    assert "建议名义仓位：不超过账户资金的 16.4%" in text
    assert "按单笔风险 0.5% 除以止损距离计算" in text
    assert "历史回放没有显示出逆势做法有优势" in text
    assert "以上数值由程序计算，是确定事实" in text

    trend_text = tracking.build_plan_monitor_event(
        {**base, "monitor": {"trigger_facts": {**facts, "plan_type": "trend"}}}, candle,
    )
    assert "计划类型：顺势计划" in trend_text and "不设固定止盈" in trend_text
    # 没有执行参考的监控（例如计算失败）仍然生成提醒文本。
    assert "止损参考价" not in tracking.build_plan_monitor_event(base, candle)


def test_compacted_analysis_keeps_channel_facts():
    from infrastructure.memory.context_builder import compact_tool_result

    analysis = {
        "current_price": 100.0,
        "channel": {"direction": "long", "high": 101.0, "low": 95.0, "atr": 1.5, "lookback": 55},
        "level_zones_v1": {"resistance_zones": [{"low": 110, "high": 112, "touches": 3}], "support_zones": []},
        "ma_alignment": {"ema20": "above"},
        "klines_summary": "x" * 5000,
    }
    result = {"status": "success", "items": [{"symbol": "ETH_USDT", "interval": "4h", "status": "success", "analysis": analysis}]}

    compacted = compact_tool_result("analyze_market", result)

    kept = compacted["items"][0]["analysis"]
    # 较早轮次的行情结果仍保留所分析周期的通道（方向、上下沿、ATR），顺势判断不会因精简而丢失。
    assert kept["channel"] == analysis["channel"]
    assert kept["level_zones_v1"]["resistance_zones"] == [{"low": 110, "high": 112}]
    assert "klines_summary" not in kept
    assert compacted["_note"]  # 结果确实被精简，而不是因为体积没有变小被原样返回
