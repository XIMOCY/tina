"""上下文层：消息对象 + 上下文管理器

``ContextManager.messages`` 里存的是消息对象，不是原生 dict：

- ``get_messages()``      → ``list[Message | ToolCalls]``（活引用）
- ``get_raw_messages()``  → ``list[dict]``（OpenAI wire format）
- ``set_raw_messages(x)`` → 用 wire format 替换
- ``copy_messages()``     → 深拷贝

一条 ``ToolCalls`` 展开是 1 + N 条 wire 消息（assistant(tool_calls) + 全部 tool 结果），
所以 ``len(get_messages()) != len(get_raw_messages())``。换来的是：
**工具调用和它的结果绑在同一个对象里，删不散** —— 孤儿 ``tool_calls``
（之后每次请求都 400）从结构上不可能产生。
"""

from .message import (
    INTERRUPTED_TEXT,
    AssistantMessage,
    Message,
    MessageList,
    RawMessage,
    SystemMessage,
    ToolCalls,
    ToolResultMessage,
    UserMessage,
    check_pairs,
    content_chars,
    dump_messages,
    parse_messages,
)
from .manager import BaseContextManager, ContextManager, MultimodalContextManager

__all__ = [
    # 消息对象
    "Message",
    "MessageList",
    "SystemMessage",
    "UserMessage",
    "AssistantMessage",
    "ToolCalls",
    "ToolResultMessage",
    "RawMessage",
    # 序列化
    "parse_messages",
    "dump_messages",
    "check_pairs",
    "content_chars",
    "INTERRUPTED_TEXT",
    # 上下文管理器
    "BaseContextManager",
    "ContextManager",
    "MultimodalContextManager",
]
