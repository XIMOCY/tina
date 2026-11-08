"""兼容层：模块已迁到 `tina.context.manager`，这里只做转发

保留是为了不打断已有导入：
    from tina.agent.core.context_manager import ContextManager
新代码请用：
    from tina.context import ContextManager
"""

from ...context.manager import *  # noqa: F401,F403
from ...context.manager import (  # noqa: F401
    BaseContextManager,
    ContextManager,
    MultimodalContextManager,
    _build_multimodal_message,
    _coerce_messages,
    _content_length,
)
