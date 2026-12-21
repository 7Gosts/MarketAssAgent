from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


# 订单状态变化中需要通知用户的事件，以及它们在通知文字里的名称。
ORDER_NOTICE_EVENTS = {"order_filled": "成交", "order_closed_sl": "止损平仓", "order_closed_tp": "止盈平仓"}


@dataclass(frozen=True)
class OrderPriceEvent:
    time: datetime
    trade_id: str
    price: float


@dataclass(frozen=True)
class OrderTransition:
    idea_id: str
    order_id: str
    event_type: str
    old_idea_state: str | None
    new_idea_state: str | None
    old_order_status: str | None
    new_order_status: str | None
    event_time: datetime
    event_price: float | None = None
    request_id: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    opened_at: datetime | None = None
    opened_price: float | None = None
    filled_at: datetime | None = None
    filled_price: float | None = None
    closed_at: datetime | None = None
    closed_price: float | None = None
    close_reason: str | None = None
    realized_pnl_pct: float | None = None


@dataclass(frozen=True)
class ReconcileAction:
    changed: bool
    reason: str
    transition: OrderTransition | None = None
