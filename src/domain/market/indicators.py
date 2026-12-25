"""Indicator and level calculation domain logic."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from config.runtime_config import get_ma_system

CHANNEL_LOOKBACK = 55
ATR_PERIOD = 22
ATR_STOP_MULTIPLE = 3.0  # 止损和跟踪止损使用的 ATR 倍数
# 行情分析支持的周期与每根 K 线的时长，用于判断 K 线是否已收盘。
INTERVAL_PERIODS = {
    "1m": timedelta(minutes=1),
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
    "4h": timedelta(hours=4),
    "1d": timedelta(days=1),
    "1w": timedelta(weeks=1),
}

def _get_ma_config(symbol: str, *, market: str = "") -> dict[str, int]:
    """加密货币使用 crypto 参数，其余资产统一使用 equity 参数。"""
    ma_system = get_ma_system()
    market_key = str(market or "").strip().lower()
    symbol_key = str(symbol or "").strip().upper()
    crypto_tokens = ("BTC", "ETH", "SOL", "USDT", "BNB", "XRP", "DOGE")
    is_crypto = market_key == "crypto" or (
        market_key in {"", "unknown"} and any(token in symbol_key for token in crypto_tokens)
    )
    config_key = "crypto" if is_crypto else "equity"
    defaults = {
        "crypto": {"short": 8, "mid": 21, "long": 55},
        "equity": {"short": 13, "mid": 34, "long": 89},
    }
    return ma_system.get(config_key, defaults[config_key])


def _calculate_ma(closes: list[float], period: int) -> float | None:
    """计算简单移动平均"""
    if len(closes) < period:
        return None
    return round(sum(closes[-period:]) / period, 4)


def _determine_trend(closes: list[float], ma_values: dict[str, float | None]) -> str:
    """根据 MA 排列和价格位置判断趋势"""
    ma_short = ma_values.get("MA_short")
    ma_mid = ma_values.get("MA_mid")
    ma_long = ma_values.get("MA_long")

    if ma_short is None or ma_mid is None:
        # 数据不足，根据最近价格走势判断
        if len(closes) >= 5:
            recent_trend = closes[-5:]
            if recent_trend[-1] > recent_trend[0]:
                return "偏多"
            elif recent_trend[-1] < recent_trend[0]:
                return "偏空"
        return "震荡"

    # 多头排列: MA_short > MA_mid > MA_long, 且价格 > MA_short
    current = closes[-1]
    if ma_short > ma_mid and ma_mid > (ma_long or 0) and current > ma_short:
        return "偏多"
    # 空头排列: MA_short < MA_mid < MA_long, 且价格 < MA_short
    if ma_short < ma_mid and ma_mid < (ma_long or float("inf")) and current < ma_short:
        return "偏空"
    # 其他: 震荡
    return "震荡"


def _calculate_key_levels(
    klines: list[dict[str, Any]], left: int = 2, right: int = 2
) -> dict[str, list[float]]:
    """基于分形方法计算关键支撑/阻力位"""
    supports: list[float] = []
    resistances: list[float] = []

    highs = [k.get("high", k.get("最高", 0)) for k in klines if k.get("high") or k.get("最高")]
    lows = [k.get("low", k.get("最低", 0)) for k in klines if k.get("low") or k.get("最低")]

    if not highs or not lows:
        return {"support": [], "resistance": []}

    # 分形高点（resistance）
    for i in range(left, len(highs) - right):
        is_fractal_high = all(highs[i] >= highs[i - j] for j in range(1, left + 1)) and \
                          all(highs[i] >= highs[i + j] for j in range(1, right + 1))
        if is_fractal_high:
            resistances.append(highs[i])

    # 分形低点（support）
    for i in range(left, len(lows) - right):
        is_fractal_low = all(lows[i] <= lows[i - j] for j in range(1, left + 1)) and \
                         all(lows[i] <= lows[i + j] for j in range(1, right + 1))
        if is_fractal_low:
            supports.append(lows[i])

    # 取最近 3 个关键位
    return {
        "support": sorted(supports, reverse=True)[:3],
        "resistance": sorted(resistances)[:3],
    }


def _safe_float(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out


def _round_price(value: float | None, digits: int = 4) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def bar_time(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def closed_klines(klines: list[dict[str, Any]], *, now: datetime, period: timedelta) -> list[dict[str, Any]]:
    """返回已收盘的 K 线：开盘时间加一个周期不晚于 now；没有时间字段的行按已收盘处理。"""
    return [
        row for row in klines
        if isinstance(row, dict) and (bar_time(row.get("time")) is None or bar_time(row.get("time")) + period <= now)
    ]


def channel_direction(klines: list[dict[str, Any]], lookback: int = CHANNEL_LOOKBACK) -> str | None:
    """最近一次通道突破的方向：收盘价高于之前 lookback 根的最高价为 long，低于最低价为 short。"""
    direction = None
    for index in range(lookback, len(klines)):
        close = _safe_float(klines[index].get("close", klines[index].get("收盘")))
        highs = [_safe_float(row.get("high", row.get("最高"))) for row in klines[index - lookback:index]]
        lows = [_safe_float(row.get("low", row.get("最低"))) for row in klines[index - lookback:index]]
        if close is None or None in highs or None in lows:
            continue
        if close > max(highs):
            direction = "long"
        elif close < min(lows):
            direction = "short"
    return direction


def wilder_atr(klines: list[dict[str, Any]], period: int = ATR_PERIOD) -> float | None:
    """平均真实波幅（Wilder 平滑）；K 线不足或字段缺失时返回 None。"""
    if len(klines) < period:
        return None
    true_ranges: list[float] = []
    for index, row in enumerate(klines):
        high = _safe_float(row.get("high", row.get("最高")))
        low = _safe_float(row.get("low", row.get("最低")))
        if high is None or low is None:
            return None
        range_ = high - low
        if index:
            previous_close = _safe_float(klines[index - 1].get("close", klines[index - 1].get("收盘")))
            if previous_close is None:
                return None
            range_ = max(range_, abs(high - previous_close), abs(low - previous_close))
        true_ranges.append(range_)
    atr = sum(true_ranges[1:period]) / (period - 1)
    for range_ in true_ranges[period:]:
        atr = (atr * (period - 1) + range_) / period
    return atr


def channel_facts(klines: list[dict[str, Any]], *, now: datetime, period: timedelta) -> dict[str, Any] | None:
    """一个周期的通道事实：55 根通道的方向、上下沿和 ATR。只使用已收盘 K 线；数据不足时返回 None。"""
    closed = closed_klines(klines, now=now, period=period)
    if len(closed) < CHANNEL_LOOKBACK + 1:
        return None
    atr = wilder_atr(closed)
    window = closed[-CHANNEL_LOOKBACK:]
    highs = [_safe_float(row.get("high", row.get("最高"))) for row in window]
    lows = [_safe_float(row.get("low", row.get("最低"))) for row in window]
    if atr is None or None in highs or None in lows:
        return None
    return {
        "direction": channel_direction(closed),
        "high": _round_price(max(highs)),
        "low": _round_price(min(lows)),
        "atr": _round_price(atr),
        "lookback": CHANNEL_LOOKBACK,
    }


def _merge_level_candidates(
    key_levels: dict[str, list[float]],
    fib_levels: dict[str, float],
) -> list[float]:
    levels: list[float] = []
    for val in key_levels.get("support", []) or []:
        fv = _safe_float(val)
        if fv is not None:
            levels.append(fv)
    for val in key_levels.get("resistance", []) or []:
        fv = _safe_float(val)
        if fv is not None:
            levels.append(fv)

    # 将 fib 回撤位并入候选层级，后续统一按当前价重分支撑/阻力。
    for key, val in (fib_levels or {}).items():
        if "retracement_" not in str(key):
            continue
        fv = _safe_float(val)
        if fv is not None:
            levels.append(fv)

    return sorted(set(levels))


def _classify_levels_by_price(
    *,
    levels: list[float],
    current_price: float,
) -> tuple[list[float], list[float]]:
    supports = sorted([x for x in levels if x <= current_price], reverse=True)
    resistances = sorted([x for x in levels if x >= current_price])
    return supports, resistances


def _normalize_key_levels_by_price(
    *,
    key_levels: dict[str, list[float]],
    current_price: float,
) -> dict[str, list[float]]:
    raw_levels: list[float] = []
    for val in key_levels.get("support", []) or []:
        fv = _safe_float(val)
        if fv is not None:
            raw_levels.append(fv)
    for val in key_levels.get("resistance", []) or []:
        fv = _safe_float(val)
        if fv is not None:
            raw_levels.append(fv)
    supports, resistances = _classify_levels_by_price(levels=sorted(set(raw_levels)), current_price=current_price)
    return {
        "support": supports[:2],
        "resistance": resistances[:2],
    }
def _calculate_fib_levels(high: float, low: float) -> dict[str, float]:
    """计算斐波那契回撤与扩展水平"""
    diff = high - low
    return {
        "swing_high": round(high, 4),
        "swing_low": round(low, 4),
        "retracement_23.6%": round(high - diff * 0.236, 4),
        "retracement_38.2%": round(high - diff * 0.382, 4),
        "retracement_50.0%": round(high - diff * 0.5, 4),
        "retracement_61.8%": round(high - diff * 0.618, 4),
        "retracement_78.6%": round(high - diff * 0.786, 4),
        "extension_127.2%": round(high + diff * 0.272, 4),
        "extension_161.8%": round(high + diff * 0.618, 4),
        "extension_261.8%": round(high + diff * 1.618, 4),
    }
