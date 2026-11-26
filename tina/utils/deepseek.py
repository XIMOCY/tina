"""DeepSeek 思考（reasoning）兼容处理 —— **已废弃**

tina 核心现在默认回传 `reasoning_content`：流式与非流式路径都会把推理内容写进
上下文，带 tools 的请求不会再 400。规则依据见 `docs/research-reasoning-content.md`：

- DeepSeek / Claude / MiMo 的思考模式在**带 tools** 的请求里要求历史 assistant
  消息携带推理内容，缺失会 400（DeepSeek 接受空串）
- OpenAI / vLLM / SGLang / Together / Groq 等会忽略这个未知字段，所以默认开启是安全的

本模块保留只为兼容老代码里的 `enable_deepseek_reasoning_tools(agent)` 调用，
现在是空操作，可以删掉。
"""

from __future__ import annotations

from typing import Any

from tina.core import logger


def enable_deepseek_reasoning_tools(agent: Any) -> None:
    """[已废弃] 空操作，保留只为兼容老代码

    tina 核心已默认回传 `reasoning_content`，这行调用可以直接删掉。
    """
    logger.warning(
        "enable_deepseek_reasoning_tools 已废弃：tina 核心已默认回传 reasoning_content，"
        "可以删掉这行调用（详见 docs/research-reasoning-content.md）"
    )


__all__ = ["enable_deepseek_reasoning_tools"]
