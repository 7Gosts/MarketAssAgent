"""行情结构：摆动高低点和结构信号。"""

from __future__ import annotations

from typing import Any

from .indicators import _round_price

def _assess_structure_signals(
    trend: str,
    ma_values: dict[str, float | None],
    key_levels: dict[str, list],
) -> dict[str, Any]:
    """结构信号 — 描述可观测事实，不输出伪概率/百分比。"""
    ma_short = ma_values.get("MA_short")
    ma_mid = ma_values.get("MA_mid")
    ma_long = ma_values.get("MA_long")

    ma_alignment = "mixed"
    if ma_short and ma_mid and ma_long:
        if ma_short > ma_mid > ma_long:
            ma_alignment = "bullish"
        elif ma_short < ma_mid < ma_long:
            ma_alignment = "bearish"

    trend_ma_match = (
        (trend == "偏多" and ma_alignment == "bullish")
        or (trend == "偏空" and ma_alignment == "bearish")
    )

    supports = key_levels.get("support", [])
    resistances = key_levels.get("resistance", [])

    return {
        "ma_alignment": ma_alignment,
        "trend_ma_match": trend_ma_match,
        "trend_clarity": "directional" if trend in ("偏多", "偏空") else "range_bound",
        "key_levels": {
            "support_count": len(supports),
            "resistance_count": len(resistances),
        },
    }


def _detect_swing_highs_v2(
    klines: list[dict[str, Any]],
    *,
    window: int = 5,
    min_strength: float = 0.015,
) -> list[dict[str, Any]]:
    highs = [float(k.get("high", k.get("最高", 0)) or 0) for k in klines]
    lows = [float(k.get("low", k.get("最低", 0)) or 0) for k in klines]
    vols = [float(k.get("volume", k.get("成交量", 0)) or 0) for k in klines]
    out: list[dict[str, Any]] = []
    if len(klines) < window * 2 + 1:
        return out
    for i in range(window, len(klines) - window):
        left_highs = highs[i - window : i]
        right_highs = highs[i + 1 : i + window + 1]
        segment_lows = lows[i - window : i + window + 1]
        cur_high = highs[i]
        if cur_high <= 0 or not left_highs or not right_highs:
            continue
        if not (cur_high > max(left_highs) and cur_high > max(right_highs)):
            continue
        segment_low = min(v for v in segment_lows if v > 0) if any(v > 0 for v in segment_lows) else cur_high
        strength = (cur_high - segment_low) / max(cur_high, 1e-9)
        if strength < float(min_strength):
            continue
        out.append(
            {
                "price": _round_price(cur_high),
                "index": i,
                "strength": round(float(strength), 3),
                "volume": _round_price(vols[i]),
            }
        )
    return out


def _detect_swing_lows_v2(
    klines: list[dict[str, Any]],
    *,
    window: int = 5,
    min_strength: float = 0.015,
) -> list[dict[str, Any]]:
    highs = [float(k.get("high", k.get("最高", 0)) or 0) for k in klines]
    lows = [float(k.get("low", k.get("最低", 0)) or 0) for k in klines]
    vols = [float(k.get("volume", k.get("成交量", 0)) or 0) for k in klines]
    out: list[dict[str, Any]] = []
    if len(klines) < window * 2 + 1:
        return out
    for i in range(window, len(klines) - window):
        left_lows = lows[i - window : i]
        right_lows = lows[i + 1 : i + window + 1]
        segment_highs = highs[i - window : i + window + 1]
        cur_low = lows[i]
        if cur_low <= 0 or not left_lows or not right_lows:
            continue
        if not (cur_low < min(left_lows) and cur_low < min(right_lows)):
            continue
        segment_high = max(v for v in segment_highs if v > 0) if any(v > 0 for v in segment_highs) else cur_low
        strength = (segment_high - cur_low) / max(segment_high, 1e-9)
        if strength < float(min_strength):
            continue
        out.append(
            {
                "price": _round_price(cur_low),
                "index": i,
                "strength": round(float(strength), 3),
                "volume": _round_price(vols[i]),
            }
        )
    return out
