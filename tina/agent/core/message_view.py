"""兼容层：模块已迁到 `tina.context.message`，这里只做转发

保留是为了不打断已有导入：
    from tina.agent.core.message_view import ToolCalls
新代码请用：
    from tina.context import ToolCalls
"""

from ...context.message import *  # noqa: F401,F403
from ...context.message import (  # noqa: F401
    INTERRUPTED_TEXT,
    AssistantMessage,
    Message,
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
