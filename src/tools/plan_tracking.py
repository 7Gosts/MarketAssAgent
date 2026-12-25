from __future__ import annotations

import asyncio
import logging
import math
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from core.conversation_scope import ConversationScope
from infrastructure.persistence.analysis_snapshot_repository import normalize_snapshot_symbol
from infrastructure.persistence.db import get_session
from infrastructure.persistence.models import JournalEvent, JournalIdea
from domain.trading.types import ORDER_NOTICE_EVENTS
from infrastructure.persistence.paper_trading_repository import plan_of
from domain.market.indicators import (
    ATR_PERIOD,
    ATR_STOP_MULTIPLE,
    INTERVAL_PERIODS,
    channel_facts,
    wilder_atr,
)
from tools.market_data import fetch_market_data

logger = logging.getLogger(__name__)
POLL_SECONDS = 15 * 60
# 计划提醒可以使用的监控周期，K 线时长统一用行情分析的 INTERVAL_PERIODS。
MONITOR_INTERVALS = ("15m", "1h", "4h", "1d")
MAX_VALID_HOURS = 72
DAILY_INTERVAL = "1d"
# 回撤阈值的默认倍数：历史回放显示 0.25 倍与 0.5 倍的每笔盈亏没有差别，0.25 倍提醒更早。
DEFAULT_REVERSAL_ATR = 0.25
REVERSAL_ATR_RANGE = (0.05, 5.0)
PLAN_TYPE_LABELS = {"trend": "顺势计划", "counter": "逆势计划", "unlabeled": "未标注计划"}
DEFAULT_MONITOR_INTERVAL = "4h"
# 各类计划的默认参数。顺势表示计划方向与监控周期的 55 根通道方向一致，逆势相反，未标注表示取不到通道方向。
PLAN_TYPE_DEFAULTS = {
    "trend": {"valid_hours": 72, "risk_pct": 1.0},
    "counter": {"valid_hours": 24, "risk_pct": 0.5},
    "unlabeled": {"valid_hours": 24, "risk_pct": 0.5},
}


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse_time(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _optional_float(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _monitor_data(idea: JournalIdea) -> dict[str, Any]:
    return dict((idea.meta_json or {}).get("plan_monitor") or {})


def feishu_destination(scope: ConversationScope | None) -> dict[str, str] | None:
    if scope is None or scope.transport != "feishu":
        return None
    if scope.visibility_scope == "group":
        receive_id, receive_id_type = scope.visibility_scope_id, "chat_id"
    else:
        receive_id, receive_id_type = scope.actor_id, "open_id"
    if not receive_id:
        return None
    return {"receive_id": receive_id, "receive_id_type": receive_id_type}


def interval_rows(
    symbol: str,
    interval: str,
    market_fetcher: Callable[..., dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """读取一个周期的 K 线；读取失败时返回空列表。"""
    try:
        payload = (market_fetcher or fetch_market_data)(symbol=symbol, interval=interval)
    except Exception:
        logger.exception("读取 %s K 线失败 symbol=%s", interval, symbol)
        return []
    if not isinstance(payload, dict) or payload.get("status") != "success":
        return []
    return list(payload.get("data") or [])


def label_by_channel(direction: str, channel: dict[str, Any] | None) -> dict[str, Any]:
    """按“方向与通道方向是否一致”标注类型；取不到通道方向时标为未标注。"""
    trend_direction = str((channel or {}).get("direction") or "") or None
    if trend_direction is None:
        plan_type = "unlabeled"
    elif trend_direction == direction:
        plan_type = "trend"
    else:
        plan_type = "counter"
    return {"plan_type": plan_type, "trend_direction": trend_direction, "channel": channel}


def label_by_interval_rows(
    direction: str,
    interval: str,
    rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """用已经取到的该周期 K 线，按方向与该周期 55 根通道方向是否一致标注类型。"""
    channel = channel_facts(rows, now=_now_utc(), period=INTERVAL_PERIODS[interval])
    return label_by_channel(direction, channel)


def label_by_interval(
    direction: str,
    symbol: str,
    interval: str,
    market_fetcher: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """读取一个周期的 K 线，按方向与该周期 55 根通道方向是否一致标注类型。"""
    return label_by_interval_rows(direction, interval, interval_rows(symbol, interval, market_fetcher))


def start_plan_monitor(
    *,
    session_id: str,
    request_id: str,
    scope: ConversationScope | None,
    symbol: str,
    direction: str,
    entry_zone_low: float,
    entry_zone_high: float,
    condition: str = "zone_reclaim",
    interval: str | None = None,
    valid_hours: int | None = None,
    reversal_atr: float | None = None,
    market_fetcher: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Persist an entry alert. It never creates a paper order.

    计划类型由代码按方向与监控周期的 55 根通道方向是否一致标注；未传有效期时按类型取默认值。
    reversal_atr 是反转类提醒的回撤阈值倍数（监控周期 ATR 的倍数）。
    market_fetcher 是可注入的行情读取函数：用于标注类型和创建时估算回撤阈值。
    """
    destination = feishu_destination(scope)
    if destination is None:
        return {"status": "error", "message": "计划提醒目前只支持飞书私聊或群聊。"}

    clean_symbol = str(symbol or "").strip().upper().replace("-", "_")
    clean_direction = str(direction or "").strip().lower()
    clean_condition = str(condition or "zone_reclaim").strip().lower()
    try:
        low, high = float(entry_zone_low), float(entry_zone_high)
        requested_hours = int(valid_hours) if valid_hours is not None else None
        clean_reversal_atr = float(reversal_atr) if reversal_atr is not None else DEFAULT_REVERSAL_ATR
    except (TypeError, ValueError):
        return {"status": "error", "message": "入场区间、有效小时数和回撤阈值倍数必须是有效数字。"}
    if (
        not clean_symbol
        or clean_direction not in {"long", "short"}
        or not math.isfinite(low)
        or not math.isfinite(high)
        or low <= 0
        or low >= high
    ):
        return {"status": "error", "message": "标的、方向或入场区间无效。"}
    if clean_condition not in {"zone_reclaim", "zone_breakout"}:
        return {"status": "error", "message": "触发模式支持 zone_reclaim 或 zone_breakout。"}
    # 回撤阈值倍数只对反转类有意义，突破类不校验也不记录。
    if clean_condition == "zone_reclaim" and not REVERSAL_ATR_RANGE[0] <= clean_reversal_atr <= REVERSAL_ATR_RANGE[1]:
        return {"status": "error", "message": f"回撤阈值倍数支持 {REVERSAL_ATR_RANGE[0]:g} 到 {REVERSAL_ATR_RANGE[1]:g}。"}
    if clean_condition == "zone_breakout":
        clean_reversal_atr = None
    clean_session = str(session_id or "").strip()
    if not clean_session:
        return {"status": "error", "message": "会话范围缺失，无法创建计划提醒。"}

    # 重复请求直接返回已有计划，不重复请求行情。
    session = get_session()
    try:
        clean_request = str(request_id or "").strip()
        existing = None
        if clean_request:
            existing = (
                session.query(JournalIdea)
                .filter(
                    JournalIdea.session_id == clean_session,
                    JournalIdea.source_request_id == clean_request,
                )
                .order_by(JournalIdea.id.desc())
                .first()
            )
        if existing is not None and _monitor_data(existing):
            return _plan_view(existing)
    finally:
        session.close()

    clean_interval = str(interval or DEFAULT_MONITOR_INTERVAL).strip().lower()
    if clean_interval not in MONITOR_INTERVALS:
        return {"status": "error", "message": "监控周期支持 15m、1h、4h 或 1d。"}

    # 标注类型和估算回撤阈值用同一份监控周期 K 线：这就是“一个周期一套指标”。
    rows = interval_rows(clean_symbol, clean_interval, market_fetcher)
    classified = label_by_interval_rows(clean_direction, clean_interval, rows)
    plan_type = classified["plan_type"]
    defaults = PLAN_TYPE_DEFAULTS[plan_type]
    hours = requested_hours if requested_hours is not None else int(defaults["valid_hours"])
    if clean_interval == DAILY_INTERVAL and plan_type != "trend":
        return {"status": "error", "message": "日线监控只用于顺势计划，请改用 4h 或更短的周期。"}
    if not 1 <= hours <= MAX_VALID_HOURS:
        return {"status": "error", "message": "有效期支持 1 到 72 小时。"}

    # 创建时按监控周期当前 ATR 估算阈值点数，只用于向用户说明；触发时按当时的 ATR 重新计算。
    threshold, threshold_pct = (None, None)
    if clean_condition == "zone_reclaim":
        threshold, threshold_pct = _estimate_reversal_threshold(clean_interval, clean_reversal_atr, rows)

    now = _now_utc()
    session = get_session()
    try:
        clean_request = str(request_id or "").strip()
        idea = JournalIdea(
            idea_id=f"pending_{uuid.uuid4().hex}",
            session_id=clean_session,
            source_request_id=clean_request,
            current_order_id=None,
            symbol=clean_symbol,
            symbol_key=normalize_snapshot_symbol(clean_symbol),
            interval=clean_interval,
            side=clean_direction,
            setup_type="plan_monitor",
            state="watch",
            entry_zone_low=low,
            entry_zone_high=high,
            valid_until=now + timedelta(hours=hours),
            strategy_reason="后台入场条件提醒；不是模拟订单或开仓记录。",
            meta_json={"plan_monitor": {
                "status": "active",
                "condition": clean_condition,
                "zone_touched": False,
                "zone_extreme": None,
                "closed_beyond_zone": False,
                "reversal_atr": clean_reversal_atr,
                "last_entry_bar": "",
                "destination": destination,
                "conversation_scope": scope.to_meta(),
                "plan_type": plan_type,
                "trend_direction": classified["trend_direction"],
                "channel": classified["channel"],
                "risk_pct": defaults["risk_pct"],
            }},
            created_at=now,
            updated_at=now,
        )
        session.add(idea)
        session.flush()
        plan_id = f"P{int(idea.id):05d}"
        idea.idea_id = plan_id
        session.add(JournalEvent(
            idea_id=plan_id,
            order_id=None,
            session_id=clean_session,
            event_type="plan_monitor_created",
            new_idea_state="watch",
            event_time=now,
            request_id=clean_request,
            payload_json={
                "symbol": clean_symbol,
                "interval": clean_interval,
                "direction": clean_direction,
                "condition": clean_condition,
                "plan_type": plan_type,
            },
            created_at=now,
        ))
        session.commit()
        view = _plan_view(idea, reversal_threshold=threshold)
        view["reversal_threshold"] = threshold
        view["reversal_threshold_pct"] = threshold_pct
        return view
    except Exception as exc:
        session.rollback()
        logger.exception("创建计划提醒失败")
        return {"status": "error", "message": "创建计划提醒失败，检查数据库连接和配置后重试。"}
    finally:
        session.close()


def _estimate_reversal_threshold(
    interval: str,
    multiple: float,
    rows: list[dict[str, Any]],
) -> tuple[float | None, float | None]:
    """按监控周期已收盘 K 线的 ATR 估算回撤阈值的点数和相对最新收盘价的百分比；取不到时返回 (None, None)。"""
    closed = _closed_candles({"data": rows}, _now_utc(), interval) if rows else []
    atr = wilder_atr(closed)
    try:
        price = float(closed[-1]["close"])
    except (IndexError, KeyError, TypeError, ValueError):
        price = 0.0
    if not atr or price <= 0:
        return None, None
    threshold = multiple * atr
    return threshold, threshold / price * 100


_CANCEL_ACTION = r"(?:取消|撤销|停止|停掉|关闭|关掉)(?:一下|掉)?"
_CANCEL_TARGET = r"(?:(?:这个|该|当前)?(?:后台)?(?:计划|提醒|监控)|这条提醒|(?:计划|提醒|监控)\s*P\d{1,12}|P\d{1,12})"


def _user_explicitly_requests_cancel(user_instruction: str, plan_id: str) -> bool:
    text = " ".join(str(user_instruction or "").split())
    clean_plan_id = str(plan_id or "").strip()
    if not text or not re.fullmatch(r"P\d{1,12}", clean_plan_id):
        return False
    mentioned_plan_ids = re.findall(r"\bP\d{1,12}\b", text, flags=re.IGNORECASE)
    if mentioned_plan_ids and clean_plan_id.upper() not in {item.upper() for item in mentioned_plan_ids}:
        return False
    if "?" in text or "？" in text:
        return False
    if re.search(r"(?:取消|撤销|停止|停掉|关闭|关掉).{0,18}(?:因为|为什么|原因|不合理|有问题|是否|能否|是不是)", text):
        return False
    if re.search(r"(?:不要|别|不想|不需要|不必|没必要|不|暂不|先不|无需|不用)\s*(?:再)?\s*" + _CANCEL_ACTION, text):
        return False

    request_prefix = r"(?:请|麻烦|帮我|替我|帮忙|我想(?:要)?|我决定|我改主意)[，,：:\s]*"
    target = (
        rf"(?:{_CANCEL_TARGET})(?:\s*{re.escape(clean_plan_id)})?"
        rf"|(?:提醒|计划|监控)?\s*{re.escape(clean_plan_id)}(?:的(?:提醒|计划|监控))?"
    )
    punctuation = r"[。.!！\s]*"
    patterns = (
        r"^" + request_prefix + r"(?:把\s*)?" + target + r"\s*" + _CANCEL_ACTION + punctuation + r"$",
        r"^" + request_prefix + _CANCEL_ACTION + r"\s*" + target + punctuation + r"$",
        r"^(?:把\s*)?" + target + r"\s*" + _CANCEL_ACTION + punctuation + r"$",
        r"^" + _CANCEL_ACTION + r"\s*" + target + punctuation + r"$",
    )
    return any(re.search(pattern, text) is not None for pattern in patterns)


def cancel_plan_monitor(
    *, session_id: str, plan_id: str, request_id: str = "", user_instruction: str = "",
) -> dict[str, Any]:
    if not _user_explicitly_requests_cancel(user_instruction, plan_id):
        return {
            "status": "confirmation_required",
            "plan_id": plan_id,
            "message": "未取消提醒。仅当用户当前消息明确要求取消该计划时才执行；询问或指出计划不合理不等于取消。",
        }
    session = get_session()
    try:
        idea = session.query(JournalIdea).filter(
            JournalIdea.idea_id == str(plan_id or "").strip(),
            JournalIdea.session_id == str(session_id or "").strip(),
        ).first()
        if idea is None or not _monitor_data(idea):
            return {"status": "not_found", "plan_id": plan_id}
        monitor = _monitor_data(idea)
        if monitor.get("status") not in {"active", "notice_pending"}:
            return {"status": str(monitor.get("status") or "unknown"), "plan_id": plan_id}

        now = _now_utc()
        monitor["status"] = "cancelled"
        idea.meta_json = {**dict(idea.meta_json or {}), "plan_monitor": monitor}
        idea.state = "cancelled"
        idea.updated_at = now
        session.add(JournalEvent(
            idea_id=idea.idea_id,
            order_id=None,
            session_id=idea.session_id,
            event_type="plan_monitor_cancelled",
            old_idea_state="watch",
            new_idea_state="cancelled",
            event_time=now,
            request_id=str(request_id or ""),
            created_at=now,
        ))
        session.commit()
        return {"status": "cancelled", "plan_id": plan_id}
    except Exception as exc:
        session.rollback()
        logger.exception("取消计划提醒失败 plan_id=%s", plan_id)
        return {"status": "error", "plan_id": plan_id, "message": "取消计划提醒失败，请稍后重试。"}
    finally:
        session.close()


def get_plan_monitors(*, session_id: str, symbol: str = "") -> dict[str, Any]:
    session = get_session()
    try:
        query = session.query(JournalIdea).filter(JournalIdea.session_id == str(session_id or "").strip())
        if symbol:
            query = query.filter(JournalIdea.symbol_key == normalize_snapshot_symbol(symbol))
        items = [
            _plan_view(idea)
            for idea in query.order_by(JournalIdea.created_at.desc()).limit(30).all()
            if _monitor_data(idea)
        ]
        return {"status": "success", "items": items}
    except Exception as exc:
        logger.exception("读取计划提醒失败")
        return {"status": "error", "items": [], "message": "读取计划提醒失败，请稍后重试。"}
    finally:
        session.close()


def _plan_view(idea: JournalIdea, *, reversal_threshold: float | None = None) -> dict[str, Any]:
    monitor = _monitor_data(idea)
    interval = idea.interval
    low = float(idea.entry_zone_low)
    high = float(idea.entry_zone_high)
    direction = idea.side
    condition = str(monitor.get("condition") or "zone_reclaim")
    plan_type = str(monitor.get("plan_type") or "unlabeled")
    reversal_atr = float(monitor.get("reversal_atr") or DEFAULT_REVERSAL_ATR)
    return {
        "status": str(monitor.get("status") or "active"),
        "plan_id": idea.idea_id,
        "symbol": idea.symbol,
        "direction": idea.side,
        "condition": condition,
        "trigger_rule": _trigger_rule(
            direction=direction,
            condition=condition,
            interval=interval,
            zone_low=low,
            zone_high=high,
            reversal_atr=reversal_atr,
            reversal_threshold=reversal_threshold,
        ),
        "interval": interval,
        "entry_zone": [idea.entry_zone_low, idea.entry_zone_high],
        "valid_until": idea.valid_until.isoformat() if idea.valid_until else None,
        # 没有类型记录的监控按未标注显示。
        "plan_type": plan_type,
        "plan_type_label": PLAN_TYPE_LABELS[plan_type],
        "trend_direction": monitor.get("trend_direction"),
        "risk_pct": monitor.get("risk_pct", PLAN_TYPE_DEFAULTS["unlabeled"]["risk_pct"]),
        **({"reversal_atr": reversal_atr} if condition == "zone_reclaim" else {}),
    }


def _trigger_rule(
    *, direction: str, condition: str, interval: str, zone_low: float, zone_high: float,
    reversal_atr: float = DEFAULT_REVERSAL_ATR, reversal_threshold: float | None = None,
) -> str:
    if condition == "zone_breakout":
        if direction == "short":
            return (
                f"单阶段下破提醒：前一根已收线{interval} K线收盘价不低于观察区下沿 {zone_low:g}，"
                f"本根收盘价低于 {zone_low:g} 时触发；不等待之后的反抽。"
            )
        return (
            f"单阶段上破提醒：前一根已收线{interval} K线收盘价不高于观察区上沿 {zone_high:g}，"
            f"本根收盘价高于 {zone_high:g} 时触发；不等待之后的回踩。"
        )
    threshold_text = f"监控周期 {ATR_PERIOD} 根 ATR 乘以 {reversal_atr:g} 倍"
    if reversal_threshold:
        threshold_text += f"（当前约 {reversal_threshold:g} 点）"
    threshold_text += "，取不到 ATR 时只按收盘条件触发"
    if direction == "short":
        return (
            f"做空反抽确认：①监控启动后，{interval} K线最高价到达或越过观察区下沿 {zone_low:g} 即为到达"
            f"（观察区 {zone_low:g}–{zone_high:g}，影线触及、整根跳空越过观察区也算，到达状态一直保留）；"
            f"②到达后记录最高价，以下两个条件任一先发生即触发："
            f"某根已收盘K线收盘价低于观察区下沿 {zone_low:g}，"
            f"或收盘价从到达后的最高价回撤达到阈值。阈值 = {threshold_text}。"
        )
    return (
        f"做多回踩确认：①监控启动后，{interval} K线最低价到达或越过观察区上沿 {zone_high:g} 即为到达"
        f"（观察区 {zone_low:g}–{zone_high:g}，影线触及、整根跳空越过观察区也算，到达状态一直保留）；"
        f"②到达后记录最低价，以下两个条件任一先发生即触发："
        f"某根已收盘K线收盘价高于观察区上沿 {zone_high:g}，"
        f"或收盘价从到达后的最低价回升达到阈值。阈值 = {threshold_text}。"
    )


def evaluate_zone_reclaim(
    *, direction: str, zone_low: float, zone_high: float, already_touched: bool,
    extreme: float | None, threshold: float, candles: list[dict[str, Any]],
    closed_beyond_zone: bool = False,
) -> dict[str, Any]:
    """反转类规则：K 线到达观察区后，收盘回到近端边界之外，或收盘价从到达后的极值回撤达到阈值，任一先发生即触发。

    extreme 是到达后的最高价（做空）或最低价（做多）；threshold 是回撤阈值的点数，为 0 时只按收盘条件触发。
    """
    touched = already_touched
    beyond = closed_beyond_zone
    short = direction == "short"
    for candle in candles:
        try:
            high, low, close = float(candle["high"]), float(candle["low"]), float(candle["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if not touched and ((short and high >= zone_low) or (not short and low <= zone_high)):
            touched = True
        if not touched:
            continue
        if short:
            extreme = high if extreme is None else max(extreme, high)
            beyond = beyond or close > zone_high
            rule = "close_beyond_edge" if close < zone_low else ""
            retreat = extreme - close
        else:
            extreme = low if extreme is None else min(extreme, low)
            beyond = beyond or close < zone_low
            rule = "close_beyond_edge" if close > zone_high else ""
            retreat = close - extreme
        if not rule and threshold > 0 and retreat >= threshold:
            rule = "retracement"
        if rule:
            return {
                "triggered": True, "rule": rule, "zone_touched": touched, "extreme": extreme,
                "closed_beyond_zone": beyond, "retreat": retreat, "candle": candle,
            }
    return {
        "triggered": False, "rule": "", "zone_touched": touched, "extreme": extreme,
        "closed_beyond_zone": beyond, "candle": None,
    }


def evaluate_zone_breakout(
    *, direction: str, zone_low: float, zone_high: float,
    previous_close: float | None, candles: list[dict[str, Any]],
) -> dict[str, Any]:
    """Evaluate a newly closed candle crossing an entry-zone boundary."""
    for candle in candles:
        try:
            close = float(candle["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if previous_close is not None:
            crossed_up = previous_close <= zone_high and close > zone_high
            crossed_down = previous_close >= zone_low and close < zone_low
            if (direction == "short" and crossed_down) or (direction != "short" and crossed_up):
                return {
                    "triggered": True,
                    "previous_close": previous_close,
                    "candle": candle,
                }
        previous_close = close
    return {"triggered": False, "previous_close": previous_close, "candle": None}


def _closed_candles(
    payload: dict[str, Any],
    now: datetime,
    interval: str,
) -> list[dict[str, Any]]:
    duration = INTERVAL_PERIODS[interval]
    candles = []
    for row in payload.get("data") or []:
        if not isinstance(row, dict):
            continue
        start = _parse_time(row.get("time"))
        if start is not None and start + duration <= now:
            candles.append({**row, "_start": start})
    return sorted(candles, key=lambda row: row["_start"])


def _snapshot_plan(idea: JournalIdea) -> dict[str, Any]:
    return {
        "plan_id": idea.idea_id,
        "session_id": idea.session_id,
        "symbol": idea.symbol,
        "direction": idea.side,
        "interval": idea.interval,
        "zone_low": float(idea.entry_zone_low),
        "zone_high": float(idea.entry_zone_high),
        "created_at": idea.created_at,
        "valid_until": idea.valid_until,
        "monitor": _monitor_data(idea),
    }


def _save_monitor(
    plan: dict[str, Any],
    *,
    status: str | None = None,
    event_type: str = "",
    payload: dict[str, Any] | None = None,
) -> bool:
    session = get_session()
    try:
        idea = session.query(JournalIdea).filter(
            JournalIdea.idea_id == plan["plan_id"],
            JournalIdea.session_id == plan["session_id"],
            JournalIdea.state == "watch",
        ).first()
        if idea is None:
            return False
        monitor = _monitor_data(idea)
        if monitor.get("status") not in {"active", "notice_pending"}:
            return False
        monitor.update(plan["monitor"])
        if status:
            monitor["status"] = status
        idea.meta_json = {**dict(idea.meta_json or {}), "plan_monitor": monitor}
        idea.updated_at = _now_utc()
        if status == "expired":
            idea.state = "expired"
        if event_type:
            session.add(JournalEvent(
                idea_id=idea.idea_id,
                order_id=None,
                session_id=idea.session_id,
                event_type=event_type,
                old_idea_state="watch",
                new_idea_state=idea.state,
                event_time=idea.updated_at,
                event_price=(payload or {}).get("close"),
                payload_json=payload or {},
                created_at=idea.updated_at,
            ))
        session.commit()
        return True
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def build_trigger_facts(
    plan: dict[str, Any],
    *,
    close: float,
    monitor_candles: list[dict[str, Any]],
) -> dict[str, Any]:
    """触发时由程序计算的执行参考：止损参考价、建议名义仓位，以及计划类型。止损按监控周期的 ATR 计算。"""
    monitor = plan["monitor"]
    plan_type = monitor["plan_type"]
    short = plan["direction"] == "short"
    entry = float(close)
    risk_pct = float(monitor["risk_pct"])
    atr = wilder_atr(monitor_candles)
    atr_source = f"{plan['interval']} K线 {ATR_PERIOD} 根"
    facts: dict[str, Any] = {"plan_type": plan_type, "entry": entry, "risk_pct": risk_pct}
    if atr:
        stop = entry + ATR_STOP_MULTIPLE * atr if short else entry - ATR_STOP_MULTIPLE * atr
        if plan_type != "trend":
            # 逆势和未标注的计划：取观察区另一侧与 ATR 止损中较宽的一个。
            stop = max(stop, plan["zone_high"]) if short else min(stop, plan["zone_low"])
        distance_pct = abs(entry - stop) / entry
        facts.update(
            atr=atr, atr_source=atr_source, stop=stop, stop_distance_pct=distance_pct,
            notional_ratio=min(1.0, (risk_pct / 100) / distance_pct),
        )
    return facts


def _trigger_facts_text(facts: dict[str, Any] | None) -> str:
    if not facts:
        return ""
    plan_type = facts["plan_type"]
    lines = [f"计划类型：{PLAN_TYPE_LABELS[plan_type]}（由程序按方向与监控周期的 55 根通道方向是否一致标注）。"]
    if facts.get("entry") is not None:
        lines.append(
            f"参考入场价：{float(facts['entry']):g}（触发K线收盘价；提醒送达可能晚于收盘，"
            "实际入场后按实际入场价重新计算止损）。"
        )
    if facts.get("stop") is not None:
        rule = "ATR 止损与观察区另一侧中较宽的一个" if plan_type != "trend" else "ATR 止损"
        lines.append(
            f"止损参考价：{float(facts['stop']):g}（{rule}；{facts['atr_source']}的 ATR 为 {float(facts['atr']):g}，"
            f"取 {ATR_STOP_MULTIPLE:g} 倍；距参考入场价 {float(facts['stop_distance_pct']):.2%}）。"
        )
        lines.append(
            f"建议名义仓位：不超过账户资金的 {float(facts['notional_ratio']):.1%}"
            f"（按单笔风险 {float(facts['risk_pct']):g}% 除以止损距离计算）。"
        )
    if plan_type == "trend":
        lines.append("失效条件：监控周期的收盘价越过止损参考价。建议持有时间：以周计算，用跟踪止损退出，不设固定止盈。")
        lines.append("需要说明：这类做法胜率约一半，收益集中在少数交易上，可能较长时间不赚钱。")
    else:
        lines.append("失效条件：监控周期的收盘价越过止损参考价。建议持有时间：以小时到天计算，由用户决定何时平仓。")
        lines.append(
            "需要说明：无法判断监控周期的通道方向。" if plan_type == "unlabeled"
            else "需要说明：历史回放没有显示出逆势做法有优势。"
        )
    return "\n".join(lines) + "\n以上数值由程序计算，是确定事实，直接引用，不要自行计算或改写。\n\n"


def build_plan_expired_notification(plan: dict[str, Any]) -> str:
    side = "做多" if plan["direction"] == "long" else "做空"
    return (
        f"【计划到期通知】\n计划 {plan['plan_id']}：{plan['symbol']} {side}，"
        f"入场区间 {plan['zone_low']:g} 到 {plan['zone_high']:g}，已到期，期间没有触发入场条件。"
    )


def build_order_notification(order: Any, plan: dict[str, Any], event_type: str) -> str:
    """模拟单成交和平仓的固定文字通知。"""
    side = "做多" if str(order.side).lower() == "long" else "做空"
    name = f"订单 {order.order_id}：{order.symbol} {side}"
    if event_type == "order_filled":
        exit_text = (
            "退出方式为跟踪止损，止损位随订单分析周期的 K 线收盘上移"
            if plan.get("exit_style") == "trailing_stop"
            else f"止盈价 {order.tp1:g}"
        )
        return f"【模拟单成交通知】\n{name} 已成交，成交价 {order.filled_price:g}。当前止损价 {order.stop_loss:g}；{exit_text}。"
    reason = ORDER_NOTICE_EVENTS[event_type]
    return (
        f"【模拟单{reason}通知】\n{name} 已平仓，平仓价 {order.closed_price:g}，"
        f"盈亏 {float(order.realized_pnl_pct):+.2f}%。"
    )


async def _send_fixed_notice(
    notice_sender: Callable[..., Any] | None,
    *,
    text: str,
    destination: dict[str, str] | None,
    message_id: str,
) -> tuple[bool, bool]:
    """返回 (是否送达, 失败后是否值得重试)。"""
    if notice_sender is None or destination is None:
        logger.error("后台通知无法发送 message_id=%s configured=%s", message_id, notice_sender is not None)
        return False, True
    try:
        result = await notice_sender(text=text, destination=destination, message_id=message_id)
    except Exception:
        logger.exception("后台通知发送失败 message_id=%s", message_id)
        return False, True
    if int(result.get("code", -1)) == 0:
        return True, True
    return False, bool(result.get("retryable", True))


async def deliver_order_notices(
    *,
    repository: Any,
    notice_sender: Callable[..., Any] | None,
) -> dict[str, int]:
    """发送模拟单全部待发送的成交和平仓通知。

    通知在订单状态流转时登记，这里发送成功后才清除；发送失败的通知保留到下一轮重试。
    """
    counts = {"sent": 0, "failed": 0}
    # 先读出全部待发送的通知再发送，发送消息期间不占用数据库事务。
    pending = [
        (
            bundle,
            [
                notice
                for notice in plan_of(bundle.idea)["pending_notices"]
                if notice.get("event_type") in ORDER_NOTICE_EVENTS
            ],
        )
        for bundle in repository.list_orders_with_pending_notices()
    ]
    for bundle, notices in pending:
        order_id = bundle.order.order_id
        destination = plan_of(bundle.idea).get("destination")
        while notices and destination is not None:
            notice = notices[0]
            event_type = notice["event_type"]
            sent, retryable = await _send_fixed_notice(
                notice_sender,
                text=build_order_notification(bundle.order, plan_of(bundle.idea), event_type),
                destination=destination,
                message_id=f"{order_id}_{event_type}_{notice['attempt']}",
            )
            if not sent:
                counts["failed"] += 1
                if retryable:
                    notice["attempt"] = int(notice.get("attempt") or 1) + 1
                    break
                # 飞书拒绝了这条通知，重试也不会成功：记日志后放弃它。
                logger.error("后台通知被放弃 message_id=%s", f"{order_id}_{event_type}_{notice['attempt']}")
            notices.pop(0)
            counts["sent"] += int(sent)
        # 建立时没有记录会话的订单不发送通知，直接清除。
        if destination is None:
            notices.clear()
        repository.update_order_plan(order_id=order_id, pending_notices=notices)
    return counts


def build_plan_monitor_event(plan: dict[str, Any], candle: dict[str, Any]) -> str:
    interval = str(plan.get("interval") or DEFAULT_MONITOR_INTERVAL)
    direction = "做空" if plan["direction"] == "short" else "做多"
    is_breakout = plan.get("monitor", {}).get("condition") == "zone_breakout"
    threshold = plan["zone_low"] if plan["direction"] == "short" else plan["zone_high"]
    comparison = "下方" if plan["direction"] == "short" else "上方"
    candle_time = _parse_time(candle.get("time"))
    close_time = (candle_time + INTERVAL_PERIODS[interval]).astimezone(ZoneInfo("Asia/Shanghai"))
    bar_time = close_time.strftime("%Y-%m-%d %H:%M CST")
    if is_breakout:
        previous_close = candle.get("previous_close")
        verb = "下破" if plan["direction"] == "short" else "上破"
        boundary = "下沿" if plan["direction"] == "short" else "上沿"
        condition_text = (
            f"前一根收盘 {float(previous_close):g}，本根收盘 {float(candle['close']):g} 并"
            f"{verb}观察区{boundary} {threshold:g}。"
            if previous_close is not None
            else f"本根收盘 {float(candle['close']):g} 并{verb}观察区{boundary} {threshold:g}。"
        )
    else:
        extreme_text = f"（到达后{'最高' if plan['direction'] == 'short' else '最低'}价 {float(candle['extreme']):g}）"
        if candle["rule"] == "retracement":
            condition_text = (
                f"价格已到达观察区{extreme_text}，本次确认K线收盘 {float(candle['close']):g}，"
                f"自该极值回撤 {float(candle['retreat']):g} 点（{float(candle['retreat_pct']):.2f}%），"
                f"达到回撤阈值 {float(candle['reversal_threshold']):g} 点。"
            )
        else:
            condition_text = (
                f"价格已到达观察区{extreme_text}，本次确认K线收盘 {float(candle['close']):g}，"
                f"回到 {threshold:g}{comparison}。"
            )
    monitor = plan.get("monitor", {})
    trigger_rule = _trigger_rule(
        direction=plan["direction"],
        condition=str(monitor.get("condition") or "zone_reclaim"),
        interval=interval,
        zone_low=plan["zone_low"],
        zone_high=plan["zone_high"],
        reversal_atr=float(monitor.get("reversal_atr") or DEFAULT_REVERSAL_ATR),
        reversal_threshold=candle.get("reversal_threshold"),
    )
    beyond_note = (
        "注意：触发前价格曾有K线收盘越过观察区远端，属于“冲过目标位再回落”的走势；"
        "历史回放显示这类入场结果较差，是否参与由用户决定。\n"
        if candle.get("closed_beyond_zone") else ""
    )
    return (
        "【后台计划监控事件，非用户原话】\n"
        f"计划编号：{plan['plan_id']}\n"
        f"本计划触发规则：{trigger_rule}\n"
        f"程序已确认：{plan['symbol']} {direction}观察规则触发。"
        f"{condition_text}观察区 {plan['zone_low']:g}–{plan['zone_high']:g}，"
        f"该根最高 {float(candle['high']):g}、最低 {float(candle['low']):g}、"
        f"收盘 {float(candle['close']):g}，K线收盘时间 {bar_time}。"
        f"行情来源：{candle.get('source') or '行情数据接口'}。\n"
        + beyond_note + "\n"
        + _trigger_facts_text(plan.get("monitor", {}).get("trigger_facts"))
        + "请结合本会话此前的计划和行情语境，判断它现在是否仍值得关注，并向用户解释。"
        "无论结论如何，都要报告程序已检测到的条件和价格事实；不要否认或改写触发事实，"
        "不要声称用户已成交、"
        "不要替用户开单，也不要因这条后台事件自行创建或修改监控计划。"
    )


async def _deliver_pending_notice(
    plan: dict[str, Any],
    *,
    notifier: Callable[..., Any] | None,
    counts: dict[str, int],
) -> None:
    monitor = plan["monitor"]
    try:
        if notifier is None:
            raise RuntimeError("计划提醒没有配置会话通知处理器")
        await notifier(plan, monitor["trigger_candle"])
    except Exception:
        monitor["notification_attempt"] = int(monitor.get("notification_attempt") or 1) + 1
        _save_monitor(plan)
        raise

    monitor["status"] = "triggered"
    if _save_monitor(
        plan,
        status="triggered",
        event_type="plan_monitor_triggered",
        payload=monitor["trigger_candle"],
    ):
        counts["triggered"] += 1


async def run_plan_monitor_cycle(
    *, now: datetime | None = None,
    market_fetcher: Callable[..., dict[str, Any]] = fetch_market_data,
    notifier: Callable[..., Any] | None = None,
    notice_sender: Callable[..., Any] | None = None,
) -> dict[str, int]:
    """Check persisted monitors once without holding a DB connection over network I/O."""
    current = (now or _now_utc()).astimezone(timezone.utc)
    session = get_session()
    try:
        plans = [
            _snapshot_plan(idea)
            for idea in session.query(JournalIdea).filter(
                JournalIdea.state == "watch",
                JournalIdea.setup_type == "plan_monitor",
            ).all()
            if _monitor_data(idea).get("status") in {"active", "notice_pending"}
        ]
    finally:
        session.close()

    counts = {"checked": 0, "triggered": 0, "expired": 0, "failed": 0}
    market_cache: dict[tuple[str, str], dict[str, Any]] = {}
    for plan in plans:
        counts["checked"] += 1
        monitor = plan["monitor"]
        try:
            if monitor.get("status") == "notice_pending":
                valid_until = plan["valid_until"]
                if valid_until is not None:
                    valid_until = _as_utc(valid_until)
                    if valid_until <= current:
                        monitor["status"] = "expired"
                        if _save_monitor(plan, status="expired", event_type="plan_monitor_expired"):
                            counts["expired"] += 1
                        continue
                await _deliver_pending_notice(plan, notifier=notifier, counts=counts)
                continue

            valid_until = plan["valid_until"]
            if valid_until is not None:
                valid_until = _as_utc(valid_until)
                if valid_until <= current:
                    # 一直没有触发的计划到期时先通知，通知送达后才标记为过期；发送失败且值得重试时留到下一轮。
                    attempt = int(monitor.get("expiry_notice_attempt") or 1)
                    delivered, retryable = await _send_fixed_notice(
                        notice_sender,
                        text=build_plan_expired_notification(plan),
                        destination=monitor.get("destination"),
                        message_id=f"{plan['plan_id']}_expired_{attempt}",
                    )
                    if not delivered and retryable and monitor.get("destination"):
                        monitor["expiry_notice_attempt"] = attempt + 1
                        _save_monitor(plan)
                        counts["failed"] += 1
                        continue
                    monitor["status"] = "expired"
                    if _save_monitor(plan, status="expired", event_type="plan_monitor_expired"):
                        counts["expired"] += 1
                    continue

            interval = plan["interval"]
            cache_key = (plan["symbol"], interval)
            payload = market_cache.get(cache_key)
            if payload is None:
                payload = market_fetcher(symbol=plan["symbol"], interval=interval)
                market_cache[cache_key] = payload
            if payload.get("status") != "success":
                logger.warning("计划行情读取失败 plan_id=%s payload=%s", plan["plan_id"], payload)
                counts["failed"] += 1
                continue

            created_at = plan["created_at"]
            created_at = _as_utc(created_at)
            candles = [c for c in _closed_candles(payload, current, interval) if c["_start"] >= created_at]
            if valid_until is not None:
                duration = INTERVAL_PERIODS[interval]
                candles = [c for c in candles if c["_start"] + duration <= valid_until]
            previous_bar = str(monitor.get("last_entry_bar") or "")
            fresh = [c for c in candles if c["_start"].isoformat() > previous_bar]
            if not fresh:
                continue

            all_candles = _closed_candles(payload, current, interval)
            first_index = next((i for i, c in enumerate(all_candles) if c["_start"] == fresh[0]["_start"]), 0)
            previous_close = float(all_candles[first_index - 1]["close"]) if first_index else None
            condition = str(monitor.get("condition") or "zone_reclaim")
            if condition == "zone_breakout":
                result = evaluate_zone_breakout(
                    direction=plan["direction"],
                    zone_low=plan["zone_low"],
                    zone_high=plan["zone_high"],
                    previous_close=previous_close,
                    candles=fresh,
                )
            else:
                # 回撤阈值按评估时监控周期已收盘 K 线（含触发 K 线）的末端 ATR 计算，补评估多根 K 线时共用同一个 ATR；
                # 取不到 ATR 时为 0，只按收盘条件触发。
                atr = wilder_atr(all_candles)
                threshold = float(monitor.get("reversal_atr") or DEFAULT_REVERSAL_ATR) * atr if atr else 0.0
                result = evaluate_zone_reclaim(
                    direction=plan["direction"],
                    zone_low=plan["zone_low"],
                    zone_high=plan["zone_high"],
                    already_touched=bool(monitor.get("zone_touched")),
                    extreme=_optional_float(monitor.get("zone_extreme")),
                    threshold=threshold,
                    candles=fresh,
                    closed_beyond_zone=bool(monitor.get("closed_beyond_zone")),
                )
                monitor["zone_touched"] = result["zone_touched"]
                monitor["zone_extreme"] = result["extreme"]
                monitor["closed_beyond_zone"] = result["closed_beyond_zone"]
            monitor["last_entry_bar"] = fresh[-1]["_start"].isoformat()
            if result["triggered"]:
                candle = result["candle"]
                monitor["status"] = "notice_pending"
                monitor["notification_attempt"] = 1
                trigger_candle = {
                    "time": candle["_start"].isoformat(),
                    "high": float(candle["high"]),
                    "low": float(candle["low"]),
                    "close": float(candle["close"]),
                    "source": "Gate.io现货K线" if payload.get("market") == "crypto" else "AKShare K线",
                }
                if condition == "zone_breakout":
                    if result["previous_close"] is not None:
                        trigger_candle["previous_close"] = result["previous_close"]
                else:
                    # 提醒文本引用的触发事实：触发规则、到达后极值、回撤幅度、阈值和是否曾收盘越过区间远端。
                    trigger_candle.update({
                        key: result[key]
                        for key in ("rule", "extreme", "retreat", "closed_beyond_zone")
                    } | {"reversal_threshold": threshold})
                    if result["rule"] == "retracement" and result["extreme"]:
                        trigger_candle["retreat_pct"] = result["retreat"] / result["extreme"] * 100
                monitor["trigger_candle"] = trigger_candle
                try:
                    monitor["trigger_facts"] = build_trigger_facts(
                        plan, close=candle["close"], monitor_candles=all_candles,
                    )
                except Exception:
                    logger.exception("计算触发执行参考失败 plan_id=%s", plan["plan_id"])
                    monitor["trigger_facts"] = {}
                if not _save_monitor(plan, status="notice_pending"):
                    continue
                await _deliver_pending_notice(plan, notifier=notifier, counts=counts)
            else:
                _save_monitor(plan)
        except Exception:
            logger.exception("计划跟踪失败 plan_id=%s", plan["plan_id"])
            counts["failed"] += 1
    return counts


async def run_plan_tracker(*, notifier: Callable[..., Any], notice_sender: Callable[..., Any] | None = None) -> None:
    """后台轮询：计划提醒、跟踪止损、模拟单价格事件和成交平仓通知。

    notifier 把入场提醒送入原会话由模型组织回复；notice_sender 直接发送固定文字的通知。
    """
    logger.info("计划跟踪任务已启动，轮询周期=%s 秒", POLL_SECONDS)
    while True:
        try:
            plan_counts = await run_plan_monitor_cycle(notifier=notifier, notice_sender=notice_sender)
            from domain.trading.paper_trading_service import PaperTradingService

            service = PaperTradingService()
            try:
                order_counts = service.track_active_orders(all_sessions=True)
                # 价格事件处理完之后才上移跟踪止损，这样用的是最新的成交价。
                trailing_counts = service.update_trailing_stops()
                notice_counts = await deliver_order_notices(
                    repository=service.repository,
                    notice_sender=notice_sender,
                )
            finally:
                service.close()
            logger.info(
                "计划/模拟订单轮询完成 plans=%s orders=%s trailing=%s notices=%s",
                plan_counts, order_counts, trailing_counts, notice_counts,
            )
        except Exception:
            logger.exception("计划/模拟订单轮询失败")
        await asyncio.sleep(max(1, POLL_SECONDS - int(time.time()) % POLL_SECONDS))
