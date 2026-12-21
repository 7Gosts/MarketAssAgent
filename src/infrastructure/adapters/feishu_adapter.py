"""Feishu Adapter（支持真实消息发送 + 对话记忆）"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict

import httpx

from config.runtime_config import get_llm_runtime_settings
from config.settings import settings
from core.conversation_scope import ConversationScope, build_feishu_scope
from infrastructure.adapters.renderers.feishu_renderer import FeishuRenderer
from schemas.conversation import ConversationEnvelope
from application.services.conversation_service import ConversationService, failure_reply
from utils.logging_utils import get_logger
from utils.crash_injection import crash_if_requested


FEISHU_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
FEISHU_MESSAGE_URL = "https://open.feishu.cn/open-apis/im/v1/messages"
logger = get_logger(__name__)


def _display_id(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return "-"
    if os.environ.get("FEISHU_LOG_FULL_ID", "0").strip().lower() in {"1", "true", "yes", "on"}:
        return raw
    if len(raw) <= 10:
        return raw
    return f"{raw[:4]}...{raw[-4:]}"


def _preview_text(text: str, max_len: int = 160) -> str:
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    if os.environ.get("FEISHU_LOG_FULL_TEXT", "0").strip().lower() in {"1", "true", "yes", "on"}:
        return raw
    if len(raw) <= max_len:
        return raw
    return f"{raw[:max_len]}..."


def _extract_provider_message_id(value: Any) -> str:
    if not isinstance(value, dict):
        return ""
    data = value.get("data")
    if isinstance(data, dict):
        message = data.get("message")
        nested_id = message.get("message_id") if isinstance(message, dict) else ""
        return str(data.get("message_id") or nested_id or "")
    return str(value.get("message_id") or "")


async def get_tenant_access_token(
    app_id: str,
    app_secret: str,
    timeout_sec: float = 10.0,
) -> str:
    """获取飞书 tenant_access_token"""
    if not app_id or not app_secret:
        raise RuntimeError("缺少飞书 app_id/app_secret。")
    payload = {"app_id": app_id, "app_secret": app_secret}
    headers = {"Content-Type": "application/json; charset=utf-8"}
    async with httpx.AsyncClient(timeout=timeout_sec) as client:
        resp = await client.post(FEISHU_TOKEN_URL, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()

    if int(data.get("code", -1)) != 0:
        raise RuntimeError(f"获取 tenant_access_token 失败: {data}")

    token = str(data.get("tenant_access_token") or "").strip()
    if not token:
        raise RuntimeError(f"tenant_access_token 为空: {data}")
    return token


async def send_text_message(
    tenant_access_token: str,
    receive_id: str,
    text: str,
    receive_id_type: str = "open_id",
    timeout_sec: float = 10.0,
) -> Dict[str, Any]:
    """发送飞书纯文本消息"""
    if not tenant_access_token:
        raise RuntimeError("缺少 tenant_access_token。")
    if not receive_id:
        raise RuntimeError("缺少 receive_id。")

    headers = {
        "Authorization": f"Bearer {tenant_access_token}",
        "Content-Type": "application/json; charset=utf-8",
    }
    payload = {
        "receive_id": receive_id,
        "msg_type": "text",
        "content": json.dumps({"text": text}, ensure_ascii=False),
    }
    params = {"receive_id_type": receive_id_type}

    async with httpx.AsyncClient(timeout=timeout_sec) as client:
        resp = await client.post(FEISHU_MESSAGE_URL, params=params, headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()

    if int(data.get("code", -1)) != 0:
        raise RuntimeError(f"发送飞书消息失败: {data}")
    return data


async def send_post_message(
    tenant_access_token: str,
    receive_id: str,
    text: str,
    receive_id_type: str = "open_id",
    timeout_sec: float = 10.0,
) -> Dict[str, Any]:
    """发送飞书 post 富文本消息（统一 Markdown 展示入口）。"""
    if not tenant_access_token:
        raise RuntimeError("缺少 tenant_access_token。")
    if not receive_id:
        raise RuntimeError("缺少 receive_id。")

    headers = {
        "Authorization": f"Bearer {tenant_access_token}",
        "Content-Type": "application/json; charset=utf-8",
    }
    payload = {
        "receive_id": receive_id,
        "msg_type": "post",
        "content": json.dumps(_build_post_body(text), ensure_ascii=False),
    }
    params = {"receive_id_type": receive_id_type}

    async with httpx.AsyncClient(timeout=timeout_sec) as client:
        resp = await client.post(FEISHU_MESSAGE_URL, params=params, headers=headers, json=payload)
        if resp.status_code >= 400:
            body = resp.text
            raise RuntimeError(f"发送飞书 post 消息失败: status={resp.status_code}, body={body}")
        data = resp.json()

    if int(data.get("code", -1)) != 0:
        raise RuntimeError(f"发送飞书 post 消息失败: {data}")
    return data


async def send_interactive_message(
    tenant_access_token: str,
    receive_id: str,
    card: Dict[str, Any],
    receive_id_type: str = "open_id",
    timeout_sec: float = 10.0,
) -> Dict[str, Any]:
    """发送飞书 interactive 消息（轻量 markdown 卡片）。"""
    if not tenant_access_token:
        raise RuntimeError("缺少 tenant_access_token。")
    if not receive_id:
        raise RuntimeError("缺少 receive_id。")

    headers = {
        "Authorization": f"Bearer {tenant_access_token}",
        "Content-Type": "application/json; charset=utf-8",
    }
    payload = {
        "receive_id": receive_id,
        "msg_type": "interactive",
        "content": json.dumps(card, ensure_ascii=False),
    }
    params = {"receive_id_type": receive_id_type}

    async with httpx.AsyncClient(timeout=timeout_sec) as client:
        resp = await client.post(FEISHU_MESSAGE_URL, params=params, headers=headers, json=payload)
        if resp.status_code >= 400:
            body = resp.text
            raise RuntimeError(f"发送飞书 interactive 消息失败: status={resp.status_code}, body={body}")
        data = resp.json()

    if int(data.get("code", -1)) != 0:
        raise RuntimeError(f"发送飞书 interactive 消息失败: {data}")
    return data


def _build_lark_md_card(text: str) -> Dict[str, Any]:
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": "blue", "title": {"tag": "plain_text", "content": _reply_title()}},
        "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": text or "（空响应）"}}],
    }


def _build_post_body(text: str) -> Dict[str, Any]:
    """按飞书 post 结构构建内容，避免单元素过长导致 400。"""
    normalized = (text or "").strip() or "（空响应）"
    lines = [line.strip() for line in normalized.splitlines()]
    lines = [line for line in lines if line]
    if not lines:
        lines = [normalized]

    # 控制单文本段长度，减少被 Feishu 拒绝的概率
    max_chunk = 900
    content: list[list[dict[str, str]]] = []
    for line in lines:
        if len(line) <= max_chunk:
            content.append([{"tag": "text", "text": line}])
            continue
        start = 0
        while start < len(line):
            chunk = line[start : start + max_chunk]
            content.append([{"tag": "text", "text": chunk}])
            start += max_chunk

    return {
        "post": {
            "zh_cn": {
                "title": _reply_title(),
                "content": content,
            }
        }
    }


def _reply_title() -> str:
    cfg = get_llm_runtime_settings()
    provider_name = str(cfg.get("provider") or "").strip()
    model = str(cfg.get("model") or "").strip().upper()
    label = " / ".join(value for value in (provider_name, model) if value)
    return f"市场助手回复（{label}）" if label else "市场助手回复"


def _apply_card_title(card: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(card, dict):
        return card
    title = _reply_title()
    header = card.get("header")
    if isinstance(header, dict):
        title_node = header.get("title")
        if isinstance(title_node, dict):
            title_node["content"] = title
        else:
            header["title"] = {"tag": "plain_text", "content": title}
        return card
    # 非 schema2 卡片兜底补 header
    card["header"] = {"template": "blue", "title": {"tag": "plain_text", "content": title}}
    return card


class FeishuAdapter:
    """飞书机器人适配器（统一走 ConversationService + Renderer）"""

    def __init__(
        self,
        *,
        conversation_service: ConversationService,
        fallback_to_template: bool = True,
    ):
        self.settings = settings
        self._token_cache: Dict[str, Any] = {}

        # 统一会话记忆编排层（由 app factory 注入）
        self._conversation_service = conversation_service

        # 降级策略
        self._fallback_to_template = fallback_to_template
        self._renderer = FeishuRenderer()

    async def handle_longconn_message(
        self,
        *,
        text: str,
        open_id: str = "",
        user_id: str = "",
        chat_id: str = "",
        chat_type: str = "",
        tenant_id: str = "",
        message_id: str = "",
    ) -> Dict[str, Any]:
        """处理飞书长连接收到的一条文本消息。"""
        scope = build_feishu_scope(
            tenant_id=tenant_id or "default",
            open_id=open_id,
            user_id=user_id,
            chat_id=chat_id,
            chat_type=chat_type,
        )
        sender_id = scope.actor_id
        receive_id = chat_id or open_id or user_id
        receive_id_type = "chat_id" if chat_id else "open_id"

        if not receive_id:
            raise RuntimeError("Cannot determine Feishu receive_id")

        logger.info(
            "[FeishuAdapter] 路由入站消息 sender_id=%s receive_id=%s receive_id_type=%s session_id=%s text=%r",
            _display_id(sender_id),
            _display_id(receive_id),
            receive_id_type,
            scope.session_id,
            _preview_text(text),
        )

        return await self._handle_text_message(
            message=text,
            open_id=sender_id,
            session_id=scope.session_id,
            receive_id=receive_id,
            receive_id_type=receive_id_type,
            extra_meta={
                **scope.to_meta(),
                "external_message_id": str(message_id or "").strip(),
                "chat_id": str(chat_id or "").strip(),
                "chat_type": str(chat_type or "").strip().lower(),
            },
        )

    async def send_notification(
        self,
        *,
        text: str,
        receive_id: str,
        receive_id_type: str,
    ) -> Dict[str, Any]:
        """发送固定文字的后台通知，不经过模型，也不写入会话记录；失败时返回非 0 的 code。"""
        try:
            await self._send_text_message(text, receive_id, receive_id_type)
        except Exception as e:
            logger.exception("[FeishuAdapter] 后台通知发送失败 receive_id=%s", _display_id(receive_id))
            return {"code": -1, "msg": str(e)}
        return {"code": 0, "msg": "success"}

    async def handle_plan_monitor_event(
        self,
        *,
        text: str,
        scope_meta: dict[str, str],
        receive_id: str,
        receive_id_type: str,
        external_message_id: str,
    ) -> Dict[str, Any]:
        """Run a background monitor event through the normal conversation and delivery path."""
        scope = ConversationScope(
            transport=str(scope_meta.get("transport") or ""),
            tenant_id=str(scope_meta.get("tenant_id") or ""),
            visibility_scope=str(scope_meta.get("visibility_scope") or ""),  # type: ignore[arg-type]
            visibility_scope_id=str(scope_meta.get("visibility_scope_id") or ""),
            actor_id=str(scope_meta.get("actor_id") or ""),
        )
        if scope.transport != "feishu":
            raise ValueError("计划提醒只支持飞书会话")
        chat_id = receive_id if receive_id_type == "chat_id" else ""
        return await self._handle_text_message(
            message=text,
            open_id=scope.actor_id,
            session_id=scope.session_id,
            receive_id=receive_id,
            receive_id_type=receive_id_type,
            extra_meta={
                **scope.to_meta(),
                "external_message_id": external_message_id,
                "chat_id": chat_id,
                "chat_type": "group" if chat_id else "p2p",
                "background_notification": True,
            },
            fallback_to_template=False,
            reject_aborted_notification=True,
        )

    async def _handle_text_message(
        self,
        *,
        message: str,
        open_id: str,
        session_id: str,
        receive_id: str,
        receive_id_type: str,
        extra_meta: dict[str, Any] | None = None,
        fallback_to_template: bool | None = None,
        reject_aborted_notification: bool = False,
    ) -> Dict[str, Any]:
        route: Dict[str, Any] = {"intent": "analyze"}
        delivery_started = False
        envelope: ConversationEnvelope | None = None

        try:
            if self._conversation_service is None:
                raise RuntimeError("ConversationService 未注入到 FeishuAdapter")

            logger.info(
                "[FeishuAdapter] 开始调用 ConversationService session_id=%s open_id=%s history_limit=%s",
                session_id,
                _display_id(open_id),
                8,
            )

            envelope = await self._conversation_service.run(
                text=message,
                session_id=session_id,
                extra_meta=extra_meta or {},
            )
            if reject_aborted_notification and envelope.meta.get("aborted"):
                raise RuntimeError("计划提醒的 LLM 对话轮次未完成")

            logger.info(
                "[FeishuAdapter] ConversationService 完成 session_id=%s reply_len=%s reply_preview=%r",
                session_id,
                len(envelope.reply_text or ""),
                _preview_text(envelope.reply_text or ""),
            )

            begin_delivery = getattr(self._conversation_service, "begin_delivery", None)
            if callable(begin_delivery):
                should_send = begin_delivery(
                    envelope,
                    transport="feishu",
                    tenant_or_app_id=str((extra_meta or {}).get("tenant_id") or "default"),
                    destination=receive_id,
                )
                if not should_send:
                    return {"code": 0, "msg": "duplicate_ignored"}
                delivery_started = bool(envelope.pending_delivery)

            if delivery_started:
                crash_if_requested("after_delivery_started_before_send")
            send_result = await self._send_reply(
                envelope=envelope,
                receive_id=receive_id,
                receive_id_type=receive_id_type,
            )
            if delivery_started:
                crash_if_requested("after_delivery_send_before_result")
            finish_delivery = getattr(self._conversation_service, "finish_delivery", None)
            if delivery_started and callable(finish_delivery):
                finish_delivery(
                    envelope,
                    status="delivered",
                    provider_message_id=_extract_provider_message_id(send_result),
                )
            logger.info(
                "[FeishuAdapter] 回复发送完成 session_id=%s receive_id=%s receive_id_type=%s",
                session_id,
                _display_id(receive_id),
                receive_id_type,
            )

            return {"code": 0, "msg": "success"}

        except Exception as e:
            logger.exception("Feishu message handling error: %s", e)

            if delivery_started and envelope is not None:
                try:
                    self._conversation_service.finish_delivery(
                        envelope,
                        status="unknown",
                        error=type(e).__name__,
                    )
                except Exception:
                    logger.exception("Feishu delivery result persistence failed")
                return {"code": 0, "msg": "delivery_unknown"}

            # 分层降级
            use_template_fallback = (
                self._fallback_to_template
                if fallback_to_template is None
                else fallback_to_template
            )
            if use_template_fallback:
                try:
                    template = self._generate_template_fallback(route, e)
                    await self._send_text_message(
                        text=template,
                        receive_id=receive_id,
                        receive_id_type=receive_id_type,
                    )
                    return {"code": 0, "msg": "success"}
                except Exception:
                    logger.exception("降级回复发送失败 receive_id=%s", _display_id(receive_id))

            raise RuntimeError("飞书消息处理失败") from e

    # ── 消息发送 ──

    async def _send_reply(
        self,
        envelope: ConversationEnvelope,
        receive_id: str,
        receive_id_type: str,
    ) -> Dict[str, Any]:
        """发送回复：统一走 interactive markdown。"""
        mode = os.environ.get("FEISHU_REPLY_MODE", "interactive_md").strip().lower()
        text = envelope.reply_text

        logger.info(
            "[FeishuAdapter] 发送回复 mode=%s receive_id=%s receive_id_type=%s text_len=%s",
            mode,
            _display_id(receive_id),
            receive_id_type,
            len(text or ""),
        )

        if mode not in {"interactive", "interactive_md"}:
            logger.warning(
                "unsupported FEISHU_REPLY_MODE=%s, force interactive_md",
                mode,
            )
        return await self._send_rendered_interactive(
            text=text,
            receive_id=receive_id,
            receive_id_type=receive_id_type,
        )

    async def _send_rendered_interactive(
        self,
        text: str,
        receive_id: str,
        receive_id_type: str,
    ) -> Dict[str, Any]:
        token = await self._get_access_token()
        rendered = self._renderer.render(text)
        card = _build_lark_md_card(rendered) if isinstance(rendered, str) else rendered
        card = _apply_card_title(card)
        logger.info(
            "[FeishuAdapter] interactive 渲染完成 receive_id=%s rendered_type=%s preview=%r",
            _display_id(receive_id),
            type(rendered).__name__,
            _preview_text(rendered if isinstance(rendered, str) else json.dumps(card, ensure_ascii=False), 200),
        )
        try:
            return await send_interactive_message(
                tenant_access_token=token,
                receive_id=receive_id,
                card=card,
                receive_id_type=receive_id_type,
            )
        except RuntimeError as exc:
            err = str(exc)
            if "99991663" not in err and "Invalid access token" not in err:
                raise
            logger.warning(
                "[FeishuAdapter] tenant_access_token invalid, refresh and retry interactive send receive_id=%s",
                _display_id(receive_id),
            )
            self._token_cache.clear()
            token = await self._get_access_token()
            return await send_interactive_message(
                tenant_access_token=token,
                receive_id=receive_id,
                card=card,
                receive_id_type=receive_id_type,
            )

    async def _send_post_message(
        self,
        text: str,
        receive_id: str,
        receive_id_type: str,
    ) -> None:
        token = await self._get_access_token()
        logger.info(
            "[FeishuAdapter] 发送 post 消息 receive_id=%s preview=%r",
            _display_id(receive_id),
            _preview_text(text),
        )
        await send_post_message(
            tenant_access_token=token,
            receive_id=receive_id,
            text=text,
            receive_id_type=receive_id_type,
        )

    async def _send_text_message(
        self,
        text: str,
        receive_id: str,
        receive_id_type: str,
    ) -> None:
        """发送纯文本消息"""
        token = await self._get_access_token()
        logger.info(
            "[FeishuAdapter] 发送 text 消息 receive_id=%s preview=%r",
            _display_id(receive_id),
            _preview_text(text),
        )
        await send_text_message(
            tenant_access_token=token,
            receive_id=receive_id,
            text=text,
            receive_id_type=receive_id_type,
        )

    # ── Token 管理 ──

    async def _get_access_token(self) -> str:
        """带缓存的飞书 tenant_access_token 获取"""
        now = time.time()
        if self._token_cache.get("expires_at", 0) > now + 30:
            return self._token_cache["access_token"]

        app_id, app_secret = self.get_app_credentials()
        token = await get_tenant_access_token(app_id=app_id, app_secret=app_secret)

        # 飞书 token 默认 7200 秒过期
        self._token_cache["access_token"] = token
        self._token_cache["expires_at"] = now + 7200
        return token

    def get_app_credentials(self) -> tuple[str, str]:
        """获取飞书 app_id / app_secret，只读取 YAML 配置。"""
        from config.runtime_config import get_analysis_config

        cfg = get_analysis_config()
        feishu = cfg.get("feishu") if isinstance(cfg.get("feishu"), dict) else {}

        app_id = str(feishu.get("app_id") or "").strip()
        app_secret = str(feishu.get("app_secret") or "").strip()
        if app_id and app_secret:
            return app_id, app_secret

        bots = feishu.get("bots") if isinstance(feishu.get("bots"), dict) else {}
        default_bot = str(feishu.get("default") or "").strip()
        candidate_names = [default_bot] if default_bot else []
        candidate_names.extend(
            str(name).strip() for name in bots.keys() if str(name).strip() and str(name).strip() not in candidate_names
        )

        for bot_name in candidate_names:
            bot_cfg = bots.get(bot_name)
            if not isinstance(bot_cfg, dict):
                continue
            app_id = str(bot_cfg.get("app_id") or "").strip()
            app_secret = str(bot_cfg.get("app_secret") or "").strip()
            if app_id and app_secret:
                return app_id, app_secret

        raise RuntimeError(
            "Missing Feishu credentials in YAML. Configure feishu.app_id/app_secret, "
            "or feishu.default + feishu.bots."
        )

    # ── 降级模板 ──

    def _generate_template_fallback(
        self, route: Dict[str, Any], error: Exception
    ) -> str:
        """根据意图和失败原因生成模板化降级回复"""
        intent = route.get("intent", "chat")
        if intent in ("analyze", "followup"):
            return failure_reply(error)[1]
        if intent == "research":
            return "研报搜索暂时不可用，请稍后重试。"
        return "抱歉，我暂时无法处理您的请求，请稍后重试。"
