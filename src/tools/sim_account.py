"""模拟交易工具 — 对接正式 paper trading 三表

工具列表:
- prepare_simulated_order: 解析并校验直接开单草稿，不写库
- simulate_open_position: 创建模拟跟踪单
- cancel_paper_order: 取消仍未触发的模拟订单（软取消）
- reconcile_paper_orders: 显式同步活跃模拟单状态
- get_journal_status: 查询当前模拟单状态
"""

from __future__ import annotations

import statistics
from typing import Any, Callable, Dict

from core.conversation_scope import ConversationScope
from domain.market.indicators import INTERVAL_PERIODS
from domain.trading.paper_trading_service import CRYPTO_MARKETS
from infrastructure.persistence.paper_trading_repository import (
    CreateTrackedOrderCommand,
    PaperTradingRepository,
    plan_of,
)
from tools.plan_tracking import PLAN_TYPE_LABELS, feishu_destination, label_by_interval


def _normalize_direction(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw in {"long", "buy"} or any(token in raw for token in ("做多", "开多", "多单", "看多")):
        return "long"
    if raw in {"short", "sell"} or any(token in raw for token in ("做空", "开空", "空单", "看空")):
        return "short"
    return raw


def _normalize_position_state(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw in {"open", "filled"} or any(token in raw for token in ("已开仓", "已成交", "持仓中", "已经进场")):
        return "open"
    if raw in {"pending", "watch", "planned"} or any(token in raw for token in ("挂单", "等待", "计划", "未开仓")):
        return "pending"
    return raw or "pending"


def _to_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _formal_symbol_key(value: Any) -> str:
    return "".join(char for char in str(value or "").strip().upper() if char.isalnum())


def _catalog_candidate_view(symbol: str, row: dict[str, Any] | None) -> dict[str, Any]:
    row = row or {}
    return {
        "symbol": str(row.get("symbol") or symbol).strip().upper(),
        "name": str(row.get("name") or "").strip(),
        "market": str(row.get("market") or "").strip().upper(),
    }


def _merge_symbol_candidates(*groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for group in groups:
        for item in group:
            symbol = str(item.get("symbol") or "").strip().upper()
            symbol_key = symbol.replace("_", "").replace("-", "")
            if not symbol or not symbol_key or symbol_key in seen:
                continue
            seen.add(symbol_key)
            out.append(item)
    return out


def _resolve_formal_order_symbol(asset_text: str) -> dict[str, Any]:
    """Resolve against market_config; conversation references are resolved by the LLM context."""
    from core.asset_catalog import get_asset_catalog

    raw = str(asset_text or "").strip()
    if not raw:
        return {"status": "clarify", "message": "缺少标的，请补充要跟踪的交易品种。"}

    catalog = get_asset_catalog()

    direct = catalog.get(raw.upper())
    if direct:
        symbol = str(direct.get("symbol") or raw).strip().upper()
        return {
            "status": "exact_match",
            "asset_text": raw,
            "symbol": symbol,
            "market": str(direct.get("market") or "").strip().upper(),
            "candidate": _catalog_candidate_view(symbol, direct),
            "source": "market_config",
        }

    raw_symbol_key = _formal_symbol_key(raw)
    formal_matches = [
        row
        for symbol, row in catalog.by_symbol.items()
        if raw_symbol_key and _formal_symbol_key(symbol) == raw_symbol_key
    ]
    if len(formal_matches) == 1:
        direct = formal_matches[0]
        symbol = str(direct.get("symbol") or raw).strip().upper()
        return {
            "status": "exact_match",
            "asset_text": raw,
            "symbol": symbol,
            "market": str(direct.get("market") or "").strip().upper(),
            "candidate": _catalog_candidate_view(symbol, direct),
            "source": "market_config_normalized",
        }

    hits = catalog.resolve_symbols_from_text(raw, min_score=80)
    catalog_candidates = [_catalog_candidate_view(symbol, catalog.get(symbol)) for symbol in hits[:5]]
    candidates = _merge_symbol_candidates(catalog_candidates)

    if candidates:
        only_one = len(candidates) == 1
        return {
            "status": "confirm_required",
            "asset_text": raw,
            "symbol": candidates[0]["symbol"] if only_one else "",
            "market": str(candidates[0].get("market") or "").strip().upper() if only_one else "",
            "candidates": candidates[:5],
            "message": (
                f"已找到候选正式代码 {candidates[0]['symbol']}，请先让用户明确确认这个代码后再入库。"
                if only_one
                else "标的存在多个候选，请先让用户明确确认正式代码后再入库。"
            ),
        }
    return {
        "status": "blocked",
        "asset_text": raw,
        "message": f"未在 market_config 中找到“{raw}”的正式代码，当前不能入库此单。",
    }


def _unresolved_order(asset_text: str, resolution: dict[str, Any]) -> dict[str, Any]:
    """标的不唯一或不是正式代码时，返回需要用户确认的结果。"""
    return {
        "status": str(resolution.get("status") or "confirm_required"),
        "asset_text": asset_text,
        "message": resolution.get("message") or "标的无法解析为正式代码",
        "candidates": resolution.get("candidates", []),
        "symbol": resolution.get("symbol"),
    }


def _order_interval(interval: Any, resolution: dict[str, Any]) -> str:
    """订单的分析周期：订单类型、初始止损和跟踪止损都用这个周期的同一套指标。

    没有指定或无法识别时，加密货币按 4h，其他市场按 1d。
    """
    value = str(interval or "").strip().lower()
    if value in INTERVAL_PERIODS:
        return value
    is_crypto = str(resolution.get("market") or "").lower() in CRYPTO_MARKETS
    return "4h" if is_crypto else "1d"


def _build_prepared_order(
    *,
    asset_text: str,
    direction: str,
    entry_price: Any,
    stop_loss: Any,
    take_profit: Any,
    position_size: Any,
    session_id: str,
    interval: str,
    request_id: str,
    source_snapshot_id: str,
    position_state: str,
    valid_until: str,
    strategy_reason: str,
    exit_style: str | None = None,
) -> dict[str, Any]:
    """校验一份已经解析出正式代码的订单；exit_style 未指定时按固定止盈校验。"""
    trailing_stop = exit_style == "trailing_stop"
    resolution = _resolve_formal_order_symbol(asset_text)
    if resolution.get("status") != "exact_match":
        return _unresolved_order(asset_text, resolution)
    normalized_direction = _normalize_direction(direction)
    normalized_position_state = _normalize_position_state(position_state)
    entry = _to_float(entry_price)
    stop = _to_float(stop_loss)
    target = _to_float(take_profit)
    size = _to_float(position_size)
    missing = []
    if normalized_direction not in {"long", "short"}:
        missing.append("direction")
    if normalized_position_state not in {"pending", "open"}:
        missing.append("position_state")
    if entry is None:
        missing.append("entry_price")
    if stop is None:
        missing.append("stop_loss")
    if target is None and not trailing_stop:
        missing.append("take_profit")
    if missing:
        return {
            "status": "clarify",
            "asset_text": asset_text,
            "symbol": resolution.get("symbol"),
            "missing_fields": missing,
            "message": f"开单参数不完整，请补充：{', '.join(missing)}",
        }

    if size is not None and size <= 0:
        return {
            "status": "invalid",
            "asset_text": asset_text,
            "symbol": resolution.get("symbol"),
            "message": "position_size 必须大于 0。",
        }

    if trailing_stop and str(resolution.get("market") or "").lower() not in CRYPTO_MARKETS:
        return {
            "status": "invalid",
            "asset_text": asset_text,
            "symbol": resolution.get("symbol"),
            "message": "跟踪止损目前只支持 gate.io 现货的加密货币订单，请填写止盈并改用固定止盈。",
        }
    if target is not None and not (
        stop < entry < target if normalized_direction == "long" else target < entry < stop
    ):
        return {
            "status": "invalid",
            "asset_text": asset_text,
            "symbol": resolution.get("symbol"),
            "direction": normalized_direction,
            "message": (
                "多单价格关系应满足 stop_loss < entry_price < take_profit。"
                if normalized_direction == "long"
                else "空单价格关系应满足 take_profit < entry_price < stop_loss。"
            ),
        }

    interval_value = _order_interval(interval, resolution)
    simulate_args = {
        "session_id": session_id,
        "symbol": resolution["symbol"],
        "direction": normalized_direction,
        "entry_price": entry,
        "stop_loss": stop,
        "take_profit": target,
        "position_size": size,
        "interval": interval_value,
        "request_id": request_id,
        "source_snapshot_id": source_snapshot_id,
        "position_state": normalized_position_state,
        "valid_until": valid_until,
        "strategy_reason": strategy_reason,
        "exit_style": "trailing_stop" if trailing_stop else "fixed_target",
    }
    return {
        "status": "ready",
        "asset_text": asset_text,
        "symbol": resolution["symbol"],
        "market": resolution.get("market"),
        "direction": normalized_direction,
        "entry_price": entry,
        "stop_loss": stop,
        "take_profit": target,
        "position_size": size,
        "interval": interval_value,
        "position_state": normalized_position_state,
        "exit_style": simulate_args["exit_style"],
        "resolution": resolution,
        "simulate_args": simulate_args,
        "message": f"已解析为 {resolution['symbol']}，参数校验通过，可创建模拟跟踪单。",
    }


def prepare_simulated_order(
    asset_text: str,
    direction: str,
    entry_price: float,
    stop_loss: float,
    take_profit: float | None = None,
    position_size: float | None = None,
    session_id: str = "default",
    interval: str = "",
    request_id: str = "",
    source_snapshot_id: str = "",
    position_state: str = "pending",
    valid_until: str = "",
    strategy_reason: str = "",
    exit_style: str | None = None,
) -> Dict[str, Any]:
    """解析并校验直接开单草稿，不写库。

    本工具只返回 market_config + 最近分析上下文里的正式 symbol 候选。
    只有 asset_text 已经是正式 symbol 时，才会返回 ready。
    """
    return _build_prepared_order(
        asset_text=asset_text,
        direction=direction,
        entry_price=entry_price,
        stop_loss=stop_loss,
        take_profit=take_profit,
        position_size=position_size,
        session_id=session_id,
        interval=interval,
        request_id=request_id,
        source_snapshot_id=source_snapshot_id,
        position_state=position_state,
        valid_until=valid_until,
        strategy_reason=strategy_reason,
        exit_style=exit_style,
    )


def _order_stats(closed_orders: list[Any]) -> Dict[str, Dict[str, Any]]:
    """按类型统计已平仓订单：笔数、胜率、平均盈亏、平均 R 和中位 R。

    R = 盈亏百分比 ÷ 初始止损距离百分比；没有记录初始止损价的历史订单不计算 R。
    """
    rows: Dict[str, list[Dict[str, float]]] = {plan_type: [] for plan_type in PLAN_TYPE_LABELS}
    for order in closed_orders:
        if order.realized_pnl_pct is None:
            continue
        plan = plan_of(order)
        plan_type = str(plan.get("plan_type") or "")
        entry = order.filled_price or order.trigger_price or order.limit_price
        stop_distance_pct = (
            abs(float(entry) - float(plan["initial_stop"])) / float(entry) * 100.0
            if entry and _to_float(plan.get("initial_stop"))
            else 0.0
        )
        rows[plan_type if plan_type in rows else "unlabeled"].append(
            {
                "pnl_pct": float(order.realized_pnl_pct),
                "r": float(order.realized_pnl_pct) / stop_distance_pct if stop_distance_pct else None,
            }
        )

    stats: Dict[str, Dict[str, Any]] = {}
    for plan_type, items in rows.items():
        pnl = [item["pnl_pct"] for item in items]
        r_values = sorted(item["r"] for item in items if item["r"] is not None)
        stats[plan_type] = {
            "label": PLAN_TYPE_LABELS[plan_type],
            "count": len(items),
            "win_rate_pct": round(sum(1 for value in pnl if value > 0) / len(pnl) * 100.0, 1) if pnl else None,
            "avg_pnl_pct": round(sum(pnl) / len(pnl), 4) if pnl else None,
            "avg_r": round(sum(r_values) / len(r_values), 2) if r_values else None,
            "median_r": round(statistics.median(r_values), 2) if r_values else None,
        }
    return stats


def simulate_open_position(
    symbol: str,
    direction: str,
    entry_price: float,
    stop_loss: float,
    take_profit: float | None = None,
    position_size: float | None = None,
    session_id: str = "default",
    interval: str = "",
    request_id: str = "",
    source_snapshot_id: str = "",
    position_state: str = "pending",
    valid_until: str = "",
    strategy_reason: str = "",
    market_fetcher: Callable[..., Dict[str, Any]] | None = None,
    exit_style: str | None = None,
    scope: ConversationScope | None = None,
) -> Dict[str, Any]:
    """创建模拟跟踪单（正式写入 journal_ideas / paper_orders / journal_events）

    Args:
        symbol: 标的代码
        direction: 方向 (long/short)
        interval: 下单时的分析周期；订单类型按该周期 55 根通道方向标注，跟踪止损也按该周期计算；不传时加密货币按 4h、其他市场按 1d
        entry_price: 入场价格
        stop_loss: 止损价格
        take_profit: 止盈价格；使用跟踪止损时可以不填
        position_size: 仓位数量；例如 ETH 的 0.2，未提供时不记录
        session_id: 会话标识
        position_state: pending 表示等待入场/挂单，open 表示已经开仓/已成交
        market_fetcher: 取 K 线的函数，用于按代码标注订单类型
        exit_style: 退出方式，trailing_stop 或 fixed_target；未指定时按类型、止盈和市场决定，见返回结果
        scope: 下单时所在的会话，成交和平仓通知发回这个会话

    Returns:
        包含 idea_id / order_id、订单类型和退出方式的字典
    """
    try:
        resolution = _resolve_formal_order_symbol(symbol)
        if resolution.get("status") != "exact_match":
            return {**_unresolved_order(symbol, resolution), "idea_id": None, "order_id": None, "created": False}

        # 订单类型由程序按订单分析周期的 55 根通道方向标注。计划提醒与模拟单互不关联，订单不保存计划编号。
        is_crypto = str(resolution.get("market") or "").lower() in CRYPTO_MARKETS
        analysis_interval = _order_interval(interval, resolution)
        label = label_by_interval(_normalize_direction(direction), symbol, analysis_interval, market_fetcher)
        plan_type = label["plan_type"]
        if exit_style is None:
            # 没有填止盈的顺势加密货币订单用跟踪止损；填了止盈的订单和其他订单按给定的止盈价退出。
            exit_style = (
                "trailing_stop"
                if plan_type == "trend" and is_crypto and _to_float(take_profit) is None
                else "fixed_target"
            )
        prepared = _build_prepared_order(
            asset_text=symbol,
            direction=direction,
            entry_price=entry_price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            position_size=position_size,
            session_id=session_id,
            interval=interval,
            request_id=request_id,
            source_snapshot_id=source_snapshot_id,
            position_state=position_state,
            valid_until=valid_until,
            strategy_reason=strategy_reason,
            exit_style=exit_style,
        )
        if prepared.get("status") != "ready":
            return {**prepared, "idea_id": None, "order_id": None, "created": False}

        order = prepared["simulate_args"]
        repo = PaperTradingRepository()
        try:
            bundle = repo.create_tracked_order(CreateTrackedOrderCommand(
                session_id=order["session_id"],
                symbol=order["symbol"],
                direction=order["direction"],
                interval=order["interval"],
                request_id=order["request_id"],
                source_snapshot_id=order["source_snapshot_id"],
                position_state=order["position_state"],
                strategy_reason=order["strategy_reason"],
                valid_until=order["valid_until"],
                entry_price=order["entry_price"],
                stop_loss=order["stop_loss"],
                take_profit=order["take_profit"],
                position_size=order["position_size"],
                market=str(prepared.get("market") or ""),
                meta={"asset_text": symbol, "symbol_resolution": resolution},
                plan={
                    "plan_type": plan_type,
                    "trend_direction": label["trend_direction"],
                    "initial_stop": order["stop_loss"],
                    "exit_style": order["exit_style"],
                    # 建立时所在的会话，用于成交和平仓通知。
                    "destination": feishu_destination(scope),
                },
            ))
        finally:
            repo.close()

        # 重复请求返回的是已建立的订单，类型和退出方式以订单记录为准。
        saved = plan_of(bundle.idea)
        plan_type = saved["plan_type"]
        return {
            "status": "success",
            "idea_id": bundle.idea.idea_id,
            "order_id": bundle.order.order_id,
            "order_status": bundle.order.status,
            "idea_state": bundle.idea.state,
            "position_state": order["position_state"],
            "created": bundle.created,
            "symbol": bundle.order.symbol,
            "direction": bundle.order.side,
            "plan_type": plan_type,
            "plan_type_label": PLAN_TYPE_LABELS[plan_type],
            "exit_style": saved["exit_style"],
            "entry_price": order["entry_price"],
            "stop_loss": bundle.order.stop_loss,
            "take_profit": bundle.order.tp1,
            "position_size": bundle.order.position_size,
            "message": (
                f"已创建模拟跟踪单 {bundle.order.symbol} {bundle.order.side}，"
                f"状态 {bundle.order.status}，类型 {PLAN_TYPE_LABELS[plan_type]}，Order ID: {bundle.order.order_id}"
            ),
        }
    except Exception as e:
        # 即使数据库不可用也不让工具崩溃，返回 error dict
        return {
            "status": "error",
            "idea_id": None,
            "order_id": None,
            "symbol": symbol,
            "direction": direction,
            "message": f"创建模拟跟踪单失败（数据库不可用）: {e}",
        }


def reconcile_paper_orders(
    session_id: str = "default",
    symbol: str = "",
    interval: str = "",
) -> Dict[str, Any]:
    """显式同步活跃模拟单状态。

    第一阶段只处理 pending_trigger / filled 两类活跃单。
    """
    try:
        from domain.trading.paper_trading_service import PaperTradingService

        service = PaperTradingService()
        result = service.reconcile_orders(
            session_id=session_id,
            symbol=symbol or None,
            interval=interval or None,
        )
        service.close()
        return result
    except Exception as e:
        return {
            "status": "error",
            "session_id": session_id,
            "changed": 0,
            "unchanged": 0,
            "items": [],
            "message": f"同步模拟单状态失败（数据库或行情不可用）: {e}",
        }


def cancel_paper_order(
    order_id: str,
    session_id: str = "default",
    reason: str = "",
    request_id: str = "",
) -> Dict[str, Any]:
    """取消指定的 pending_trigger 模拟订单并保留历史记录。

    只接受精确 order_id；已成交持仓不能通过取消订单代替平仓。
    重复取消已取消订单会幂等返回成功，不会重复写取消事件。
    """
    try:
        from domain.trading.paper_trading_service import PaperTradingService

        service = PaperTradingService()
        try:
            return service.cancel_order(
                session_id=session_id,
                order_id=order_id,
                reason=reason,
                request_id=request_id,
            )
        finally:
            service.close()
    except Exception as e:
        return {
            "status": "error",
            "session_id": session_id,
            "order_id": order_id,
            "idempotent": False,
            "message": f"取消模拟订单失败: {e}",
        }


def get_journal_status(
    session_id: str = "default",
    symbol: str = "",
    interval: str = "",
) -> Dict[str, Any]:
    """查询当前模拟单状态（从正式三表读取）

    Args:
        session_id: 会话标识

    Returns:
        当前挂单、持仓、最近关闭和事件摘要
    """
    try:
        from infrastructure.persistence.paper_trading_repository import PaperTradingRepository

        repo = PaperTradingRepository()
        orders = repo.list_recent_orders(
            session_id=session_id,
            symbol=symbol,
            interval=interval,
            limit=50,
        )
        events = repo.list_recent_events(
            session_id=session_id,
            symbol=symbol,
            interval=interval,
            limit=20,
        )
        events.reverse()
        stats_by_plan_type = _order_stats(
            repo.list_closed_orders(session_id=session_id, symbol=symbol, interval=interval)
        )
        repo.close()

        pending_orders = []
        open_positions = []
        recent_closed = []
        for order in orders:
            item = {
                "order_id": order.order_id,
                "symbol": order.symbol,
                "interval": order.interval,
                "direction": order.direction,
                "idea_state": order.idea_state,
                "order_status": order.order_status,
                "entry_price": order.trigger_price or order.limit_price or order.entry_zone_high,
                "stop_loss": order.stop_loss,
                "take_profit": order.take_profit,
                "position_size": order.position_size,
                "created_at": order.created_at.isoformat() if order.created_at else None,
                "updated_at": order.updated_at.isoformat() if order.updated_at else None,
                "filled_at": order.filled_at.isoformat() if order.filled_at else None,
                "filled_price": order.filled_price,
                "closed_at": order.closed_at.isoformat() if order.closed_at else None,
                "closed_price": order.closed_price,
                "realized_pnl_pct": order.realized_pnl_pct,
            }
            if order.order_status == "pending_trigger":
                pending_orders.append(item)
            elif order.order_status == "filled":
                open_positions.append(item)
            else:
                item["close_reason"] = order.close_reason
                recent_closed.append(item)

        recent_events = [
            {
                "symbol": e.symbol,
                "event_type": e.event_type,
                "order_id": e.order_id,
                "event_time": e.event_time.isoformat() if e.event_time else None,
                "event_price": e.event_price,
            }
            for e in events
        ]
        return {
            "status": "success",
            "symbol": symbol,
            "interval": interval,
            "pending_orders": pending_orders,
            "open_positions": open_positions,
            "recent_closed": recent_closed[:10],
            "recent_events": recent_events,
            "stats_by_plan_type": stats_by_plan_type,
            "total_pending": len(pending_orders),
            "total_open": len(open_positions),
            "total_closed": len(recent_closed),
            "total_records": len(orders),
            "message": (
                f"当前有 {len(pending_orders)} 条待触发单，"
                f"{len(open_positions)} 条持仓单，"
                f"{len(recent_closed)} 条已关闭记录"
            ),
        }
    except Exception as e:
        return {
            "status": "error",
            "symbol": symbol,
            "interval": interval,
            "pending_orders": [],
            "open_positions": [],
            "recent_closed": [],
            "recent_events": [],
            "stats_by_plan_type": {},
            "total_open": 0,
            "total_pending": 0,
            "total_closed": 0,
            "total_records": 0,
            "message": f"查询模拟单状态失败（数据库不可用）: {e}",
        }
