"""Feishu 长连接适配层（canonical path）。"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections import deque
from typing import Any

from core.conversation_scope import build_feishu_scope
from infrastructure.adapters.feishu_adapter import FeishuAdapter
from utils.logging_utils import get_logger


_BOT_START_TS_MS = int(time.time() * 1000)
_STARTUP_GRACE_MS = 5000
logger = get_logger(__name__)


def _import_lark() -> Any:
    try:
        import lark_oapi as lark  # type: ignore
    except Exception as exc:
        raise RuntimeError("未安装 lark-oapi，请先执行 `pip install -r requirements.txt`。") from exc
    return lark


def extract_event_text(data: Any) -> str:
    content = getattr(getattr(getattr(data, "event", None), "message", None), "content", "") or ""
    if not isinstance(content, str):
        return ""
    try:
        obj = json.loads(content)
    except json.JSONDecodeError:
        return content
    if isinstance(obj, dict) and isinstance(obj.get("text"), str):
        return obj["text"]
    deep = _extract_text_from_obj(obj)
    if deep:
        return deep
    return content


def extract_sender_open_id(data: Any) -> str:
    sender_id = getattr(getattr(getattr(data, "event", None), "sender", None), "sender_id", None)
    return str(getattr(sender_id, "open_id", "") or "").strip()


def extract_sender_user_id(data: Any) -> str:
    sender_id = getattr(getattr(getattr(data, "event", None), "sender", None), "sender_id", None)
    return str(getattr(sender_id, "user_id", "") or "").strip()


def extract_chat_id(data: Any) -> str:
    message = getattr(getattr(data, "event", None), "message", None)
    return str(getattr(message, "chat_id", "") or "").strip()


def extract_chat_type(data: Any) -> str:
    message = getattr(getattr(data, "event", None), "message", None)
    return str(getattr(message, "chat_type", "") or "").strip().lower()


def extract_tenant_key(data: Any) -> str:
    sender = getattr(getattr(data, "event", None), "sender", None)
    return str(getattr(sender, "tenant_key", "") or "").strip()


def extract_message_id(data: Any) -> str:
    message = getattr(getattr(data, "event", None), "message", None)
    return str(getattr(message, "message_id", "") or "").strip()


def extract_sender_type(data: Any) -> str:
    sender = getattr(getattr(data, "event", None), "sender", None)
    return str(getattr(sender, "sender_type", "") or "").strip().lower()


def extract_message_type(data: Any) -> str:
    message = getattr(getattr(data, "event", None), "message", None)
    return str(getattr(message, "message_type", "") or "").strip().lower()


def extract_message_create_time_ms(data: Any) -> int | None:
    message = getattr(getattr(data, "event", None), "message", None)
    raw = str(getattr(message, "create_time", "") or "").strip()
    if not raw:
        return None
    try:
        ts = int(raw)
    except ValueError:
        return None
    if ts < 10_000_000_000:
        ts *= 1000
    return ts


def is_stale_message(data: Any) -> bool:
    cts = extract_message_create_time_ms(data)
    if cts is None:
        return False
    return cts < (_BOT_START_TS_MS - _STARTUP_GRACE_MS)


def _display_id(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return "-"
    if os.getenv("FEISHU_LOG_FULL_ID", "0").strip().lower() in {"1", "true", "yes", "on"}:
        return raw
    if len(raw) <= 10:
        return raw
    return f"{raw[:4]}...{raw[-4:]}"


def _preview_text(text: str, max_len: int = 120) -> str:
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    if os.getenv("FEISHU_LOG_FULL_TEXT", "0").strip().lower() in {"1", "true", "yes", "on"}:
        return raw
    if len(raw) <= max_len:
        return raw
    return f"{raw[:max_len]}..."


def build_event_handler(adapter: FeishuAdapter) -> Any:
    lark = _import_lark()
    pending: dict[str, deque[dict[str, str]]] = {}
    pending_lock = threading.Lock()

    def _process_message(
        *,
        open_id: str,
        user_id: str,
        chat_id: str,
        chat_type: str,
        tenant_id: str,
        message_id: str,
        text: str,
    ) -> None:
        try:
            logger.info(
                "[FeishuLongConn] 开始处理消息 open_id=%s user_id=%s chat_id=%s text=%r",
                _display_id(open_id),
                _display_id(user_id),
                _display_id(chat_id),
                _preview_text(text),
            )
            asyncio.run(
                adapter.handle_longconn_message(
                    text=text,
                    open_id=open_id,
                    user_id=user_id,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    tenant_id=tenant_id,
                    message_id=message_id,
                )
            )
        except Exception as e:
            logger.exception("[FeishuLongConn] 处理消息失败: %s", e)

    def _drain_session(session_id: str) -> None:
        while True:
            with pending_lock:
                queue = pending[session_id]
                if not queue:
                    del pending[session_id]
                    return
                message = queue.popleft()
            _process_message(**message)

    def _on_message(data: Any) -> None:
        if extract_sender_type(data) != "user":
            return
        if extract_message_type(data) != "text":
            logger.info(
                "[FeishuLongConn] 忽略非文本消息 message_type=%s",
                extract_message_type(data),
            )
            return
        if is_stale_message(data):
            logger.info("[FeishuLongConn] 忽略启动前旧消息")
            return

        message_id = extract_message_id(data)
        text = extract_event_text(data)
        if not text:
            logger.info(
                "[FeishuLongConn] 忽略空文本消息 message_id=%s",
                _display_id(message_id),
            )
            return

        open_id = extract_sender_open_id(data)
        user_id = extract_sender_user_id(data)
        chat_id = extract_chat_id(data)
        chat_type = extract_chat_type(data)
        tenant_id = extract_tenant_key(data)

        logger.info(
            "[FeishuLongConn] 收到用户消息 message_id=%s open_id=%s user_id=%s chat_id=%s text=%r",
            _display_id(message_id),
            _display_id(open_id),
            _display_id(user_id),
            _display_id(chat_id),
            _preview_text(text),
        )

        session_id = build_feishu_scope(
            tenant_id=tenant_id, open_id=open_id, user_id=user_id, chat_id=chat_id, chat_type=chat_type,
        ).session_id
        message = {
            "open_id": open_id,
            "user_id": user_id,
            "chat_id": chat_id,
            "chat_type": chat_type,
            "tenant_id": tenant_id,
            "message_id": message_id,
            "text": text,
        }
        with pending_lock:
            if session_id in pending:
                pending[session_id].append(message)
                logger.info("[FeishuLongConn] 消息排队 session_id=%s pending=%s", session_id, len(pending[session_id]))
                return
            pending[session_id] = deque([message])
            try:
                threading.Thread(target=_drain_session, args=(session_id,), daemon=True).start()
            except Exception:
                del pending[session_id]
                raise

    return (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(_on_message)
        .build()
    )


def _run_plan_tracker(adapter: FeishuAdapter) -> None:
    from tools.plan_tracking import build_plan_monitor_event, run_plan_tracker

    async def notify(plan: dict[str, Any], candle: dict[str, Any]) -> None:
        monitor = plan["monitor"]
        destination = monitor["destination"]
        attempt = int(monitor.get("notification_attempt") or 1)
        result = await adapter.handle_plan_monitor_event(
            text=build_plan_monitor_event(plan, candle),
            scope_meta=monitor["conversation_scope"],
            receive_id=destination["receive_id"],
            receive_id_type=destination["receive_id_type"],
            external_message_id=f"{plan['plan_id']}_trigger_{attempt}",
        )
        # 发送结果未知时按失败处理并在下一轮重试，代价是偶尔可能重复发送。
        if int(result.get("code", -1)) != 0 or result.get("msg") == "delivery_unknown":
            raise RuntimeError(f"计划提醒会话处理失败: {result}")

    async def send_notice(*, text: str, destination: dict[str, str], message_id: str) -> dict[str, Any]:
        result = await adapter.send_notification(
            text=text,
            receive_id=destination["receive_id"],
            receive_id_type=destination["receive_id_type"],
        )
        logger.info("[FeishuLongconn] 后台通知 message_id=%s result=%s", message_id, result.get("msg"))
        return result

    try:
        asyncio.run(run_plan_tracker(notifier=notify, notice_sender=send_notice))
    except Exception:
        logger.exception("计划跟踪后台任务异常退出")


def _start_plan_tracker_thread(adapter: FeishuAdapter) -> None:
    thread = threading.Thread(
        target=_run_plan_tracker,
        args=(adapter,),
        name="plan-tracker",
        daemon=True,
    )
    thread.start()


def run_feishu_longconn(adapter: FeishuAdapter, *, log_level: Any = None) -> None:
    lark = _import_lark()
    if log_level is None:
        log_level = lark.LogLevel.INFO

    app_id, app_secret = adapter.get_app_credentials()
    event_handler = build_event_handler(adapter)
    client = lark.ws.Client(app_id, app_secret, event_handler=event_handler, log_level=log_level)
    _start_plan_tracker_thread(adapter)
    client.start()


def _extract_text_from_obj(obj: Any) -> str:
    texts: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            tag = str(node.get("tag") or "").lower()
            if tag == "at":
                return
            txt = node.get("text")
            if isinstance(txt, str) and txt.strip():
                texts.append(txt.strip())
            for value in node.values():
                _walk(value)
            return
        if isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(obj)
    return " ".join(texts).strip()
