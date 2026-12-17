from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from tools.registry import get_tool_registry
from .agent_loop import NativeAgentLoop
from .llm_client import create_llm_client_from_config
from .message_protocol import build_messages
from .message_protocol import Message
from .prompt import get_system_prompt
from .tool_executor import ToolExecutor


def _create_llm_from_config() -> Any:
    """根据统一运行时配置创建 OpenAI-compatible 客户端。"""
    return create_llm_client_from_config()


def _runtime_system_prompt(base_prompt: str, *, now: datetime | None = None) -> str:
    current = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("Asia/Shanghai"))
    timestamp = current.strftime("%Y-%m-%d %H:%M:%S")
    return (
        f"{base_prompt}\n\n"
        "【可信运行时钟】\n"
        f"当前北京时间：{timestamp}（Asia/Shanghai，UTC+08:00）。"
        "回答当前日期、时刻、计划有效期和下次复核时间时以此为准；"
        "不要把行情时间戳、数据库时间或日志时间误当成当前北京时间。"
    )


class MarketReActAgent:
    """MarketReActAgent 主入口，支持通过配置切换 LLM 提供商"""

    def __init__(
        self,
        llm: Optional[Any] = None,
        *,
        max_steps: int = 8,
        checkpointer: Any | None = None,
        store: Any | None = None,
    ):
        if checkpointer is not None or store is not None:
            raise TypeError("checkpointer/store 已移除，请通过 ConversationService 注入 LocalSessionEventStore")
        if llm is None:
            llm = _create_llm_from_config()
        self.llm = llm
        self.registry = get_tool_registry()
        self.tools = self.registry.all()
        self.executor = ToolExecutor(self.registry)
        self.loop = NativeAgentLoop(
            llm=self.llm,
            registry=self.registry,
            executor=self.executor,
            max_steps=max_steps,
        )
        self.prompt = get_system_prompt()
        self.prompt_version = hashlib.sha256(self.prompt.encode("utf-8")).hexdigest()[:16]

    async def invoke(
        self,
        user_input: str,
        session_id: str = "default",
        request_id: str = "",
        history: list[dict[str, str]] | None = None,
        allowed_tools: list[str] | None = None,
        context_messages: list[Message] | None = None,
        event_journal: Any | None = None,
        turn_user_seq: int = 0,
        checkpoint_seq: int | None = None,
    ) -> dict[str, Any]:
        """主入口

        Args:
            user_input: 用户输入文本
            session_id: 会话标识
            history: 可选的对话历史 [{"role": "user"/"assistant", "text": "..."}, ...]
        """
        runtime_prompt = _runtime_system_prompt(self.prompt)
        if context_messages:
            messages = list(context_messages)
            system_index = next((i for i, message in enumerate(messages) if message.role == "system"), None)
            if system_index is None:
                messages.insert(0, Message(role="system", content=runtime_prompt))
            else:
                messages[system_index] = Message(
                    role="system",
                    content=_runtime_system_prompt(messages[system_index].content),
                )
        else:
            messages = build_messages(
                system_prompt=runtime_prompt,
                history=history or [],
                user_input=user_input,
            )

        system_message = next((message for message in messages if message.role == "system"), None)
        effective_prompt = system_message.content if system_message else runtime_prompt

        initial_state = {
            "messages": messages,
            "session_id": session_id,
            "request_id": str(request_id or "").strip(),
            "user_text": str(user_input or ""),
            "metadata": {},
            "error": None,
            "allowed_tools": allowed_tools,
            "event_journal": event_journal,
            "turn_user_seq": int(turn_user_seq or 0),
            "prompt_version": hashlib.sha256(effective_prompt.encode("utf-8")).hexdigest()[:16],
            "checkpoint_seq": checkpoint_seq,
        }
        return await self.loop.run(initial_state)
