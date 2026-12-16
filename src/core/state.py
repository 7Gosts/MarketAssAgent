from typing import Any, Optional, TypedDict

from .message_protocol import Message


class AgentState(TypedDict):
    """原生 Agent Loop 状态。"""
    
    messages: list[Message]
    
    # 会话基础信息
    session_id: str
    request_id: str
    user_text: str
    metadata: Optional[dict]
    error: Optional[str]
    allowed_tools: Optional[list[str]]
    event_journal: Any
    turn_user_seq: int
    prompt_version: str
    checkpoint_seq: Optional[int]
