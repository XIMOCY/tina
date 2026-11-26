"""上下文管理器

`messages` 里存的是**消息对象**（`Message` / `ToolCalls`），不是原生 dict：

- `get_messages()`        → `list[Message | ToolCalls]`（活引用，改了立刻生效）
- `get_raw_messages()`    → `list[dict]`（OpenAI wire format，喂 LLM / 存盘用）
- `copy_messages()`       → 深拷贝，想安全编辑时用
- `set_messages(x)`       → 对象列表和 dict 列表都收

一条 `ToolCalls` 对象展开是 1 + N 条 wire 消息（assistant(tool_calls) + 全部 tool 结果），
所以 `len(get_messages())` 不等于 `len(get_raw_messages())`。换来的是：
**工具调用和它的结果绑在同一个对象里，删不散** —— 孤儿 `tool_calls` 从结构上不可能产生。
"""

from typing import Any
from abc import ABC, abstractmethod
from ..utils.multimodal_formatter import build_multimodal_message
from ..core import logger
from ..core.error import ToolNotFound
from .message import (
    AssistantMessage,
    Message,
    MessageList,
    Revision,
    SystemMessage,
    ToolCalls,
    UserMessage,
    content_chars,
    dump_messages,
    parse_messages,
)


__all__ = [
    "BaseContextManager",
    "ContextManager",
    "MultimodalContextManager",
]


def _content_length(content: Any) -> int:
    """估算消息内容长度（兼容旧名，实现见 `message_view.content_chars`）"""
    return content_chars(content)


def _coerce_messages(messages: Any) -> list:
    """把「对象列表」或「dict 列表」统一成对象列表

    允许两种输入是为了迁移平滑：老代码 `cm.set_messages([{...}])` 不用改。
    不接受混用 —— 混用说明调用方自己也没想清楚哪条是什么。
    """
    if not messages:
        return []
    messages = list(messages)
    if all(isinstance(item, dict) for item in messages):
        return parse_messages(messages)
    if all(isinstance(item, (Message, ToolCalls)) for item in messages):
        return messages
    raise TypeError(
        "set_messages/add_messages 只接受「全是 dict」或「全是 Message/ToolCalls」，不能混用"
    )


class BaseContextManager(ABC):
    messages: list

    # --- 存取 ---

    @abstractmethod
    def set_messages(self, messages: list) -> None:
        pass

    @abstractmethod
    def get_messages(self) -> list:
        pass

    def get_raw_messages(self) -> list[dict[str, Any]]:
        """返回 OpenAI wire format 的 `list[dict]`（喂 LLM、存盘、给老代码用）"""
        return dump_messages(self.messages)

    def set_raw_messages(self, messages: list[dict[str, Any]]) -> None:
        """用 OpenAI wire format 的 `list[dict]` 替换整个上下文

        和 `get_raw_messages()` 配对：存盘读回来、从别的框架导入历史时用这个，
        语义上明确「我给的是 wire format」。

        内部会解析成消息对象（`ToolCalls` 会把 `assistant(tool_calls)` 和它的
        tool 结果合并成一个对象）。
        """
        self.set_messages(messages)

    def copy_messages(self) -> list:
        """返回消息对象的**深拷贝**，改它不会影响上下文"""
        return [item.copy() for item in self.messages]

    def get_conversation(self) -> list:
        """返回不含 system 的消息对象列表（活引用）"""
        return [
            item for item in self.messages if getattr(item, "role", None) != "system"
        ]

    def get_raw_conversation(self) -> list[dict[str, Any]]:
        """返回不含 system 的 OpenAI wire format 列表（`list[dict]`）

        存盘、导出、给不认 tina 对象的代码用时优先选这个 ——
        会话存档一般不需要 system 提示词（启动时按当前配置重新生成）。
        """
        return dump_messages(self.get_conversation())

    def copy_conversation(self) -> list:
        """返回不含 system 的消息对象**深拷贝**，改它不会影响上下文"""
        return [item.copy() for item in self.get_conversation()]

    # --- 添加 ---

    @abstractmethod
    def add_user_message(self, instruction: str) -> list:
        pass

    @abstractmethod
    def add_tool_calls(self, tool_calls: list[dict[str, Any]]) -> ToolCalls:
        pass

    @abstractmethod
    def add_tool_calls_result(self, tool_calls_result: list[dict[str, Any]]) -> None:
        pass

    @abstractmethod
    def add_assistant_message(self, message: str) -> list:
        pass

    @abstractmethod
    def clear_messages(self) -> None:
        pass


class ContextManager(BaseContextManager):
    tool_calls_result: list[dict[str, Any]]
    tool_calls: list[dict[str, Any]]
    messages: list

    def __init__(self) -> None:
        # 工具调用与结果不再单独存一份：它们就在 messages 里的 ToolCalls 对象上。
        # 派生结果（get_tool_calls / get_tools_result）带缓存，靠 revision 自动失效 ——
        # 任何结构性改动或结果写入都会 bump，所以不会脱节，也不用每次遍历。
        self._revision = Revision()
        self._derived_cache: dict[str, tuple[int, Any]] = {}
        self.messages = MessageList(revision=self._revision)

    # --- 存取 ---

    def set_messages(self, messages: list) -> None:
        self.messages = MessageList(_coerce_messages(messages), revision=self._revision)
        self._bind_revision()
        self._revision.bump()

    def _bind_revision(self) -> None:
        """把当前 revision 挂到每个 ToolCalls 上（结果写入也要能触发失效）"""
        for item in self.messages:
            if isinstance(item, ToolCalls):
                item.bind_revision(self._revision)

    def _derived(self, key: str, compute):
        """带缓存的派生值：revision 没变就直接返回上次的结果"""
        cached = self._derived_cache.get(key)
        if cached is not None and cached[0] == self._revision.n:
            return cached[1]
        value = compute()
        self._derived_cache[key] = (self._revision.n, value)
        return value

    def get_messages(self) -> list:
        """返回消息对象列表（活引用）"""
        return self.messages

    def get_system_message(self) -> str:
        """返回系统消息（没有则返回空字符串）"""
        if not self.messages:
            return ""
        first = self.messages[0]
        if isinstance(first, SystemMessage):
            return first.content or ""
        return ""

    def set_system_message(self, message: str) -> None:
        if not self.messages:
            self.messages.append(SystemMessage(message))
        else:
            # 第一条不是 system 也强制替换
            self.messages[0] = SystemMessage(message)

    # --- 添加 ---

    def add_user_message(self, instruction: str) -> list:
        """追加一条用户消息

        参数名统一为 `instruction`（与 `MultimodalContextManager` 一致 ——
        那边还有 image / audio / url / file_id，用 `message` 会有歧义）。
        """
        self.messages.append(UserMessage(instruction))
        self.limit_messages()
        return self.messages

    def add_assistant_message(
        self, message: str, name: str = None, reasoning_content: str = None
    ) -> list:
        """追加一条 assistant 正文消息

        `reasoning_content` 是思考模型（DeepSeek / Claude / MiMo 等）的推理内容。
        带 tools 的请求里它必须回传给服务端，缺失会 400 —— 详见
        `docs/research-reasoning-content.md`。
        """
        extra = {"name": name} if name is not None else None
        self.messages.append(
            AssistantMessage(message, reasoning_content=reasoning_content, extra=extra)
        )
        self.limit_messages()
        return self.messages

    def add_tool_calls(
        self,
        tool_calls: list[dict[str, Any]],
        content: str = "",
        reasoning_content: str = None,
    ) -> ToolCalls:
        """追加一个工具调用回合，返回 `ToolCalls` 对象

        返回的对象可以留着，等工具跑完把结果填进 `turn.results[call_id]`；
        也可以走 `add_tool_calls_result()`，它会按 `tool_call_id` 自己找回来。

        `content` / `reasoning_content` 是这个回合里 assistant 自己说的话和思考 ——
        OpenAI 格式允许一条 assistant 消息同时有 content 和 tool_calls，
        合并成一条比「先加一条正文、再加一条 tool_calls」更规范（后者会产生
        两条连续的 assistant 消息）。
        """
        for tool_call in tool_calls:
            if "tool_call_id" not in tool_call and "id" in tool_call:
                tool_call["tool_call_id"] = tool_call["id"]

        turn = ToolCalls(
            tool_calls,
            content=content,
            reasoning_content=reasoning_content,
            revision=self._revision,
        )
        self.messages.append(turn)
        return turn

    def _find_turn(self, call_id: str) -> ToolCalls | None:
        """按 tool_call_id 找回对应的 `ToolCalls` 对象"""
        for item in reversed(self.messages):
            if isinstance(item, ToolCalls) and call_id in item.ids:
                return item
        return None

    def add_tool_calls_result(self, tool_calls_result: list[dict[str, Any]]) -> None:
        """批量追加工具结果

        每个元素至少包含 `tool_call_id` 和 `content`（或 `result`）。
        结果按 id 填进对应的 `ToolCalls` 对象 —— 找不到对应回合时记一条
        WARNING 并丢弃（硬塞一条游离 tool 消息同样是非法上下文，服务端一样 400）。

        结果**原样**写入，不截断 —— 框架不替使用者决定多长算长，
        需要裁剪就覆写 `limit_messages()`。
        """
        for item in tool_calls_result or []:
            call_id = item.get("tool_call_id")
            text = item.get("content", "")
            text = "" if text is None else str(text)
            turn = self._find_turn(call_id)
            if turn is None:
                logger.warning(
                    f"ContextManager - 工具结果 {call_id!r} 找不到对应的 tool_calls，已丢弃"
                )
            else:
                turn.results[call_id] = text

        self.limit_messages()

    def add_tool_call_result(
        self, tool_result: str | None, tool_call_id: str, tool_call: dict[str, Any]
    ) -> None:
        """单条版：等价于只有一项的 `add_tool_calls_result`"""
        self.add_tool_calls_result(
            [
                {
                    "tool_call_id": tool_call_id,
                    "tool_name": (tool_call.get("function") or {}).get("name"),
                    "tool_call": tool_call,
                    "content": "" if tool_result is None else tool_result,
                }
            ]
        )

    def get_tool_calls(self) -> list[dict[str, Any]]:
        """所有工具调用的原始 dict（按上下文顺序，**从 messages 派生**）

        和 messages 同源：删掉一个 `ToolCalls`，这里也不会再出现它的调用。
        结果带缓存，messages 或工具结果没变时直接返回上次算好的列表（O(1)）。
        """
        return self._derived("tool_calls", self._compute_tool_calls)

    def _compute_tool_calls(self) -> list[dict[str, Any]]:
        calls: list[dict[str, Any]] = []
        for item in self.messages:
            if isinstance(item, ToolCalls):
                calls.extend(item.calls)
        return calls

    def get_tools_result(self) -> list[dict[str, Any]]:
        """完整的工具结果列表（**从 messages 派生**）

        每个元素包含：`tool_call_id` / `tool_name` / `tool_call` / `content` / `result`。
        还没填结果的调用（被中断的）不会出现在这里。
        同样带缓存，没变化时 O(1)。
        """
        return self._derived("tools_result", self._compute_tools_result)

    def _compute_tools_result(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for item in self.messages:
            if not isinstance(item, ToolCalls):
                continue
            for call in item.calls:
                call_id = call.get("id")
                if call_id not in item.results:
                    continue
                value = item.results[call_id]
                text = "" if value is None else str(value)
                results.append(
                    {
                        "tool_call_id": call_id,
                        "tool_name": (call.get("function") or {}).get("name"),
                        "tool_call": call,
                        "content": text,
                        "result": text,
                    }
                )
        return results

    def get_tool_result_contents(self) -> list[str]:
        """只返回工具结果的纯文本列表: [result1, result2, ...]"""
        return [item["result"] for item in self.get_tools_result()]

    @property
    def tool_calls(self) -> tuple:
        """`get_tool_calls()` 的只读别名（旧属性名）

        返回**不可变快照**：`cm.tool_calls.append(...)` 会立刻 AttributeError，
        不会悄悄污染派生缓存。要拿可改的列表请用 `get_tool_calls()` 再自己 copy。
        """
        return tuple(self.get_tool_calls())

    @property
    def tool_calls_result(self) -> tuple:
        """`get_tools_result()` 的只读别名（旧属性名），同样返回不可变快照"""
        return tuple(self.get_tools_result())

    def clear_messages(self) -> None:
        self.messages.clear()

    def add_messages(self, messages: list) -> list:
        self.messages.extend(_coerce_messages(messages))
        self.limit_messages()
        return self.messages

    def limit_messages(self) -> None:
        """预留钩子：**框架默认不做任何裁剪**

        历史长度完全由使用者决定 —— 想按字符数滚动截断、按 token 压缩、
        或者接一个外部 summarizer，都覆写这个方法即可。

        用对象之后，裁剪可以整个删掉一条 `ToolCalls`（它自带结果），
        不会出现「删了 tool 消息忘了删 assistant(tool_calls)」那种把上下文弄坏的情况。

        「content 不为 None」这个不变式已经在构造时保证了（见 `Message.__init__`），
        所以覆写时**不需要**再调 `super()`。
        """
        pass


class MultimodalContextManager(ContextManager):
    """多模态上下文管理器：用户消息和工具结果里的图片/音频/文件会被塞进上下文"""

    def __init__(self, tools) -> None:
        self.tools = tools
        # 同父类：派生缓存 + 自动失效
        self._revision = Revision()
        self._derived_cache: dict[str, tuple[int, Any]] = {}
        self.messages = MessageList(revision=self._revision)

    def add_user_message(
        self,
        instruction: str = None,
        image: str | list[str] = None,
        audio: str | list[str] = None,
        url: str | list[str] = None,
        file_id: str | list[str] = None,
    ) -> list:
        user_content = build_multimodal_message(
            input_text=instruction,
            input_image=image,
            input_audio=audio,
            input_url=url,
            role="user",
            input_file_id=file_id,
        )
        if user_content is None:
            return self.messages
        self.messages.append(UserMessage(user_content["content"]))
        self.limit_messages()
        return self.messages

    def add_tool_calls_result(self, tool_calls_result: list[dict[str, Any]]) -> None:
        """批量追加工具结果，并把多模态结果补成一条 user 消息

        注意：带 tool_calls 的 assistant 消息后面必须紧跟**全部** tool 消息，
        多模态的 user 消息不能穿插其中，所以这里先填完所有结果，再统一追加。
        """
        pending_multimodal = []

        for item in tool_calls_result or []:
            call_id = item.get("tool_call_id")
            text = item.get("content", "")
            text = "" if text is None else str(text)
            tool_name = item.get("tool_name")

            turn = self._find_turn(call_id)
            if turn is None:
                # 同父类：没人认领的结果丢掉，别硬塞成孤立的 tool 消息
                logger.warning(
                    f"MultimodalContextManager - 工具结果 {call_id!r} 找不到对应的 tool_calls，已丢弃"
                )
            else:
                turn.results[call_id] = text

            multimodal_result = self._extract_multimodal_result(
                {"tool_name": tool_name, "result": text}
            )
            if multimodal_result is not None:
                pending_multimodal.append((tool_name, multimodal_result))

        for tool_name, (images, audios, urls, file_ids) in pending_multimodal:
            self.add_user_message(
                instruction=f"工具{tool_name}的结果",
                image=images,
                audio=audios,
                url=urls,
                file_id=file_ids,
            )

        self.limit_messages()

    def _extract_multimodal_result(self, item):
        """提取工具结果中的图片/音频/URL，非多模态工具或结果为空时返回 None"""
        tool_name = item.get("tool_name")
        if not tool_name:
            return None
        try:
            multimodal_type = self.tools.get_multimodal_type(tool_name)
        except ToolNotFound:
            return None
        if multimodal_type == "text":
            return None

        result = item.get("result")
        if isinstance(result, str):
            values = [result]
        elif isinstance(result, list):
            values = result
        else:
            return None

        values = [v for v in values if v]
        if not values:
            return None

        images, audios, urls, file_ids = [], [], [], []
        if multimodal_type == "image":
            images = values
        elif multimodal_type == "audio":
            audios = values
        elif multimodal_type == "url":
            urls = values
        elif multimodal_type == "file_id":
            file_ids = values
        else:
            return None
        return images, audios, urls, file_ids

    # add_assistant_message / get_system_message / set_system_message /
    # clear_messages / add_messages 全部继承父类 —— 之前逐个覆写且行为一致，
    # 其中 add_assistant_message 漏了 name 参数，直接导致多模态链路上
    # agent.add_message(role="assistant", ..., name=...) 抛 TypeError。
