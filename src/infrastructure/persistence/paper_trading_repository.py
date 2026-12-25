from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import uuid
from typing import Any, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from infrastructure.persistence.analysis_snapshot_repository import normalize_snapshot_symbol
from domain.trading.types import ORDER_NOTICE_EVENTS, OrderTransition

from .db import get_session
from .models import JournalEvent, JournalIdea, PaperOrder


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _clean_text(value: Any) -> str:
    return str(value or "").strip()


def _clean_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_datetime(value: Any) -> datetime | None:
    text = _clean_text(value)
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def plan_of(idea: JournalIdea) -> dict[str, Any]:
    """订单记录里由程序维护的部分：类型、初始止损价、退出方式、通知状态等。"""
    return dict((idea.meta_json or {}).get("plan") or {})


@dataclass(frozen=True)
class CreateTrackedOrderCommand:
    session_id: str
    symbol: str
    direction: str
    entry_price: float
    stop_loss: float
    take_profit: float
    position_size: float | None = None
    request_id: str = ""
    source_snapshot_id: str = ""
    interval: str = "manual"
    order_type: str = "pullback_limit"
    position_state: str = "pending"
    setup_type: str = "manual"
    market: str = ""
    provider: str = "marketassagent"
    strategy_reason: str = ""
    valid_until: str = ""
    trigger_price: float | None = None
    limit_price: float | None = None
    entry_zone_low: float | None = None
    entry_zone_high: float | None = None
    tp2: float | None = None
    final_target: float | None = None
    timeout_bars: int | None = None
    meta: dict[str, Any] | None = None
    simulation_rule: dict[str, Any] | None = None
    # 由代码标注的类型、该周期的通道方向、初始止损价、退出方式等，随订单保存，不随模拟规则字段被覆盖。
    plan: dict[str, Any] | None = None


@dataclass(frozen=True)
class TrackedOrderBundle:
    idea: JournalIdea
    order: PaperOrder
    created: bool


class PaperTradingRepository:
    def __init__(self, session: Optional[Session] = None):
        self.session = session or get_session()
        self._owns_session = session is None

    def close(self) -> None:
        if self._owns_session:
            self.session.close()

    def get_bundle_by_idea_id(self, idea_id: str) -> TrackedOrderBundle | None:
        clean_idea_id = _clean_text(idea_id)
        if not clean_idea_id:
            return None
        idea = self.session.query(JournalIdea).filter(JournalIdea.idea_id == clean_idea_id).first()
        if idea is None:
            return None
        order = (
            self.session.query(PaperOrder)
            .filter(PaperOrder.idea_id == clean_idea_id)
            .order_by(PaperOrder.created_at.desc(), PaperOrder.id.desc())
            .first()
        )
        if order is None:
            return None
        return TrackedOrderBundle(idea=idea, order=order, created=False)

    def get_order_bundle(self, *, order_id: str) -> TrackedOrderBundle | None:
        clean_order_id = _clean_text(order_id)
        if not clean_order_id:
            return None
        order = self.session.query(PaperOrder).filter(PaperOrder.order_id == clean_order_id).first()
        if order is None:
            return None
        idea = self.session.query(JournalIdea).filter(JournalIdea.idea_id == order.idea_id).first()
        if idea is None:
            return None
        return TrackedOrderBundle(idea=idea, order=order, created=False)

    def _get_bundle_by_request(
        self,
        *,
        session_id: str,
        request_id: str,
        symbol_key: str,
        interval: str,
        setup_type: str,
    ) -> TrackedOrderBundle | None:
        if not request_id:
            return None
        idea = (
            self.session.query(JournalIdea)
            .filter(
                JournalIdea.session_id == session_id,
                JournalIdea.source_request_id == request_id,
                JournalIdea.symbol_key == symbol_key,
                JournalIdea.interval == interval,
                JournalIdea.setup_type == setup_type,
            )
            .order_by(JournalIdea.id.desc())
            .first()
        )
        return self.get_bundle_by_idea_id(idea.idea_id) if idea is not None else None

    def create_tracked_order(self, command: CreateTrackedOrderCommand) -> TrackedOrderBundle:
        clean_session = _clean_text(command.session_id) or "default"
        clean_symbol = _clean_text(command.symbol).upper()
        symbol_key = normalize_snapshot_symbol(clean_symbol)
        clean_direction = _clean_text(command.direction).lower()
        clean_interval = _clean_text(command.interval) or "manual"
        clean_request = _clean_text(command.request_id)
        idea_setup_type = _clean_text(command.setup_type) or "manual"
        requested_order_type = _clean_text(command.order_type) or "pullback_limit"
        clean_order_type = (
            "pullback_limit"
            if requested_order_type == "breakout_stop"
            else requested_order_type
        )
        clean_position_state = _clean_text(command.position_state).lower() or "pending"
        if clean_direction not in {"long", "short"}:
            raise ValueError("direction 仅支持 long / short")
        if clean_order_type not in {"pullback_limit", "zone_reclaim_close"}:
            raise ValueError("order_type 非法")
        if clean_position_state not in {"pending", "open"}:
            raise ValueError("position_state 仅支持 pending / open")

        entry_price = _clean_float(command.entry_price)
        stop_loss = _clean_float(command.stop_loss)
        take_profit = _clean_float(command.take_profit)
        position_size = _clean_float(command.position_size)
        trailing_stop = str((command.plan or {}).get("exit_style") or "") == "trailing_stop"
        if entry_price is None or stop_loss is None or (take_profit is None and not trailing_stop):
            raise ValueError("entry_price / stop_loss / take_profit 必须是有效数字")
        if position_size is not None and position_size <= 0:
            raise ValueError("position_size 必须大于 0")

        existing = self._get_bundle_by_request(
            session_id=clean_session,
            request_id=clean_request,
            symbol_key=symbol_key,
            interval=clean_interval,
            setup_type=idea_setup_type,
        )
        if existing is not None:
            return existing

        now = _utc_now()
        valid_until = _parse_datetime(command.valid_until)
        trigger_price = _clean_float(command.trigger_price)
        limit_price = _clean_float(command.limit_price)
        entry_zone_low = _clean_float(command.entry_zone_low)
        entry_zone_high = _clean_float(command.entry_zone_high)
        if entry_zone_low is None:
            entry_zone_low = entry_price
        if entry_zone_high is None:
            entry_zone_high = entry_price
        if limit_price is None and clean_order_type == "pullback_limit":
            limit_price = entry_price
        final_target = _clean_float(command.final_target)
        tp2 = _clean_float(command.tp2)
        idea_state = "open" if clean_position_state == "open" else "watch"
        order_status = "filled" if clean_position_state == "open" else "pending_trigger"
        opened_at = now if clean_position_state == "open" else None
        filled_at = now if clean_position_state == "open" else None
        filled_price = entry_price if clean_position_state == "open" else None

        idea = JournalIdea(
            idea_id=f"pending_idea_{uuid.uuid4().hex}",
            session_id=clean_session,
            source_request_id=clean_request,
            source_snapshot_id=_clean_text(command.source_snapshot_id) or None,
            current_order_id=None,
            symbol=clean_symbol,
            symbol_key=symbol_key,
            market=_clean_text(command.market) or None,
            provider=_clean_text(command.provider) or "marketassagent",
            interval=clean_interval,
            side=clean_direction,
            setup_type=idea_setup_type,
            state=idea_state,
            entry_zone_low=entry_zone_low,
            entry_zone_high=entry_zone_high,
            stop_loss=stop_loss,
            tp1=take_profit,
            tp2=tp2,
            final_target=final_target if final_target is not None else take_profit,
            valid_until=valid_until,
            opened_at=opened_at,
            opened_price=filled_price,
            strategy_reason=_clean_text(command.strategy_reason) or None,
            meta_json={**dict(command.meta or {}), "plan": dict(command.plan or {})},
            created_at=now,
            updated_at=now,
        )
        try:
            self.session.add(idea)
            self.session.flush()

            idea_id = f"P{int(idea.id):05d}"
            idea.idea_id = idea_id
            order = PaperOrder(
                order_id=f"pending_order_{uuid.uuid4().hex}",
                idea_id=idea_id,
                symbol=clean_symbol,
                symbol_key=symbol_key,
                market=_clean_text(command.market) or None,
                provider=_clean_text(command.provider) or "marketassagent",
                interval=clean_interval,
                side=clean_direction,
                order_type=clean_order_type,
                status=order_status,
                entry_zone_low=entry_zone_low,
                entry_zone_high=entry_zone_high,
                position_size=position_size,
                trigger_price=trigger_price,
                limit_price=limit_price,
                stop_loss=stop_loss,
                tp1=take_profit,
                tp2=tp2,
                final_target=final_target if final_target is not None else take_profit,
                valid_until=valid_until,
                timeout_bars=command.timeout_bars,
                filled_at=filled_at,
                filled_price=filled_price,
                simulation_rule_json=dict(command.simulation_rule or {}),
                created_at=now,
                updated_at=now,
            )
            self.session.add(order)
            self.session.flush()

            order_id = f"T{int(order.id):05d}"
            order.order_id = order_id
            idea.current_order_id = order_id
            event = JournalEvent(
                idea_id=idea_id,
                order_id=order_id,
                session_id=clean_session,
                event_type="position_opened" if clean_position_state == "open" else "order_created",
                new_idea_state=idea_state,
                new_order_status=order_status,
                event_time=now,
                event_price=entry_price,
                request_id=clean_request,
                payload_json={
                    "symbol": clean_symbol,
                    "interval": clean_interval,
                    "entry_price": entry_price,
                    "stop_loss": stop_loss,
                    "take_profit": take_profit,
                    "position_size": position_size,
                    "position_state": clean_position_state,
                },
                created_at=now,
            )
            self.session.add(event)
            self.session.commit()
        except IntegrityError:
            self.session.rollback()
            existing = self._get_bundle_by_request(
                session_id=clean_session,
                request_id=clean_request,
                symbol_key=symbol_key,
                interval=clean_interval,
                setup_type=idea_setup_type,
            )
            if existing is None:
                raise
            return existing

        self.session.refresh(idea)
        self.session.refresh(order)
        return TrackedOrderBundle(idea=idea, order=order, created=True)

    def apply_transition(
        self,
        transition: OrderTransition,
        *,
        request_id: str = "",
        tracking_state: dict[str, Any] | None = None,
        commit: bool = True,
    ) -> TrackedOrderBundle:
        bundle = self.get_order_bundle(order_id=transition.order_id)
        if bundle is None:
            raise ValueError(f"order_id 不存在: {transition.order_id}")

        idea = bundle.idea
        order = bundle.order
        current_idea_state = _clean_text(idea.state)
        current_order_status = _clean_text(order.status)

        expected_idea_state = _clean_text(transition.old_idea_state)
        expected_order_status = _clean_text(transition.old_order_status)
        if expected_idea_state and current_idea_state != expected_idea_state:
            raise ValueError(
                f"idea 状态不匹配: current={current_idea_state} expected={expected_idea_state}"
            )
        if expected_order_status and current_order_status != expected_order_status:
            raise ValueError(
                f"order 状态不匹配: current={current_order_status} expected={expected_order_status}"
            )

        event = JournalEvent(
            idea_id=transition.idea_id,
            order_id=transition.order_id,
            session_id=idea.session_id,
            event_type=transition.event_type,
            old_idea_state=current_idea_state or None,
            new_idea_state=_clean_text(transition.new_idea_state) or None,
            old_order_status=current_order_status or None,
            new_order_status=_clean_text(transition.new_order_status) or None,
            event_time=transition.event_time,
            event_price=transition.event_price,
            request_id=_clean_text(request_id) or _clean_text(transition.request_id),
            payload_json=dict(transition.payload or {}),
            created_at=_utc_now(),
        )

        if transition.new_idea_state:
            idea.state = transition.new_idea_state
        if transition.new_order_status:
            order.status = transition.new_order_status

        if transition.opened_at is not None:
            idea.opened_at = transition.opened_at
        if transition.opened_price is not None:
            idea.opened_price = transition.opened_price
        if transition.filled_at is not None:
            order.filled_at = transition.filled_at
        if transition.filled_price is not None:
            order.filled_price = transition.filled_price
        if transition.closed_at is not None:
            idea.closed_at = transition.closed_at
            order.closed_at = transition.closed_at
        if transition.closed_price is not None:
            idea.closed_price = transition.closed_price
            order.closed_price = transition.closed_price
        if transition.close_reason is not None:
            idea.close_reason = transition.close_reason
            order.close_reason = transition.close_reason
        if transition.realized_pnl_pct is not None:
            idea.pnl_pct = transition.realized_pnl_pct
            order.realized_pnl_pct = transition.realized_pnl_pct
        if tracking_state is not None:
            order.simulation_rule_json = dict(tracking_state)

        plan = plan_of(idea)
        if transition.event_type in ORDER_NOTICE_EVENTS and plan.get("destination"):
            # 在状态流转的同一事务里登记通知，后台轮询和会话内同步两条路径都不会漏掉。
            plan["pending_notices"] = [
                *plan.get("pending_notices", []),
                {"event_type": transition.event_type, "attempt": 1},
            ]
            idea.meta_json = {**(idea.meta_json or {}), "plan": plan}

        now = _utc_now()
        idea.updated_at = now
        order.updated_at = now

        self.session.add(event)
        if commit:
            try:
                self.session.commit()
            except IntegrityError:
                self.session.rollback()
        refreshed = self.get_order_bundle(order_id=transition.order_id)
        if refreshed is None:
            raise ValueError(f"状态流转后无法读取 order_id: {transition.order_id}")
        return refreshed

    def list_active_orders(
        self,
        *,
        session_id: str | None = None,
        symbol: str | None = None,
        interval: str | None = None,
        limit: int | None = None,
        release_transaction: bool = False,
        all_sessions: bool = False,
    ) -> list[TrackedOrderBundle]:
        clean_session = _clean_text(session_id)
        if not clean_session and not all_sessions:
            return []
        query = self.session.query(JournalIdea, PaperOrder).join(
            PaperOrder, PaperOrder.idea_id == JournalIdea.idea_id
        ).filter(PaperOrder.status.in_(("pending_trigger", "filled")))
        if clean_session:
            query = query.filter(JournalIdea.session_id == clean_session)
        clean_symbol = _clean_text(symbol)
        if clean_symbol:
            query = query.filter(JournalIdea.symbol_key == normalize_snapshot_symbol(clean_symbol))
        clean_interval = _clean_text(interval)
        if clean_interval:
            query = query.filter(JournalIdea.interval == clean_interval)

        query = query.order_by(JournalIdea.updated_at.desc(), JournalIdea.id.desc())
        if limit is not None:
            query = query.limit(max(1, int(limit)))
        rows = query.all()
        bundles = [TrackedOrderBundle(idea=idea, order=order, created=False) for idea, order in rows]
        if release_transaction:
            for bundle in bundles:
                self.session.expunge(bundle.idea)
                self.session.expunge(bundle.order)
            self.session.rollback()
        return bundles

    def set_order_tracking_state(self, *, order_id: str, state: dict[str, Any]) -> None:
        order = self.session.query(PaperOrder).filter(PaperOrder.order_id == _clean_text(order_id)).first()
        if order is None:
            raise ValueError(f"order_id 不存在: {order_id}")
        order.simulation_rule_json = dict(state)

    def commit_tracking_state(self, *, order_id: str, state: dict[str, Any], commit: bool = True) -> None:
        self.set_order_tracking_state(order_id=order_id, state=state)
        if commit:
            self.session.commit()

    def commit(self) -> None:
        self.session.commit()

    def rollback(self) -> None:
        self.session.rollback()

    def list_recent_events(
        self,
        *,
        session_id: str,
        limit: int = 20,
        symbol: str = "",
        interval: str = "",
    ) -> list[Any]:
        clean_session = _clean_text(session_id)
        if not clean_session:
            return []
        query = (
            self.session.query(
                PaperOrder.symbol.label("symbol"),
                JournalEvent.order_id.label("order_id"),
                JournalEvent.event_time.label("event_time"),
                JournalEvent.event_type.label("event_type"),
                JournalEvent.event_price.label("event_price"),
            )
            .join(PaperOrder, PaperOrder.order_id == JournalEvent.order_id)
            .filter(JournalEvent.session_id == clean_session)
        )
        symbol_key = normalize_snapshot_symbol(symbol)
        if symbol_key:
            query = query.filter(PaperOrder.symbol_key == symbol_key)
        clean_interval = _clean_text(interval)
        if clean_interval:
            query = query.filter(PaperOrder.interval == clean_interval)
        return query.order_by(JournalEvent.event_time.desc(), JournalEvent.id.desc()).limit(
            max(1, int(limit))
        ).all()

    def update_order_plan(self, *, order_id: str, stop_loss: float | None = None, **changes: Any) -> bool:
        """把 changes 合并进订单记录的 meta_json.plan；传入 stop_loss 时同时更新止损价。

        传入 stop_loss 而订单已不在持仓状态时不做任何修改并返回 False。
        """
        self.session.rollback()
        bundle = self.get_order_bundle(order_id=order_id)
        if bundle is None:
            return False
        if stop_loss is not None:
            if bundle.order.status != "filled":
                return False
            bundle.order.stop_loss = stop_loss
        bundle.idea.meta_json = {**(bundle.idea.meta_json or {}), "plan": {**plan_of(bundle.idea), **changes}}
        bundle.idea.updated_at = _utc_now()
        try:
            self.session.commit()
        except IntegrityError:
            self.session.rollback()
            raise
        return True

    def list_orders_with_pending_notices(self) -> list[TrackedOrderBundle]:
        """列出还有通知没发出去的订单；调用方发送消息期间不持有数据库事务。"""
        rows = (
            self.session.query(JournalIdea, PaperOrder)
            .join(PaperOrder, PaperOrder.idea_id == JournalIdea.idea_id)
            .filter(PaperOrder.status.in_(("pending_trigger", "filled", "closed")))
            .order_by(PaperOrder.id.asc())
            .all()
        )
        bundles = [
            TrackedOrderBundle(idea=idea, order=order, created=False)
            for idea, order in rows
            if plan_of(idea).get("pending_notices")
        ]
        for bundle in bundles:
            self.session.expunge(bundle.idea)
            self.session.expunge(bundle.order)
        self.session.rollback()
        return bundles

    def list_closed_orders(self, *, session_id: str, symbol: str = "", interval: str = "") -> list[Any]:
        """列出会话内全部已平仓订单，供按类型统计成绩；筛选范围与台账里的订单列表相同，不限制条数。"""
        clean_session = _clean_text(session_id)
        if not clean_session:
            return []
        symbol_key = normalize_snapshot_symbol(symbol)
        return (
            self.session.query(
                PaperOrder.order_id.label("order_id"),
                PaperOrder.side.label("direction"),
                PaperOrder.trigger_price.label("trigger_price"),
                PaperOrder.limit_price.label("limit_price"),
                PaperOrder.filled_price.label("filled_price"),
                PaperOrder.realized_pnl_pct.label("realized_pnl_pct"),
                JournalIdea.meta_json.label("meta_json"),
            )
            .join(JournalIdea, PaperOrder.idea_id == JournalIdea.idea_id)
            .filter(JournalIdea.session_id == clean_session, PaperOrder.status == "closed")
            .filter(PaperOrder.symbol_key == symbol_key if symbol_key else True)
            .filter(PaperOrder.interval == _clean_text(interval) if _clean_text(interval) else True)
            .order_by(PaperOrder.closed_at.asc(), PaperOrder.id.asc())
            .all()
        )

    def list_recent_orders(
        self,
        *,
        session_id: str,
        limit: int = 50,
        symbol: str = "",
        interval: str = "",
    ) -> list[Any]:
        clean_session = _clean_text(session_id)
        if not clean_session:
            return []
        query = (
            self.session.query(
                PaperOrder.order_id.label("order_id"),
                PaperOrder.symbol.label("symbol"),
                PaperOrder.interval.label("interval"),
                PaperOrder.side.label("direction"),
                JournalIdea.state.label("idea_state"),
                PaperOrder.status.label("order_status"),
                PaperOrder.trigger_price.label("trigger_price"),
                PaperOrder.limit_price.label("limit_price"),
                PaperOrder.entry_zone_high.label("entry_zone_high"),
                PaperOrder.stop_loss.label("stop_loss"),
                PaperOrder.tp1.label("take_profit"),
                PaperOrder.position_size.label("position_size"),
                PaperOrder.created_at.label("created_at"),
                PaperOrder.updated_at.label("updated_at"),
                PaperOrder.filled_at.label("filled_at"),
                PaperOrder.filled_price.label("filled_price"),
                PaperOrder.closed_at.label("closed_at"),
                PaperOrder.closed_price.label("closed_price"),
                PaperOrder.realized_pnl_pct.label("realized_pnl_pct"),
                PaperOrder.close_reason.label("close_reason"),
            )
            .join(PaperOrder, PaperOrder.idea_id == JournalIdea.idea_id)
            .filter(JournalIdea.session_id == clean_session)
        )
        symbol_key = normalize_snapshot_symbol(symbol)
        if symbol_key:
            query = query.filter(PaperOrder.symbol_key == symbol_key)
        clean_interval = _clean_text(interval)
        if clean_interval:
            query = query.filter(PaperOrder.interval == clean_interval)
        return query.order_by(JournalIdea.created_at.desc(), JournalIdea.id.desc()).limit(
            max(1, int(limit))
        ).all()
