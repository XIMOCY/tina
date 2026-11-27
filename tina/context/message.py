"""上下文消息的结构化视图 —— **只给开发者编排用**，不改变内部表示

`ContextManager.messages` 永远是 OpenAI 原生的 `list[dict]`（runtime / executor /
TUI / 下游项目都在直接读写它）。这里提供的是一层**可读可写的视图**：

    cm = ContextManager()

    # 写：用对象编排，比手搓 dict 安全得多
    cm.set_messages_view([
        SystemMessage("你是一个有用的助手"),
        UserMessage("帮我看看这个报错"),
        AssistantMessage("我先跑一下测试"),
        ToolCalls(
            calls=[call_1, call_2],            # 并行调两个工具
            results={call_1["id"]: "结果一",
                     call_2["id"]: "结果二"},
        ),
    ])

    # 读：拿到对象，随便改、随便排，再提交回去
    view = cm.messages_view()
    view[1].content = "换个问法"
    del view[2]
    cm.set_messages_view(view)

    # 统计字符数（会算上 tool_calls 的 JSON，这是手写最容易漏的一块）
    total = sum(m.chars() for m in view)

为什么值得有这层视图
------------------
1. **`ToolCalls` 是原子单位**：一条 assistant(tool_calls) 和它的**全部** tool 结果绑在
   同一个对象里，物理上删不掉一半。孤儿 tool_calls（之后每次请求都 400）从结构上
   就不可能被编排出来。
2. **字符统计有地方放**：`chars()` 会正确计算 `content`（含多模态块列表）、
   `reasoning_content`、以及 `tool_calls` 的 JSON 长度。手写 `len(str(content))`
   会漏掉后两项，而它们往往占上下文的一半以上。
3. **无损往返**：不认识的字段（`name` / `refusal` / `annotations` / 各家私货）
   会原样保留在 `extra` 里，`messages_view()` → `set_messages_view()` 一圈下来
   不会丢数据。`meta` 是给应用挂自定义信息的，**不会**被序列化进 wire format。
"""

from __future__ import annotations

import copy
import json
from typing import Any

__all__ = [
    "Message",
    "MessageList",
    "SystemMessage",
    "UserMessage",
    "AssistantMessage",
    "ToolCalls",
    "ToolResultMessage",
    "RawMessage",
    "parse_messages",
    "dump_messages",
    "check_pairs",
]

#: tool_calls 里每个 call 除了 `id` / `type` / `function` 之外的键也原样保留，
#: 这里只列出「不能当 extra 处理」的核心键
_CALL_CORE_KEYS = {"role", "content", "tool_calls"}
_TOOL_CORE_KEYS = {"role", "content", "tool_call_id"}

#: 某个 tool_call 没有对应结果时的占位文本（序列化时自动补，保证上下文合法）
INTERRUPTED_TEXT = "该次工具调用被中断，未产生结果"


def content_chars(content: Any) -> int:
    """估算 content 的字符数：文本按长度，多模态块按固定开销计

    多模态 content 是块列表，直接 `len()` 会得到「块数」而不是字符数。
    """
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for part in content:
            if isinstance(part, dict):
                if part.get("type") == "text":
                    total += len(part.get("text") or "")
                else:
                    total += 1000  # 图片/音频/文件块：按固定开销估
        return total
    return 0


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    """dict 风格的字段读取，供 `Message.get()` / `ToolCalls.get()` 使用

    0.7.4 把上下文改存对象后，下游大量 `msg.get("role")` 写法会
    `AttributeError`。这里提供一个兼容入口：能读到属性就读属性，
    读不到再翻 `extra`（未知的 wire 字段），最后回退到 `default`。
    """
    if key == "tool_calls":
        # `ToolCalls` 对象把调用放在 `.calls` 上
        return getattr(obj, "calls", default)
    if hasattr(obj, key):
        return getattr(obj, key)
    extra = getattr(obj, "extra", None)
    if extra:
        return extra.get(key, default)
    return default


class Message:
    """消息基类：`role` + `content` + 未知字段兜底"""

    role: str = ""

    def __init__(
        self,
        content: str | list[dict[str, Any]] = "",
        *,
        extra: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        # 兜底：OpenAI 的 assistant 消息带 tool_calls 时 content 可以是 null，
        # 从 wire format 解析回来就是 None。在构造时就归一成 ""，
        # 这样「content 一定是 str 或块列表」成为不变式，下游不用到处判 None。
        self.content = "" if content is None else content
        #: 不认识的 wire 字段，原样带回去（保证无损往返）
        self.extra: dict[str, Any] = dict(extra or {})
        #: 应用自定义元数据，**不会**序列化进 wire format
        self.meta: dict[str, Any] = dict(meta or {})

    # --- 统计 ---

    def chars(self) -> int:
        """这条消息在上下文里大约占多少字符"""
        return content_chars(self.content)

    # --- 序列化 ---

    def to_messages(self) -> list[dict[str, Any]]:
        """展开成 wire format。**返回 list**：一个对象可能对应多条消息"""
        data: dict[str, Any] = {"role": self.role, "content": self.content}
        data.update(self.extra)
        return [data]

    # --- 便利方法 ---

    def get(self, key: str, default: Any = None) -> Any:
        """dict 风格读字段，兼容 0.7.3 及以前的写法

        ```python
        msg.get("role")               # → "user"
        msg.get("reasoning_content")  # 没有该属性时回退 extra / default
        msg.get("tool_calls")         # ToolCalls 对象返回 .calls
        ```

        新代码建议直接用属性（`msg.role` / `msg.content`），这个入口只为
        让下游的旧代码零改动升级。
        """
        return _get_field(self, key, default)

    def copy(self) -> "Message":
        import copy as _copy

        return _copy.deepcopy(self)

    def __repr__(self) -> str:
        text = self.content if isinstance(self.content, str) else f"<{len(self.content)} 块>"
        if len(text) > 40:
            text = text[:37] + "..."
        return f"{type(self).__name__}({text!r})"


class SystemMessage(Message):
    """系统提示词"""

    role = "system"


class UserMessage(Message):
    """用户消息。`content` 可以是块列表（图文混排）"""

    role = "user"


class AssistantMessage(Message):
    """assistant 的正文消息（**不带** tool_calls，带 tool_calls 的用 `ToolCalls`）"""

    role = "assistant"

    def __init__(
        self,
        content: str | list[dict[str, Any]] = "",
        *,
        reasoning_content: str | None = None,
        extra: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(content, extra=extra, meta=meta)
        #: DeepSeek 等思考模型的思维链。**多轮时必须回传**，否则 400
        self.reasoning_content = reasoning_content

    def chars(self) -> int:
        return content_chars(self.content) + len(self.reasoning_content or "")

    def to_messages(self) -> list[dict[str, Any]]:
        data = super().to_messages()[0]
        if self.reasoning_content is not None:
            data["reasoning_content"] = self.reasoning_content
        return [data]


class ToolCalls:
    """一次工具调用回合 —— **原子单位**

    展开后是 1 + N 条消息：

        assistant(tool_calls=[c1, c2])
        tool(c1)
        tool(c2)

    并行调几个工具就放几个 `calls`；`results` 用 `call["id"]` 索引。
    **某个 id 没有结果 = 那次调用被中断**，序列化时自动补占位文本 ——
    所以从这里出去的上下文永远合法，不会出现「assistant 说要调工具但没有 tool 消息」。
    """

    role = "assistant"

    def __init__(
        self,
        calls: list[dict[str, Any]],
        results: dict[str, str] | None = None,
        *,
        content: str = "",
        reasoning_content: str | None = None,
        result_extra: dict[str, dict[str, Any]] | None = None,
        extra: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
        revision: Revision | None = None,
    ) -> None:
        #: 变更计数器（由 ContextManager 注入，用于派生缓存失效）
        self._revision = revision
        #: N 个 tool_call（并行调用就是 N>1）
        self.calls: list[dict[str, Any]] = [dict(call) for call in calls]
        #: call_id -> 工具结果文本；缺的视为「被中断」
        self.results: dict[str, str] = ResultMap(results or {}, revision)
        #: assistant 自己的正文（通常是空串）
        self.content = "" if content is None else content
        #: DeepSeek 等思考模型的思维链。**带 tool_calls 的这条也必须回传**，否则 400
        self.reasoning_content = reasoning_content
        #: tool 消息上的未知字段（保证无损往返）
        self.result_extra: dict[str, dict[str, Any]] = dict(result_extra or {})
        self.extra: dict[str, Any] = dict(extra or {})
        self.meta: dict[str, Any] = dict(meta or {})

    # --- 便利访问 ---

    def get(self, key: str, default: Any = None) -> Any:
        """dict 风格读字段（`ToolCalls` 不是 `Message` 子类，所以单独实现）"""
        return _get_field(self, key, default)

    @property
    def ids(self) -> list[str]:
        return [call.get("id") for call in self.calls]

    def result_of(self, call_id: str) -> str | None:
        """取某个 call 的结果；没有就返回 None（= 被中断）"""
        return self.results.get(call_id)

    def set_result(self, call_id: str, text: str) -> None:
        self.results[call_id] = text

    def bind_revision(self, revision: Revision | None) -> None:
        """让 ContextManager 接管变更通知（派生缓存失效用）"""
        self._revision = revision
        if isinstance(self.results, ResultMap):
            self.results.bind(revision)

    def chars(self) -> int:
        """正文 + 思维链 + tool_calls 的 JSON + 全部结果

        注意 `tool_calls` 的 JSON 通常很长（参数里有整份文件内容），
        只统计 `content` 会严重低估。
        """
        total = content_chars(self.content) + len(self.reasoning_content or "")
        for call in self.calls:
            total += len(json.dumps(call, ensure_ascii=False))
        for text in self.results.values():
            total += len(str(text or ""))
        return total

    def to_messages(self) -> list[dict[str, Any]]:
        data: dict[str, Any] = {
            "role": "assistant",
            "content": self.content,
            "tool_calls": [dict(call) for call in self.calls],
        }
        if self.reasoning_content is not None:
            data["reasoning_content"] = self.reasoning_content
        data.update(self.extra)
        out: list[dict[str, Any]] = [data]

        for call in self.calls:
            call_id = call.get("id")
            if call_id in self.results:
                text = self.results[call_id]
                text = "" if text is None else str(text)
            else:
                # 没结果 → 补占位。这就是「孤儿 tool_calls」的结构性解法
                text = INTERRUPTED_TEXT
            message: dict[str, Any] = {
                "role": "tool",
                "content": text,
                "tool_call_id": call_id,
            }
            message.update(self.result_extra.get(call_id) or {})
            out.append(message)
        return out

    def copy(self) -> "ToolCalls":
        import copy as _copy

        return _copy.deepcopy(self)

    def __repr__(self) -> str:
        return f"ToolCalls({len(self.calls)} 个调用，{len(self.results)} 个结果)"


class Revision:
    """变更计数器：列表结构或工具结果内容一改就 +1

    给 `ContextManager` 的派生缓存用 —— 缓存条目记住当时的版本号，版本变了就重算。
    这样「工具调用统计」既是 O(1) 读，又不会和 `messages` 脱节。
    """

    __slots__ = ("n",)

    def __init__(self) -> None:
        self.n = 0

    def bump(self) -> None:
        self.n += 1


class MessageList(list):
    """只接受 `Message` / `ToolCalls` 的列表 —— `ContextManager.messages` 用它

    直接往 `messages` 里塞 OpenAI 格式的 dict 是很容易犯的错（旧版本里 `messages`
    本来就是 dict 列表）。塞进去不会当场出错，而是等到下一次 `get_raw_messages()`
    才炸 `AttributeError: 'dict' object has no attribute 'to_messages'` ——
    报错位置离出错代码几十行远。这里在**写入那一刻**就拒绝，并告诉调用方该用哪个方法。

    任何结构性改动（增删改、排序、清空）都会 bump 传入的 `revision`。
    """

    def __init__(self, iterable=(), revision: Revision | None = None) -> None:
        super().__init__(iterable)
        self._revision = revision

    def _changed(self) -> None:
        if self._revision is not None:
            self._revision.bump()

    @staticmethod
    def _check(item: Any) -> None:
        if isinstance(item, (Message, ToolCalls)):
            return
        raise TypeError(
            f"messages 里只能放 Message / ToolCalls 对象，收到 {type(item).__name__}。"
            f"要添加 OpenAI 格式的 dict，请用 cm.add_messages([...]) 或 "
            f"cm.set_raw_messages([...])"
        )

    def append(self, item) -> None:
        self._check(item)
        super().append(item)
        self._changed()

    def insert(self, index, item) -> None:
        self._check(item)
        super().insert(index, item)
        self._changed()

    def extend(self, items) -> None:
        items = list(items)
        for item in items:
            self._check(item)
        super().extend(items)
        self._changed()

    def __setitem__(self, index, value) -> None:
        if isinstance(index, slice):
            value = list(value)
            for item in value:
                self._check(item)
        else:
            self._check(value)
        super().__setitem__(index, value)
        self._changed()

    def __delitem__(self, index) -> None:
        super().__delitem__(index)
        self._changed()

    def __iadd__(self, items):
        items = list(items)
        for item in items:
            self._check(item)
        result = super().__iadd__(items)
        self._changed()
        return result

    def pop(self, index=-1):
        value = super().pop(index)
        self._changed()
        return value

    def remove(self, item) -> None:
        super().remove(item)
        self._changed()

    def clear(self) -> None:
        super().clear()
        self._changed()

    def sort(self, *args, **kwargs) -> None:
        super().sort(*args, **kwargs)
        self._changed()

    def reverse(self) -> None:
        super().reverse()
        self._changed()


class ResultMap(dict):
    """`call_id -> 结果文本`。写入时 bump `revision`，让派生缓存失效。

    普通 dict 的接口都还在（`isinstance(x, dict)` 成立），只是每次写入会通知一声。
    """

    def __init__(self, initial=None, revision: Revision | None = None) -> None:
        super().__init__(initial or {})
        self._revision = revision

    def bind(self, revision: Revision | None) -> None:
        self._revision = revision

    def _changed(self) -> None:
        if self._revision is not None:
            self._revision.bump()

    def __setitem__(self, key, value) -> None:
        super().__setitem__(key, value)
        self._changed()

    def __delitem__(self, key) -> None:
        super().__delitem__(key)
        self._changed()

    def update(self, *args, **kwargs) -> None:
        super().update(*args, **kwargs)
        self._changed()

    def pop(self, *args):
        value = super().pop(*args)
        self._changed()
        return value

    def popitem(self):
        item = super().popitem()
        self._changed()
        return item

    def setdefault(self, key, default=None):
        if key not in self:
            super().__setitem__(key, default)
            self._changed()
        return self[key]

    def clear(self) -> None:
        super().clear()
        self._changed()


class ToolResultMessage(Message):
    """**游离的** tool 消息（前面没有对应的 assistant(tool_calls)）

    正常上下文里不该出现；解析时遇到就原样保留，不擅自删除用户数据。
    用 `check_pairs()` 可以查出来。
    """

    role = "tool"

    def __init__(
        self,
        content: str = "",
        *,
        tool_call_id: str | None = None,
        extra: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(content, extra=extra, meta=meta)
        self.tool_call_id = tool_call_id

    def to_messages(self) -> list[dict[str, Any]]:
        data = super().to_messages()[0]
        if self.tool_call_id is not None:
            data["tool_call_id"] = self.tool_call_id
        return [data]


class RawMessage(Message):
    """未知 role 的消息（`function` / `developer` / 各家私货），原样透传"""

    def __init__(
        self,
        role: str,
        content: str | list[dict[str, Any]] = "",
        *,
        extra: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(content, extra=extra, meta=meta)
        self.role = role


# ---------------------------------------------------------------- 解析 / 序列化


def _split_extra(raw: dict[str, Any], core: set[str]) -> dict[str, Any]:
    # 深拷贝：extra 里的值可能是嵌套结构，共享引用会让「改视图」穿透到上下文
    return {k: copy.deepcopy(v) for k, v in raw.items() if k not in core}


def _parse_one(raw: dict[str, Any]) -> Message:
    role = raw.get("role")
    # 深拷贝：content 可能是块列表，直接引用会让「改视图」穿透到上下文
    content = copy.deepcopy(raw.get("content", ""))
    extra = _split_extra(raw, _CALL_CORE_KEYS)

    if role == "system":
        return SystemMessage(content, extra=extra)
    if role == "user":
        return UserMessage(content, extra=extra)
    if role == "assistant":
        reasoning = extra.pop("reasoning_content", None)
        return AssistantMessage(content, reasoning_content=reasoning, extra=extra)
    if role == "tool":
        extra.pop("tool_call_id", None)
        return ToolResultMessage(
            "" if content is None else content,
            tool_call_id=raw.get("tool_call_id"),
            extra=extra,
        )
    return RawMessage(role or "", content, extra=extra)


def parse_messages(messages: list[dict[str, Any]]) -> list:
    """把 `list[dict]` 解析成对象列表

    遇到 `assistant(tool_calls=...)` 会把紧随其后的、`tool_call_id` 对得上的
    tool 消息一起吞进同一个 `ToolCalls` 对象。对不上的（游离 tool 消息）
    单独保留成 `ToolResultMessage`。
    """
    view: list = []
    index = 0
    total = len(messages)

    while index < total:
        raw = messages[index]
        role = raw.get("role")

        if role == "assistant" and raw.get("tool_calls"):
            calls = raw["tool_calls"]
            expected = {call.get("id") for call in calls}
            results: dict[str, str] = {}
            result_extra: dict[str, dict[str, Any]] = {}

            cursor = index + 1
            while cursor < total:
                candidate = messages[cursor]
                if candidate.get("role") != "tool":
                    break
                call_id = candidate.get("tool_call_id")
                if call_id not in expected:
                    break
                results[call_id] = candidate.get("content") or ""
                result_extra[call_id] = _split_extra(candidate, _TOOL_CORE_KEYS)
                cursor += 1

            extra = _split_extra(raw, _CALL_CORE_KEYS)
            reasoning = extra.pop("reasoning_content", None)
            view.append(
                ToolCalls(
                    copy.deepcopy(calls),
                    results,
                    content=copy.deepcopy(raw.get("content") or ""),
                    reasoning_content=reasoning,
                    result_extra=result_extra,
                    extra=extra,
                )
            )
            index = cursor
            continue

        view.append(_parse_one(raw))
        index += 1

    return view


def dump_messages(view: list) -> list[dict[str, Any]]:
    """把对象列表序列化回 `list[dict]`

    `ToolCalls` 会展开成 1 + N 条；缺结果的自动补占位文本。
    """
    messages: list[dict[str, Any]] = []
    for item in view:
        messages.extend(item.to_messages())
    return messages


def check_pairs(messages: list[dict[str, Any]]) -> list[str]:
    """检查 tool_calls 配对，返回问题描述列表（空列表 = 合法）

    这份上下文会被服务端拒绝的两类问题：
    - assistant 声明了 tool_calls，但缺对应的 tool 消息
    - tool 消息找不到对应的 assistant(tool_calls)
    """
    problems: list[str] = []
    pending: set[str] = set()

    for position, message in enumerate(messages):
        role = message.get("role")
        if role == "assistant" and message.get("tool_calls"):
            if pending:
                problems.append(
                    f"第 {position} 条：上一条 tool_calls 还有 {sorted(pending)} 没结果"
                )
            pending = {call.get("id") for call in message["tool_calls"]}
        elif role == "tool":
            call_id = message.get("tool_call_id")
            if call_id in pending:
                pending.discard(call_id)
            else:
                problems.append(f"第 {position} 条：游离的 tool 消息 {call_id!r}")
        elif pending:
            problems.append(
                f"第 {position} 条：tool_calls {sorted(pending)} 没有对应 tool 消息"
            )
            pending = set()

    if pending:
        problems.append(f"结尾：tool_calls {sorted(pending)} 没有对应 tool 消息")
    return problems
