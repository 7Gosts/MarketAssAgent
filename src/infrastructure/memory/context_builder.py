from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

from core.conversation_scope import ConversationScope
from core.message_protocol import Message, ToolCall, tool_message
from infrastructure.memory.event_store import (
    EventStoreError,
    InvariantViolation,
    LocalSessionEventStore,
    SessionEvent,
)


@dataclass(frozen=True)
class BuiltSessionContext:
    messages: list[Message]
    checkpoint_seq: int | None
    estimated_tokens: int


_TRIMMED_RESULT_NOTE = "较早轮次的工具结果，已省略明细；需要时重新调用该工具或 get_previous_analysis_snapshot。"
_JOURNAL_ORDER_FIELDS = (
    "order_id", "idea_state", "direction", "entry_price", "order_status", "close_reason", "realized_pnl_pct",
)


def compact_tool_result(tool_name: str, result: Any) -> Any:
    """压缩较早轮次的大体积工具结果，只保留后续对话仍会引用的事实；其他工具原样返回。"""
    if not isinstance(result, dict):
        return result
    try:
        out: dict[str, Any] = {key: result[key] for key in ("status", "message") if key in result}
        if tool_name == "analyze_market":
            items = []
            for item in result.get("items") or []:
                if not isinstance(item, dict):
                    items.append(item)
                    continue
                row = {key: item[key] for key in ("symbol", "interval", "status", "message") if key in item}
                analysis = item.get("analysis")
                if isinstance(analysis, dict):
                    zones = analysis.get("level_zones_v1") or {}
                    row["analysis"] = {
                        "current_price": analysis.get("current_price"),
                        "ma_alignment": analysis.get("ma_alignment"),
                        "ma_regime": analysis.get("ma_regime"),
                        "channel": analysis.get("channel"),
                        "level_zones_v1": {
                            role: [
                                {"low": zone.get("low"), "high": zone.get("high")}
                                for zone in zones.get(role) or []
                                if isinstance(zone, dict)
                            ]
                            for role in ("resistance_zones", "support_zones")
                        },
                    }
                items.append(row)
            out["items"] = items
        elif tool_name == "get_journal_status":
            for key in ("open_positions", "pending_orders", "recent_closed"):
                out[key] = [
                    {field: row[field] for field in _JOURNAL_ORDER_FIELDS if field in row}
                    for row in (result.get(key) or [])
                    if isinstance(row, dict)
                ]
            out["stats_by_plan_type"] = result.get("stats_by_plan_type")
        elif tool_name == "get_contract_sentiment":
            statistics = [row for row in (result.get("statistics") or []) if isinstance(row, dict)]
            out["errors"] = result.get("errors")
            out["funding_rate"] = (result.get("contract") or {}).get("funding_rate")
            out["latest_lsr_account"] = statistics[-1].get("lsr_account") if statistics else None
        else:
            return result
    except Exception:
        return result
    out["_note"] = _TRIMMED_RESULT_NOTE
    # 结果本身很小时，说明文字会让精简结果更大，此时保留原结果。
    if len(json.dumps(out, ensure_ascii=False, default=str)) >= len(json.dumps(result, ensure_ascii=False, default=str)):
        return result
    return out


class SessionContextBuilder:
    """Build model context from complete events on the explicitly active branch."""

    def __init__(self, store: LocalSessionEventStore) -> None:
        self.store = store

    def build(
        self,
        *,
        scope: ConversationScope,
        session_id: str,
        system_prompt: str,
        recent_turns: int | None = None,
        full_result_turns: int | None = None,
    ) -> BuiltSessionContext:
        events = self.store.read_branch(scope=scope, session_id=session_id)
        checkpoint = self._latest_checkpoint(events, scope=scope)
        visible_events = self._events_after_checkpoint(events, checkpoint)
        visible_events = self._filter_aborted_turns(visible_events)
        if recent_turns is not None:
            visible_events = self._last_turns(visible_events, max(1, int(recent_turns)))
        self._assert_complete_tool_protocol(visible_events)

        checkpoint_payload = self.store.resolve_event_payload(scope=scope, event=checkpoint) if checkpoint else {}
        summary = str(checkpoint_payload.get("summary") or "").strip()
        messages = self.render_messages(
            scope=scope,
            system_prompt=system_prompt,
            visible_events=visible_events,
            checkpoint_summary=summary,
            full_result_turns=None if full_result_turns is None else max(1, int(full_result_turns)),
        )

        return BuiltSessionContext(
            messages=messages,
            checkpoint_seq=checkpoint.seq if checkpoint else None,
            estimated_tokens=estimate_messages_tokens(messages),
        )

    def render_messages(
        self,
        *,
        scope: ConversationScope,
        system_prompt: str,
        visible_events: list[SessionEvent],
        checkpoint_summary: str = "",
        full_result_turns: int | None = None,
    ) -> list[Message]:
        """full_result_turns：最近多少个用户轮次保留完整工具结果；None 表示全部完整。"""
        self._assert_complete_tool_protocol(visible_events)
        compact_through_turn = self._compact_through_turn(visible_events, full_result_turns)
        turn_index = 0
        messages = [Message(role="system", content=str(system_prompt or "").strip())]
        if checkpoint_summary:
            messages.append(Message(
                role="system",
                content=(
                    "以下是较早对话的只读摘要，历史行情与订单状态不代表当前状态：\n"
                    + checkpoint_summary
                ),
            ))
        plans_by_operation = {
            str((event.payload or {}).get("operation_id") or ""): event
            for event in visible_events
            if event.event_type == "tool/call_planned"
        }
        reconciled_results = self._reconciled_results(visible_events)
        for event in visible_events:
            payload = self._event_payload(scope, event)
            if event.event_type == "user/message":
                turn_index += 1
                messages.append(Message(role="user", content=str(payload.get("text") or "")))
            elif event.event_type == "assistant/message":
                calls = tuple(
                    ToolCall(
                        id=str(item.get("id") or ""),
                        name=str(item.get("name") or ""),
                        arguments=dict(item.get("arguments") or {}),
                    )
                    for item in payload.get("tool_calls") or []
                    if isinstance(item, dict)
                )
                messages.append(
                    Message(
                        role="assistant",
                        content=str(payload.get("content") or ""),
                        tool_calls=calls,
                    )
                )
            elif event.event_type == "assistant/local_message":
                messages.append(Message(
                    role="assistant",
                    content=str(payload.get("content") or ""),
                ))
            elif event.event_type == "tool/result":
                operation_id = str(payload.get("operation_id") or "")
                plan = plans_by_operation.get(operation_id)
                if plan is None:
                    raise InvariantViolation("tool result has no reachable plan")
                plan_payload = plan.payload or {}
                result_payload = reconciled_results.get(event.seq, payload)
                result = result_payload.get("result")
                if turn_index <= compact_through_turn:
                    result = compact_tool_result(str(plan_payload.get("tool_name") or ""), result)
                messages.append(
                    tool_message(
                        tool_call_id=str(plan_payload.get("provider_tool_call_id") or ""),
                        name=str(plan_payload.get("tool_name") or ""),
                        result=result,
                    )
                )

        return messages

    @staticmethod
    def _compact_through_turn(events: list[SessionEvent], full_result_turns: int | None) -> int:
        """返回需要精简工具结果的轮次序号上限（轮次从 1 起，0 表示不精简）。"""
        if full_result_turns is None:
            return 0
        total_turns = sum(1 for event in events if event.event_type == "user/message")
        return max(0, total_turns - max(0, int(full_result_turns)))

    def _event_payload(self, scope: ConversationScope, event: SessionEvent) -> dict[str, Any]:
        if event.payload_blob_ref and event.event_type in {"user/message", "assistant/message"}:
            return self.store.resolve_event_payload(scope=scope, event=event)
        return event.payload or {}

    def _latest_checkpoint(self, events: list[SessionEvent], *, scope: ConversationScope) -> SessionEvent | None:
        for event in reversed(events):
            if event.event_type != "context/compaction":
                continue
            payload = self.store.resolve_event_payload(scope=scope, event=event)
            if not payload.get("raw_content_unavailable") and str(payload.get("summary") or "").strip():
                return event
        return None

    @staticmethod
    def _events_after_checkpoint(
        events: list[SessionEvent],
        checkpoint: SessionEvent | None,
    ) -> list[SessionEvent]:
        if checkpoint is None:
            return events
        first_kept = (checkpoint.payload or {}).get("first_kept_seq")
        for index, event in enumerate(events):
            if event.seq == first_kept:
                return events[index:]
        raise InvariantViolation("checkpoint first_kept_seq is not reachable")

    @staticmethod
    def _last_turns(events: list[SessionEvent], limit: int) -> list[SessionEvent]:
        prefix: list[SessionEvent] = []
        turns: list[list[SessionEvent]] = []
        current: list[SessionEvent] | None = None
        for event in events:
            if event.event_type == "user/message":
                if current is not None:
                    turns.append(current)
                current = [event]
            elif current is None:
                prefix.append(event)
            else:
                current.append(event)
        if current is not None:
            turns.append(current)
        return [*prefix, *(event for turn in turns[-limit:] for event in turn)]

    @staticmethod
    def _filter_aborted_turns(events: list[SessionEvent]) -> list[SessionEvent]:
        aborted_user_seqs = {
            (event.payload or {}).get("turn_user_seq")
            for event in events
            if event.event_type == "turn/aborted"
        }
        if not aborted_user_seqs:
            return events

        prefix: list[SessionEvent] = []
        turns: list[list[SessionEvent]] = []
        current: list[SessionEvent] | None = None
        for event in events:
            if event.event_type == "user/message":
                if current is not None:
                    turns.append(current)
                current = [event]
            elif current is None:
                prefix.append(event)
            else:
                current.append(event)
        if current is not None:
            turns.append(current)

        visible_turns = [
            turn
            for turn in turns
            if (
                turn[0].seq not in aborted_user_seqs
                or any(event.event_type == "assistant/local_message" for event in turn)
            )
        ]
        return [*prefix, *(event for turn in visible_turns for event in turn)]

    @staticmethod
    def _assert_complete_tool_protocol(events: list[SessionEvent]) -> None:
        terminal_operations = {
            str((event.payload or {}).get("operation_id") or "")
            for event in events
            if event.event_type == "tool/result"
        }
        planned_call_ids = {
            (
                (event.payload or {}).get("assistant_seq"),
                str((event.payload or {}).get("provider_tool_call_id") or ""),
            ): str((event.payload or {}).get("operation_id") or "")
            for event in events
            if event.event_type == "tool/call_planned"
        }
        for event in events:
            if event.event_type != "assistant/message":
                continue
            for call in (event.payload or {}).get("tool_calls") or []:
                call_id = str(call.get("id") or "") if isinstance(call, dict) else ""
                operation_id = planned_call_ids.get((event.seq, call_id))
                if not operation_id or operation_id not in terminal_operations:
                    raise InvariantViolation(f"assistant tool call is incomplete: {call_id}")

    @staticmethod
    def _reconciled_results(events: list[SessionEvent]) -> dict[int, dict[str, Any]]:
        reconciled: dict[int, dict[str, Any]] = {}
        for event in events:
            if event.event_type != "tool/reconciliation":
                continue
            payload = event.payload or {}
            result_seq = payload.get("tool_result_seq")
            if isinstance(result_seq, int) and not isinstance(result_seq, bool):
                reconciled[result_seq] = {
                    "status": payload.get("status"),
                    "result": payload.get("result"),
                }
        return reconciled


def request_payload_from_bytes(content: bytes) -> dict[str, Any]:
    value = json.loads(content)
    if not isinstance(value, dict):
        raise ValueError("model request body must be an object")
    return value


def estimate_text_tokens(text: str, *, margin: float = 0.08) -> int:
    """Conservative local estimate for mixed Chinese and ASCII model input."""
    raw = str(text or "")
    ascii_chars = sum(ord(char) < 128 for char in raw)
    non_ascii_chars = len(raw) - ascii_chars
    base = math.ceil(ascii_chars / 4) + math.ceil(non_ascii_chars * 1.15)
    return max(1, math.ceil(base * (1.0 + max(0.0, margin))))


def estimate_messages_tokens(messages: list[Message], *, margin: float = 0.08) -> int:
    serialized = json.dumps(
        [message.to_openai_dict() for message in messages],
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    return estimate_text_tokens(serialized, margin=margin)
