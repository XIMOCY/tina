from typing import Any
from abc import ABC, abstractmethod
from ...utils.multimodal_formatter import build_multimodal_message
from ...core.error import ToolNotFound
from .message_view import dump_messages, parse_messages


def _content_length(content: Any) -> int:
    """
    估算消息内容长度：文本按字符数，图片/音频等多模态块按固定开销计，
    避免多模态 content 为 list 时被 len() 误算为块数。
    """
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        length = 0
        for part in content:
            if isinstance(part, dict):
                if part.get("type") == "text":
                    length += len(part.get("text", ""))
                else:
                    length += 1000
        return length
    return 0


class BaseContextManager(ABC):
    messages: list[dict[str, Any]]

    @abstractmethod
    def set_messages(self, messages: list[dict[str, Any]]) -> None:
        pass

    @abstractmethod
    def get_messages(self) -> list[dict[str, Any]]:
        pass

    def get_conversation(self) -> list[dict[str, Any]]:
        """返回不含 system 系统提示词的对话消息列表"""
        return [m for m in self.messages if m.get("role") != "system"]

    def add_user_message(self, message: str) -> list[dict[str, Any]]:
        pass

    @abstractmethod
    def add_tool_calls(self, tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
        pass

    @abstractmethod
    def add_tool_calls_result(self, tool_calls_result: list[dict[str, Any]]) -> None:
        pass

    @abstractmethod
    def add_assistant_message(self, message: str) -> list[dict[str, Any]]:
        pass

    @abstractmethod
    def clear_messages(self) -> None:
        pass

    # --- 开发阶段的编排视图（内部表示仍然是 list[dict]） ---

    def messages_view(self) -> list:
        """把当前上下文解析成对象列表，便于阅读和编排

        返回 `SystemMessage` / `UserMessage` / `AssistantMessage` / `ToolCalls` /
        `ToolResultMessage` / `RawMessage` 的列表。`ToolCalls` 把一条
        assistant(tool_calls) 和它的全部 tool 结果绑成**一个**对象。

        改完之后用 `set_messages_view()` 提交回去。注意这是一份**快照**，
        改对象本身不会影响上下文，除非你提交。
        """
        return parse_messages(self.messages)

    def set_messages_view(self, view: list) -> None:
        """用对象列表替换整个上下文

        `ToolCalls` 会展开成 1 + N 条消息；某个 call 没有结果时自动补
        「该次工具调用被中断」的占位文本 —— 所以编排出来的上下文永远合法。
        """
        self.set_messages(dump_messages(view))


class ContextManager(BaseContextManager):
    tool_calls_result: list[dict[str, Any]]
    tool_calls: list[dict[str, Any]]
    messages: list[dict[str, Any]]

    def __init__(self) -> None:
        self.tool_calls = []  # 初始化 tool_calls
        self.tool_calls_result = []  # 初始化 tool_calls_result
        self.messages = []  # 初始化 messages，确保每个实例都有独立的列表

    def set_messages(self, messages: list[dict[str, Any]]) -> None:
        self.messages = messages

    def get_messages(self) -> list[dict[str, Any]]:
        """返回消息列表"""
        return self.messages

    def get_system_message(self) -> str:
        """返回系统消息（没有则返回空字符串）"""
        if not self.messages:
            return ""
        first = self.messages[0]
        if first.get("role") == "system":
            return first.get("content", "") or ""
        return ""

    def set_system_message(self, message: str) -> None:
        if not self.messages:  # 如果没有系统消息，则创建一个
            self.messages.append({"role": "system", "content": message})
        else:
            # 如果第一条不是 system，也强制替换为 system
            self.messages[0] = {"role": "system", "content": message}

    def add_user_message(self, message: str) -> list[dict[str, Any]]:
        self.messages.append({"role": "user", "content": message})
        self.limit_messages()
        return self.messages

    def add_tool_calls(self, tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # 给每个 tool_call 补充 tool_call_id

        for tool_call in tool_calls:
            if "tool_call_id" not in tool_call and "id" in tool_call:

                tool_call["tool_call_id"] = tool_call["id"]

        self.tool_calls.extend(tool_calls)

        # assistant 消息中带 tool_calls（content 通常为空）
        self.messages.append(
            {
                "role": "assistant",
                "tool_calls": tool_calls,
                "content": "",
            }
        )
        return tool_calls

    def add_tool_calls_result(self, tool_calls_result: list[dict[str, Any]]) -> None:
        """
        批量追加工具结果。
        要求传进来的每个元素至少包含:
        - "tool_call": 对应的 tool_call（可选）
        - "tool_name": 工具名称（可选）
        - "result": 工具执行结果字符串
        """
        for item in tool_calls_result:
            # 确保有 result 字段

            item["result"] = item.get("content", "") or ""
            item["tool_name"] = item.get("tool_name", None)
            self.tool_calls_result.append(item)

            # 同时追加到 messages 中（作为 tool 消息）。
            # 结果**原样**写入，不截断 —— 框架不再替用户决定多长算长，
            # 需要裁剪就覆写 `limit_messages()` 或自己包一层。
            self.messages.append(
                {
                    "role": "tool",
                    "content": str(item.get("result", "")),
                    # 如果有 tool_call_id 就带上，方便对齐
                    "tool_call_id": item.get("tool_call_id"),
                }
            )

        self.limit_messages()

    def add_tool_call_result(
        self, tool_result: str | None, tool_call_id: str, tool_call: dict[str, Any]
    ) -> None:
        if tool_result is None:
            tool_result = ""

        record = {
            "tool_call": tool_call,
            "tool_name": tool_call.get("function", {}).get("name"),
            "result": tool_result,
            "tool_call_id": tool_call_id,
        }
        self.tool_calls_result.append(record)

        # 结果原样写入 messages，不截断（理由同上）
        self.messages.append(
            {
                "role": "tool",
                "content": tool_result,
                "tool_call_id": tool_call_id,
            }
        )
        self.limit_messages()

    def get_tool_calls(self) -> list[dict[str, Any]]:
        return self.tool_calls

    def get_tools_result(self) -> list[dict[str, Any]]:
        """
        返回“完整的工具结果列表”，
        每个元素是一个 dict，至少包含: tool_call, tool_name, result, tool_call_id。
        """
        return self.tool_calls_result

    def get_tool_result_contents(self) -> list[str]:
        """
        只返回工具结果的纯文本列表: [result1, result2, ...]
        """
        return [str(item.get("result", "")) for item in self.tool_calls_result]

    def add_assistant_message(
        self, message: str, name: str = None
    ) -> list[dict[str, Any]]:

        self.messages.append(
            {"role": "assistant", "content": message}
            if name is None
            else {"role": "assistant", "content": message, "name": name}
        )
        self.limit_messages()
        return self.messages

    def clear_messages(self) -> None:
        self.messages.clear()
        self.tool_calls.clear()
        self.tool_calls_result.clear()

    def add_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for msg in messages:
            if msg.get("role") is None:
                raise ValueError("消息缺少 role 字段")
            if msg.get("content") is None:
                raise ValueError("消息缺少 content 字段")

        self.messages.extend(messages)
        self.limit_messages()
        return self.messages

    def limit_messages(self) -> None:
        """预留钩子：**框架默认不做任何裁剪**

        历史长度完全由使用者决定 —— 想按字符数滚动截断、按 token 压缩、
        或者接一个外部 summarizer，都覆写这个方法即可。基类只保证
        消息结构完好（缺 content 的补空串，避免下游取值报错）。
        """
        for message in self.messages:
            if message.get("content") is None:
                message["content"] = ""


class MultimodalContextManager(ContextManager):
    """
    多模态上下文管理器，继承自基础上下文管理器
    目前与基础上下文管理器功能相同，但可以根据需要扩展多
    """

    tool_calls_result: list[dict[str, Any]]
    tool_calls: list[dict[str, Any]]
    messages: list[dict[str, Any]]

    def __init__(self, tools) -> None:
        self.tools = tools
        self.tool_calls = []  # 初始化 tool_calls
        self.tool_calls_result = []  # 初始化 tool_calls_result
        self.messages = []  # 初始化 messages，确保每个实例都有独立的列表

    def set_messages(self, messages: list[dict[str, Any]]) -> None:
        self.messages = messages

    def get_messages(self) -> list[dict[str, Any]]:
        """返回消息列表"""
        return self.messages

    def get_system_message(self) -> str:
        """返回系统消息（没有则返回空字符串）"""
        if not self.messages:
            return ""
        first = self.messages[0]
        if first.get("role") == "system":
            return first.get("content", "") or ""
        return ""

    def set_system_message(self, message: str) -> None:
        if not self.messages:  # 如果没有系统消息，则创建一个
            self.messages.append({"role": "system", "content": message})
        else:
            # 如果第一条不是 system，也强制替换为 system
            self.messages[0] = {"role": "system", "content": message}

    def add_user_message(
        self,
        instruction: str = None,
        image: str | list[str] = None,
        audio: str | list[str] = None,
        url: str | list[str] = None,
        file_id: str | list[str] = None,
    ) -> list[dict[str, Any]]:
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
        self.messages.append(user_content)
        self.limit_messages()
        return self.messages

    def add_tool_calls(self, tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # 给每个 tool_call 补充 tool_call_id

        for tool_call in tool_calls:
            if "tool_call_id" not in tool_call and "id" in tool_call:

                tool_call["tool_call_id"] = tool_call["id"]

        self.tool_calls.extend(tool_calls)

        # assistant 消息中带 tool_calls（content 通常为空）
        self.messages.append(
            {
                "role": "assistant",
                "tool_calls": tool_calls,
                "content": "",
            }
        )
        return tool_calls

    def add_tool_calls_result(self, tool_calls_result: list[dict[str, Any]]) -> None:
        """
        批量追加工具结果。
        要求传进来的每个元素至少包含:
        - "tool_call": 对应的 tool_call（可选）
        - "tool_name": 工具名称（可选）
        - "result": 工具执行结果字符串

        注意：带 tool_calls 的 assistant 消息后面必须紧跟全部 tool 消息，
        多模态结果不能穿插其中，因此这里先写完所有 tool 消息，
        再统一追加对应的多模态 user 消息。
        """
        pending_multimodal = []

        for item in tool_calls_result:
            # 确保有 result 字段
            item["result"] = item.get("content", "") or ""
            item["tool_name"] = item.get("tool_name", None)
            self.tool_calls_result.append(item)

            # 同时追加到 messages 中（作为 tool 消息）。结果原样写入，不截断。
            self.messages.append(
                {
                    "role": "tool",
                    "content": str(item.get("result", "")),
                    # 如果有 tool_call_id 就带上，方便对齐
                    "tool_call_id": item.get("tool_call_id"),
                }
            )

            multimodal_result = self._extract_multimodal_result(item)
            if multimodal_result is not None:
                pending_multimodal.append((item["tool_name"], multimodal_result))

        # 全部 tool 消息写入完毕后，再追加多模态 user 消息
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

    def add_tool_call_result(
        self, tool_result: str | None, tool_call_id: str, tool_call: dict[str, Any]
    ) -> None:
        if tool_result is None:
            tool_result = ""

        record = {
            "tool_call": tool_call,
            "tool_name": tool_call.get("function", {}).get("name"),
            "result": tool_result,
            "tool_call_id": tool_call_id,
        }
        self.tool_calls_result.append(record)

        # 结果原样写入 messages，不截断
        self.messages.append(
            {
                "role": "tool",
                "content": tool_result,
                "tool_call_id": tool_call_id,
            }
        )

        # 与批量版 `add_tool_calls_result` 保持一致：多模态工具的结果要再补
        # 一条 user 消息把图片/音频/文件塞进去。否则模型只看到一个文件路径，
        # 等于「工具跑成功了但看不到东西」。
        # 单条版没有「后续 tool 消息」要排队，所以这里可以直接追加。
        multimodal_result = self._extract_multimodal_result(record)
        if multimodal_result is not None:
            images, audios, urls, file_ids = multimodal_result
            self.add_user_message(
                instruction=f"工具{record['tool_name']}的结果",
                image=images,
                audio=audios,
                url=urls,
                file_id=file_ids,
            )

        self.limit_messages()

    def get_tool_calls(self) -> list[dict[str, Any]]:
        return self.tool_calls

    def get_tools_result(self) -> list[dict[str, Any]]:
        """
        返回“完整的工具结果列表”，
        每个元素是一个 dict，至少包含: tool_call, tool_name, result, tool_call_id。
        """
        return self.tool_calls_result

    def get_tool_result_contents(self) -> list[str]:
        """
        只返回工具结果的纯文本列表: [result1, result2, ...]
        """
        return [str(item.get("result", "")) for item in self.tool_calls_result]

    # add_assistant_message 直接继承父类实现（含 name 参数），
    # 不要再在这里覆写 —— 之前那版覆写漏了 name，导致 Agent.add_message
    # 传 name 时在多模态链路上抛 TypeError。

    def clear_messages(self) -> None:
        self.messages.clear()
        self.tool_calls.clear()
        self.tool_calls_result.clear()

    def add_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for msg in messages:
            if msg.get("role") is None:
                raise ValueError("消息缺少 role 字段")
            if msg.get("content") is None:
                raise ValueError("消息缺少 content 字段")

        self.messages.extend(messages)
        self.limit_messages()

        return self.messages
