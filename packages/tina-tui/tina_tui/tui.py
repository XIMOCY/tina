"""tina 终端界面（基于 Textual）

风格参考 opencode：深色、简洁、消息流式渲染。

特性：
- 助手正文流式渲染，推理内容与工具内容均可折叠
- 消费与渲染解耦（定时渲染泵），快速输出也不掉帧
- 自动为 Agent 注册工具确认事件（require_confirmation 工具弹出确认框）
- 上下文 token 占用与上限进度展示，超限变红警告
- 运行中动画，Escape 可打断本轮回复
- 快捷键在消息之间跳转

只依赖 `TuiMessageStore`（列表）与 `TokenCounter`（计数），界面本身不计算 token。
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any

from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.theme import Theme
from textual.widgets import (
    Collapsible,
    Header,
    Label,
    LoadingIndicator,
    Markdown,
    OptionList,
    ProgressBar,
    Static,
    TextArea,
)
from textual.widgets.option_list import Option

from tina.agent.core.state import AgentState
from tina.core import logger
from tina.utils.session_store import SessionStore, clean_title
from .balance import Balance, format_cost, parse_balance
from .context_manager import (
    TuiBlock,
    TuiMessageStore,
    _content_text,
    make_unlimited_context_manager,
)
from .token import TokenCounter

if TYPE_CHECKING:
    from tina.agent import Agent, BaseContextManager, MultimodalAgent


TINA_THEME = Theme(
    name="tina",
    primary="#e0a45e",
    secondary="#7aa2f7",
    accent="#e0a45e",
    foreground="#cbd3df",
    background="#0d0f13",
    surface="#14171d",
    panel="#1a1e26",
    boost="#232935",
    success="#9ece6a",
    warning="#e0af68",
    error="#f07178",
    dark=True,
)


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _one_line(text: Any) -> str:
    """把多行文本压成一行，合并多余空白"""
    return " ".join(str(text or "").split())


def _shorten(text: str, limit: int = 160) -> str:
    """过长文本截断并加省略号"""
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _user_round_starts(blocks: list) -> list[int]:
    """返回每条 user 消息在块列表里的下标 —— 也就是每一轮的起点

    分页按「轮」切而不是按「块」切：一轮 = 一条 user + 后面的 assistant /
    tool 块。按块切会把一轮劈成两半（上面是回答、下面是提问）。
    """
    return [i for i, block in enumerate(blocks) if block.get("role") == "user"]


def _visual_lines(text: str, width: int) -> int:
    """按显示宽度折行后算文本占多少行（显式换行也算）

    只用于估算未挂载块的高度，所以「大致接近」即可，但**不能有系统性偏差**：
    一直偏大或一直偏小会让估算高度和真实高度越差越多，窗口位置随之错位、
    视口露出空白。宽字符（中文等）按 2 列计就是为了不系统性低估。
    """
    if not text:
        return 1
    width = max(1, width)
    total = 0
    for line in text.split("\n"):
        wide = sum(1 for char in line if ord(char) > 0x2E7F)
        columns = len(line) + wide
        total += max(1, (columns + width - 1) // width)
    return max(1, total)


_TITLE_TRIM_CHARS = "「」『』\"'“”‘’#*·-—:： 　"


def _clean_generated_title(raw: Any) -> str:
    """清洗模型生成的会话标题：去引号/前缀/换行并截断"""
    text = clean_title(raw).strip(_TITLE_TRIM_CHARS)
    for prefix in ("标题：", "标题:", "title:", "title："):
        if text.lower().startswith(prefix.lower()):
            text = text[len(prefix):]
            break
    return text.strip(_TITLE_TRIM_CHARS)


def _format_timing(timing: dict[str, Any] | None) -> str:
    """把流式计时字典格式化成一行小字：耗时 / tokens / tps"""
    if not timing:
        return ""
    parts: list[str] = []

    if timing.get("duration") is not None:
        parts.append(f"耗时 {timing['duration']}s")
    if timing.get("tokens") is not None:
        parts.append(f"{timing['tokens']} tok")
    if timing.get("tps") is not None:
        parts.append(f"tps {timing['tps']}")

    return " · ".join(parts)


def _format_meta(metadata: Any) -> str:
    """把工具包的 metadata 字典压成一行 k=v；空则返回空串"""
    if not metadata or not isinstance(metadata, dict):
        return ""
    return "  ".join(f"{key}={value}" for key, value in metadata.items())


_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")


def _grab_clipboard_image() -> str | None:
    """尝试从系统剪贴板取一张图片，存成临时 PNG 并返回路径；取不到返回 None

    依赖可选的 Pillow（`pip install pillow`）；剪贴板里是图片文件路径时直接返回该路径。
    """
    try:
        from PIL import ImageGrab  # 可选依赖
    except Exception:  # noqa: BLE001 没装 Pillow 就当作不支持
        return None
    try:
        data = ImageGrab.grabclipboard()
    except Exception:  # noqa: BLE001
        return None
    if data is None:
        return None
    try:
        if isinstance(data, list):
            for item in data:
                if str(item).lower().endswith(_IMAGE_EXTS):
                    return str(item)
            return None
        path = os.path.join(
            tempfile.gettempdir(), f"tina_paste_{int(time.time() * 1000)}.png"
        )
        data.save(path, "PNG")
        return path
    except Exception:  # noqa: BLE001
        return None


def _escape_markup(text: Any) -> str:
    """彻底转义文本中的方括号，供 Rich/Textual markup 安全显示。

    `textual.markup.escape` 只转义以小写字母 / `#` / `/` / `@` 开头的方括号，
    `[MCP:pixellab]` 这类大写开头的会被当成标签，导致 markup 失衡甚至抛
    MarkupError。这里先把反斜杠翻倍，再转义所有 `[`，可安全包裹任意文本。
    """
    return str(text).replace("\\", "\\\\").replace("[", "\\[")


def _param_type(info: Any) -> str:
    """从 JSON Schema 参数定义里取出可读的类型"""
    if not isinstance(info, dict):
        return "any"
    param_type = info.get("type")
    if param_type:
        return str(param_type)
    for key in ("anyOf", "oneOf", "allOf"):
        options = info.get(key)
        if isinstance(options, list) and options:
            types: list[str] = []
            for option in options:
                option_type = _param_type(option)
                if option_type not in types:
                    types.append(option_type)
            return " | ".join(types)
    return "any"


class UserMessage(Static):
    """用户消息块

    ``queued=True`` 时显示成「排队中」：这条消息是在 Agent 输出期间提交的，
    已入队，等当前轮次结束后才会真正发出。
    """

    def __init__(self, content: str, queued: bool = False, **kwargs: Any) -> None:
        self._content = content
        super().__init__("", **kwargs)
        self.add_class("user-message")
        self.set_queued(queued)

    def set_queued(self, queued: bool) -> None:
        """切换「排队中」显示（轮次真正开始时由 _apply_block 调回来）"""
        if queued:
            self.update(
                "[dim]⏳ 排队中[/] "
                f"[bold #e0a45e]❯[/] {_escape_markup(self._content)}"
            )
            self.add_class("user-message-queued")
        else:
            self.update(f"[bold #e0a45e]❯[/] {_escape_markup(self._content)}")
            self.remove_class("user-message-queued")


class ErrorMessage(Static):
    """错误消息块"""

    def __init__(self, content: str, **kwargs: Any) -> None:
        super().__init__(f"[bold red]✗[/] {_escape_markup(content)}", markup=True, **kwargs)
        self.add_class("error-message")


class SystemMessage(Static):
    """系统 / 提示消息块"""

    def __init__(self, content: str, **kwargs: Any) -> None:
        super().__init__(_escape_markup(content), markup=True, **kwargs)
        self.add_class("system-message")


class StickyHeader(Static):
    """吸顶的折叠块标题

    当某个已展开的折叠块（思考/工具/结果）内容很长、标题被滚出视口上方时，
    由它在消息区顶部显示该块标题，点击即可折叠/展开，免去滚回顶部。
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__("", markup=True, **kwargs)
        self.add_class("sticky-header")

    def on_click(self) -> None:
        try:
            handler = getattr(self.app, "_toggle_sticky_header", None)
        except Exception:
            return
        if handler is not None:
            handler()


class Spacer(Static):
    """窗口化渲染的占位块

    ``BLANK = True`` 让 Textual 只把它渲染成空白条、不渲染子节点，
    大高度占位的渲染成本几乎为零。
    """

    BLANK = True


class ChatInput(TextArea):
    """多行输入框

    - Enter 发送，Shift+Enter / Alt+Enter 换行
    - Tab 补全 # 命令
    - 支持粘贴包含换行的多行文本
    """

    class Submitted(Message):
        """用户提交输入"""

        def __init__(self, value: str) -> None:
            self.value = value
            super().__init__()

    async def _on_key(self, event) -> None:
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            self.post_message(self.Submitted(self.text))
            return
        if event.key in ("shift+enter", "alt+enter"):
            event.stop()
            event.prevent_default()
            self.insert("\n")
            return
        if event.key == "tab":
            event.stop()
            event.prevent_default()
            complete = getattr(self.app, "complete_command", None)
            if complete is not None:
                complete(self)
            return
        if event.key == "ctrl+v":
            # 剪贴板里有图片就附加为待发送图片；否则退回普通文本粘贴
            attach = getattr(self.app, "attach_clipboard_image", None)
            if attach is not None and attach():
                event.stop()
                event.prevent_default()
                return
        await super()._on_key(event)


class ReasoningBlock(Collapsible):
    """推理内容块，可折叠"""

    def __init__(self, collapsed: bool = True, **kwargs: Any) -> None:
        self._text = Static("", classes="reasoning-text", markup=False)
        super().__init__(self._text, title="思考", collapsed=collapsed, **kwargs)
        self.add_class("reasoning-block")

    def set_block(self, block: TuiBlock) -> None:
        self._text.update(block.content)
        if block.is_streaming:
            self.title = "思考中…"
        elif block.duration is not None:
            self.title = f"思考过程 · {block.duration}s"
        else:
            self.title = "思考过程"


class MessageScroll(VerticalScroll):
    """消息滚动区：把滚动位置变化通知 App，用于粘性到底判断与吸顶标题"""

    def compose(self) -> ComposeResult:
        # 吸顶标题固定在消息区顶部，不随内容滚动（Textual 用 dock 实现）
        yield StickyHeader(id="sticky-header")
        # 窗口化渲染的上下占位（撑起未挂载块的高度）
        yield Spacer(id="spacer-top")
        yield Spacer(id="spacer-bottom")

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        try:
            app = self.app
        except Exception:
            return
        updater = getattr(app, "_update_stick", None)
        if updater is not None:
            updater(self)
        sticky = getattr(app, "_request_sticky_update", None)
        if sticky is not None:
            sticky()
        # 历史分页：滚到顶就补挂一批更早的块（先判 stick 再判位置，避免
        # 重建界面 / 程序性滚动路过顶部时误触发）
        loader = getattr(app, "_maybe_load_earlier", None)
        if loader is not None:
            loader(self)


class ResultBlock(Collapsible):
    """命令结果块，可折叠

    `markup=True` 时内容按 Rich 标记解析（用于 `#tools` 这类由我们生成、已转义的文本）；
    默认 `False`，避免命令输出里的 `[...]` 被当成标记。
    """

    def __init__(
        self, collapsed: bool = False, markup: bool = False, **kwargs: Any
    ) -> None:
        self._text = Static("", classes="result-text", markup=markup)
        super().__init__(self._text, title="结果", collapsed=collapsed, **kwargs)
        self.add_class("result-block")

    def set_block(self, block: TuiBlock) -> None:
        if block.title:
            self.title = block.title
        self._text.update(block.content)


class ToolBlock(Collapsible):
    """工具调用卡片，可折叠，展示参数与结果"""

    STATUS_LABELS = {
        "building": "构建中",
        "calling": "调用中",
        "done": "完成",
        "error": "出错",
    }

    def __init__(self, collapsed: bool = True, **kwargs: Any) -> None:
        self._args = Static("", classes="tool-args", markup=False)
        self._result = Static("", classes="tool-result", markup=False)
        super().__init__(
            self._args, self._result, title="工具", collapsed=collapsed, **kwargs
        )
        self.add_class("tool-block")

    def set_block(self, block: TuiBlock) -> None:
        name = block.tool_name or "unknown"
        status = self.STATUS_LABELS.get(block.status, block.status)
        title = f"{name} · {status}"
        if block.duration is not None:
            title += f" · {block.duration}s"
        self.title = title

        args = _stringify(block.tool_arguments).strip()
        self._args.update(f"参数：{args}" if args else "参数：-")

        result = _stringify(block.tool_result).strip()
        self._result.update(f"结果：\n{result}" if result else "结果：等待中…")


class AssistantBlock(Vertical):
    """助手正文块"""

    def __init__(self, **kwargs: Any) -> None:
        self.markdown = Markdown(classes="assistant-message")
        super().__init__(self.markdown, **kwargs)
        self.add_class("assistant-block")


class ToolArgsScreen(ModalScreen[None]):
    """查看完整工具参数的小窗口（确认时按 Ctrl+O 打开）"""

    BINDINGS = [
        Binding("escape", "close_screen", "关闭", show=False),
        Binding("q", "close_screen", "关闭", show=False),
        Binding("enter", "close_screen", "关闭", show=False),
    ]

    def __init__(self, tool_name: str, arguments: str) -> None:
        super().__init__()
        self._tool_name = tool_name
        self._arguments = arguments

    def compose(self) -> ComposeResult:
        with Vertical(id="args-dialog"):
            yield Static(f"工具参数 · {_escape_markup(self._tool_name)}", id="args-title")
            with VerticalScroll(id="args-scroll"):
                yield Static(self._arguments, id="args-body", markup=False)

    def action_close_screen(self) -> None:
        self.dismiss()


class TinaTUI(App):
    """tina 终端聊天界面"""

    CSS = """
    Screen {
        background: $background;
        color: $foreground;
    }
    Header {
        background: $panel;
        color: $accent;
        text-style: bold;
    }
    Footer {
        background: $panel;
        color: $text-muted;
    }

    #messages {
        padding: 1 2 0 2;
        scrollbar-size-vertical: 1;
        scrollbar-background: $background;
        scrollbar-color: $panel;
        scrollbar-color-hover: $boost;
    }
    #welcome {
        padding: 1 1 1 1;
        margin-bottom: 1;
        background: $surface;
        border-left: thick $accent;
    }
    .sticky-header {
        dock: top;
        display: none;
        height: 1;
        padding: 0 1;
        color: $accent;
        background: $panel;
        text-style: bold;
    }

    #status {
        height: 1;
        padding: 0 2;
        background: $panel;
    }

    #history-hint {
        height: 0;
        padding: 0 2;
        color: $text-muted;
    }
    #status-text {
        width: 1fr;
        color: $text-muted;
    }
    #token-text {
        color: $text-muted;
        margin-right: 1;
    }
    #balance-text {
        color: $text-muted;
        margin-right: 1;
    }
    #token-text.exceeded {
        color: $error;
        text-style: bold;
    }
    #token-text.warning {
        color: $warning;
    }
    #token-bar {
        width: 24;
    }
    #loading {
        width: 2;
        height: 1;
        color: $accent;
    }

    #command-hint {
        height: auto;
        max-height: 8;
        padding: 0 2;
        color: $text-muted;
        background: $surface;
        border-top: solid $panel;
    }
    #prompt {
        height: 4;
        border: round $panel;
        background: $surface;
        padding: 0 1;
    }
    #prompt:focus {
        border: round $accent;
    }

    UserMessage {
        width: 100%;
        margin-bottom: 1;
        padding: 0 1;
        color: $foreground;
        background: $boost;
        border-left: thick $accent;
    }
    Markdown.assistant-message {
        margin: 0 0 1 2;
        padding: 0 1;
    }
    AssistantBlock {
        height: auto;
        margin: 0;
        padding: 0;
    }
    #bottom-bar {
        height: 1;
        padding: 0 2;
        background: $panel;
    }
    #last-stats {
        width: 1fr;
        color: $text-disabled;
        text-style: dim;
    }
    #session-status {
        color: $text-muted;
        margin-left: 1;
    }

    ReasoningBlock {
        margin: 0 0 1 2;
        padding: 0;
        border: none;
        border-left: thick $panel;
        background: $surface;
    }
    .reasoning-text {
        color: $text-muted;
        text-style: italic;
    }

    /* 输出期间提交、正在排队等待的消息 */
    .user-message-queued {
        text-opacity: 0.55;
    }

    ToolBlock {
        margin: 0 0 1 2;
        padding: 0;
        border: none;
        border-left: thick $secondary;
        background: $surface;
    }
    .tool-args {
        color: $text-muted;
    }
    .tool-result {
        color: $foreground;
    }

    ResultBlock {
        margin: 0 0 1 0;
        padding: 0;
        border: none;
        border-left: thick $accent;
        background: $surface;
    }
    .result-text {
        color: $foreground;
    }

    .error-message {
        margin: 0 0 1 2;
        padding: 0 1;
        color: $error;
    }
    .system-message {
        margin-bottom: 1;
        padding: 0 1;
        color: $text-muted;
    }
    .jump-highlight {
        background: $boost;
    }

    #confirm-bar {
        height: auto;
        max-height: 15;
        padding: 0 2;
        background: $surface;
        border-top: thick $accent;
    }
    #confirm-question {
        color: $foreground;
        padding-top: 1;
        max-height: 10;
        overflow-y: auto;
        scrollbar-size-vertical: 1;
    }
    #confirm-options {
        height: auto;
        max-height: 5;
        margin: 1 0;
    }

    ToolArgsScreen {
        align: center middle;
    }
    #args-dialog {
        width: 80%;
        max-width: 110;
        height: auto;
        max-height: 80%;
        padding: 0 1;
        background: $surface;
        border: round $accent;
    }
    #args-title {
        padding: 0 1;
        color: $accent;
        text-style: bold;
    }
    #args-scroll {
        height: auto;
        max-height: 24;
        background: $panel;
    }
    #args-body {
        padding: 0 1;
        color: $foreground;
    }
    """

    BINDINGS = [
        Binding("ctrl+down", "jump_next", "下一条消息", priority=True),
        Binding("ctrl+up", "jump_prev", "上一条消息", priority=True),
        Binding("ctrl+end", "jump_last", "最后一条", priority=True, show=False),
        Binding("ctrl+home", "jump_first", "第一条", priority=True, show=False),
        Binding("ctrl+r", "toggle_reasoning", "折叠思考", priority=True),
        Binding("ctrl+t", "toggle_tools", "折叠工具/结果", priority=True),
        Binding("ctrl+l", "clear_view", "清空界面", priority=True, show=False),
        Binding("ctrl+o", "show_tool_args", "查看工具参数", priority=True, show=False),
        Binding("alt+v", "attach_image", "粘贴图片", priority=True, show=False),
        Binding("escape", "escape", "打断", priority=True),
    ]

    # 注意：不要叫 COMMANDS，那是 Textual 命令面板的注册表（值是 provider）
    TUI_COMMANDS = {
        "#help": "查看可用命令",
        "#tools": "查看工具包；#tools 包名 看某包工具",
        "#context": "查看当前上下文",
        "#paste": "附加图片（剪贴板，或 #paste 图片路径）",
        "#model": "查看当前模型信息",
        "#tokens": "查看 token 统计",
        "#balance": "开关余额显示（每轮结束显示本轮花费）",
        "#compact": "压缩上下文（总结并写入 system）",
        "#export": "导出本次会话为 Markdown 文件",
        "#sessions": "列出已保存的会话（可跟关键字过滤）",
        "#switch": "切换会话，如 #switch 登录重构",
        "#new": "新建会话（当前会话自动保存）",
        "#rename": "重命名当前会话，如 #rename 登录重构",
        "#delete": "删除会话，如 #delete 登录重构",
        "#clear": "清空上下文与界面",
        "#exit": "退出",
    }

    # 支持「会话名」作为参数并参与 Tab 补全的命令
    SESSION_ARG_COMMANDS = ("#switch", "#delete", "#sessions")
    # 命令提示栏里最多列出几个会话候选
    SESSION_HINT_LIMIT = 5
    # 右下角「当前对话」指示最多显示多少个字
    SESSION_LABEL_MAX = 32

    # ---- 历史分页（只挂最近若干轮，向上滚到顶再补挂）----
    #
    # 背景：Textual 没有虚拟化，整屏重排开销随挂载 widget 数线性增长
    # （实测 600 块时切会话 4.3s、滚动 21 次 3.5s）。早先试过「窗口化」——
    # 按视口动态挂/卸 widget，DOM 数量恒定——但流式追加时尾部块变化会不停
    # 触发挂载/卸载，实测在真实终端里反而更卡，已整个删掉。
    #
    # 现在的策略是**只增不减**：首屏只挂最近若干轮，用户向上滚到顶才补挂，
    # 挂过的就留着；滚回底部静置一会儿再回收。流式追加时尾部块一直在视口内，
    # 完全不触发挂载/卸载，所以不影响日常使用。
    #
    # **单位是「轮」不是「块」**：一轮 = 一条 user 消息 + 后面的 assistant /
    # tool 块。按块切会把一轮对话劈成两半（上面是回答、下面是提问），
    # 按轮切才符合直觉，提示条也才好写「还有 N 轮更早的对话」。
    HISTORY_PAGING = True
    HISTORY_INITIAL_ROUNDS = 20   # 首屏挂最近多少轮（约 2~3 屏）
    HISTORY_BATCH_ROUNDS = 10     # 每次向上补挂多少轮
    HISTORY_TRIGGER_Y = 3         # scroll_y 小于这个值算「滚到顶」
    # 用户看完历史、滚回底部后，静置多久才回收多挂的块（秒）。
    # 给个缓冲期是防「手滑滚到底又马上滚上去」——那会白卸载一次还得重建。
    HISTORY_RECLAIM_DELAY = 2.0
    # 除 TUI_COMMANDS 外，这些别名也按命令处理（在 _handle_command 里分发）
    COMMAND_ALIASES = (
        "#exit",
        "#quit",
        "#help",
        "#?",
        "#h",
        "#save",
        "#compress",
        "#summary",
    )

    COMPACT_INSTRUCTION = (
        "请你根据你过去的历史，总结你接下来需要用的信息，"
        "我们将会使用这个信息作为新的开始。"
    )

    # 关闭 Textual 自带的命令面板（默认 ctrl+p），tina 用自己的 # 命令
    ENABLE_COMMAND_PALETTE = False

    # 渲染泵间隔：界面更新与滚动统一在这里做，与 chunk 速率解耦
    PUMP_INTERVAL = 0.1
    # 流式块重渲染的最小间隔（秒）。采用增量 append 后，开销与新增内容成正比，
    # 因此只需轻微随长度放宽，长文本也能保持较顺滑的刷新。
    RENDER_INTERVAL = 0.06
    RENDER_INTERVAL_MAX = 0.2

    # 确认框内联显示参数的上限，超过则只显示提示（按 Ctrl+O 查看完整参数）
    CONFIRM_INLINE_ARGS = 200
    CONFIRM_INLINE_LINES = 4

    def __init__(
        self,
        agent: Agent | MultimodalAgent,
        max_tokens: int | None = None,
        *,
        reasoning_collapsed: bool = True,
        auto_confirm: bool = True,
        unlimited_context: bool = False,
        session_root: str | None = None,
    ) -> None:
        super().__init__()
        self.agent: Agent | MultimodalAgent = agent
        self.context = TuiMessageStore()
        self.counter = TokenCounter(max_tokens=max_tokens)
        self.reasoning_collapsed = reasoning_collapsed
        self.auto_confirm = auto_confirm
        if unlimited_context:
            self.install_context_manager(make_unlimited_context_manager(agent))

        # 会话持久化：<session_root>/.tina/chat_sessions/ 下按会话归档聊天
        self._session_root = session_root
        self._session_store: SessionStore | None = None
        self._session_id: str | None = None
        self._title_scheduled = False

        self._widgets: dict[int, Any] = {}
        self._message_widgets: list[Any] = []
        # 已挂载块 id（按显示顺序）。历史分页补挂时会往头部 insert。
        self._win_ids: list[int] = []
        # 块高度估算缓存：block_id -> ((内容长度, 宽度, 折叠), 高度)
        # 只用于补挂历史时补偿滚动位置，不参与布局。
        self._est_cache: dict[int, tuple[tuple[int, int, bool], int]] = {}
        self._spacer_top: Static | None = None
        self._spacer_bottom: Static | None = None
        # 历史分页状态：头部还有多少块没挂载 / 是否正在补挂 / 顶部提示条
        self._head_hidden = 0
        self._loading_earlier = False
        self._history_hint: Static | None = None
        self._history_hint_text = ""
        # 贴底后延迟回收的定时器（Textual Timer，可 stop）
        self._reclaim_timer: Any = None
        self._jump_index = -1
        self._busy = False
        self._confirm_future: asyncio.Future | None = None
        self._confirm_lock: asyncio.Lock | None = None
        self._pending_confirms = 0
        self._pending_tool: str | None = None
        self._pending_tool_args: str | None = None
        self._always_allow: set[str] = set()
        # 已粘贴、待随下一条消息发送的图片路径
        self._pending_images: list[str] = []
        # 输出期间提交的消息：入队等当前轮次结束后自动发送
        # 每项为 (用户块 id, 文本, 图片路径列表)
        self._queued_turns: deque[tuple[int, str, list[str]]] = deque()
        self._completion_matches: list[str] = []
        self._completion_index = 0
        self._last_render: dict[int, float] = {}
        self._stick = True

        # 渲染泵状态
        self._dirty: dict[int, TuiBlock] = {}
        self._turn_refs: dict[int, TuiBlock] = {}
        self._scroll_pending = False
        self._last_status: str | None = None

        # 吸顶标题状态
        self._sticky_pending = False
        self._sticky_target: Any = None

        # 打断 / 运行状态
        self._interrupted = False
        self._turn_worker: Any = None
        self._active_assistant: TuiBlock | None = None

        # 启动时缓存的组件引用
        self._messages: MessageScroll | None = None
        self._status_text: Label | None = None
        self._token_label: Label | None = None
        self._token_bar: ProgressBar | None = None
        self._loading: LoadingIndicator | None = None
        self._sticky: StickyHeader | None = None
        self._last_stats: Label | None = None
        # 底部「最近一条消息」的耗时文案（切换会话时要恢复）
        self._last_stats_text = ""
        self._balance_text: Label | None = None
        # 余额显示（#balance 开关）：记录上一次的余额用来算本轮花费
        self._balance_on = False
        self._balance: Balance | None = None
        self._balance_mark: float | None = None
        self._session_status: Label | None = None

        if auto_confirm:
            self._register_tool_confirmation()

    # ------------------------------------------------------------------ 生命周期

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        yield MessageScroll(id="messages")
        with Horizontal(id="status"):
            yield Label("就绪", id="status-text")
            yield LoadingIndicator(id="loading")
            yield Label("", id="token-text")
            yield Label("", id="balance-text")
            yield ProgressBar(
                total=100, show_percentage=False, show_eta=False, id="token-bar"
            )
        with Vertical(id="confirm-bar"):
            yield Static("", id="confirm-question")
            yield OptionList(id="confirm-options")
        yield Static("", id="command-hint")
        yield ChatInput(
            placeholder="输入消息，Enter 发送，Shift+Enter 换行；#help / Tab 补全，Ctrl+V 粘贴图片",
            id="prompt",
        )
        with Horizontal(id="bottom-bar"):
            yield Label("", id="last-stats")
            yield Label("", id="session-status")

    def on_mount(self) -> None:
        self._log_runtime_info()
        self._apply_theme()
        self.title = "tina"
        self.sub_title = getattr(self.agent, "name", "") or ""
        self._messages = self.query_one("#messages", MessageScroll)
        self._status_text = self.query_one("#status-text", Label)
        self._token_label = self.query_one("#token-text", Label)
        self._token_bar = self.query_one("#token-bar", ProgressBar)
        self._loading = self.query_one("#loading", LoadingIndicator)
        self._loading.display = False
        self._last_stats = self.query_one("#last-stats", Label)
        self._balance_text = self.query_one("#balance-text", Label)
        self._balance_text.display = False
        self._sticky = self.query_one("#sticky-header", StickyHeader)
        self._sticky.display = False
        self._spacer_top = self.query_one("#spacer-top", Static)
        self._spacer_bottom = self.query_one("#spacer-bottom", Static)
        self._session_status = self.query_one("#session-status", Label)
        self._render_welcome()
        self._refresh_tokens()
        self._refresh_session_status()
        self.query_one("#command-hint", Static).display = False
        self.query_one("#confirm-bar", Vertical).display = False
        self.query_one("#prompt", ChatInput).focus()
        self.set_interval(self.PUMP_INTERVAL, self._render_pump)

    def _log_runtime_info(self) -> None:
        """启动时记一行：本进程加载的是哪一版 tui.py、分页参数是什么

        Python 不会热重载——改了源码但没重启进程，跑的还是老代码。之前就是吃了
        这个亏（拿一个没重启的旧进程和新进程比性能），所以留一条可追溯的记录。
        """
        try:
            mtime = Path(__file__).stat().st_mtime
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))
            logger.info(
                f"TUI 已加载：tui.py mtime={stamp} "
                f"paging={self.HISTORY_PAGING} "
                f"initial={self.HISTORY_INITIAL} batch={self.HISTORY_BATCH} "
                f"pid={os.getpid()}"
            )
        except Exception:  # noqa: BLE001 只是日志，失败不影响运行
            pass

    def _apply_theme(self) -> None:
        try:
            self.register_theme(TINA_THEME)
            self.theme = TINA_THEME.name
        except Exception:
            pass

    def install_context_manager(self, context_manager: BaseContextManager) -> None:
        """替换 Agent 的上下文管理器，委托 `agent.set_context_manager`。

        注意：替换不会立即生效，但只有传入的实例里已有的消息会被使用。想保留
        当前历史，用 `tina_tui.make_unlimited_context_manager(agent)`。
        """
        self.agent.set_context_manager(context_manager)

    def _render_welcome(self) -> None:
        model = _escape_markup(getattr(getattr(self.agent, "llm", None), "model", "") or "")
        name = _escape_markup(getattr(self.agent, "name", "") or "tina")
        lines = [
            f"[bold #e0a45e]tina[/] [#7aa2f7]terminal[/]  [dim]{name}[/]",
        ]
        if model:
            lines.append(f"[dim]model  {model}[/]")
        # 欢迎信息放在吸顶标题之下、占位之前（有消息后会隐藏）
        self._messages_widget().mount(
            Static("\n".join(lines), id="welcome"), after=self._sticky
        )

    def _messages_widget(self) -> "MessageScroll":
        if self._messages is None:
            self._messages = self.query_one("#messages", MessageScroll)
        return self._messages

    # ------------------------------------------------------------------ 工具确认

    def _register_tool_confirmation(self) -> None:
        events = getattr(self.agent, "events", None)
        if events is None:
            return
        if events.get_tool_confirmation_handler() is not None:
            return

        @self.agent.on_tool_confirmation()
        async def _confirm(tool_name: str, tool_arguments: dict):
            allowed = await self._ask_tool_confirmation(tool_name, tool_arguments)
            if not allowed:
                block = self.context.add_error(
                    f"工具「{tool_name}」被用户拒绝使用"
                )
                self._sync_block(block)
                return (False, f"用户拒绝使用工具「{tool_name}」")
            return (True, "用户允许")

    async def _ask_tool_confirmation(self, tool_name: str, tool_arguments: Any) -> bool:
        if not self.is_running:
            return True
        # 多个工具（尤其并发同名工具）会同时请求确认，必须串行化，
        # 否则后来的确认会覆盖 _confirm_future，导致前面的调用永远等下去。
        if self._confirm_lock is None:
            self._confirm_lock = asyncio.Lock()
        self._pending_confirms += 1
        try:
            async with self._confirm_lock:
                if tool_name in self._always_allow:
                    return True

                loop = asyncio.get_running_loop()
                self._confirm_future = loop.create_future()
                self._pending_tool = tool_name
                self._show_confirm_bar(tool_name, tool_arguments)
                try:
                    return await self._confirm_future
                finally:
                    self._confirm_future = None
                    self._pending_tool = None
                    self._hide_confirm_bar()
                    self.query_one("#prompt", ChatInput).focus()
        finally:
            self._pending_confirms -= 1

    def _show_confirm_bar(self, tool_name: str, tool_arguments: Any) -> None:
        bar = self.query_one("#confirm-bar", Vertical)
        question = self.query_one("#confirm-question", Static)
        args = _stringify(tool_arguments).strip()
        self._pending_tool_args = args or None

        header = f"允许执行工具 [b]{_escape_markup(tool_name)}[/] 吗？"
        if not args:
            text = header
        elif (
            len(args) <= self.CONFIRM_INLINE_ARGS
            and args.count("\n") < self.CONFIRM_INLINE_LINES
        ):
            text = f"{header}\n[dim]{_escape_markup(args)}[/]"
        else:
            # 参数过长时不内联显示，避免把下面的选项挤出可见区
            text = f"{header}\n[dim]参数较长，按 Ctrl+O 查看完整参数[/]"

        queued = self._pending_confirms - 1
        if queued > 0:
            text += f"\n[dim]还有 {queued} 个工具调用等待确认[/]"
        question.update(text)

        options = self.query_one("#confirm-options", OptionList)
        options.clear_options()
        options.add_options(
            [
                Option("允许一次", id="allow"),
                Option("始终允许此工具", id="always"),
                Option("拒绝", id="deny"),
            ]
        )
        options.highlighted = 0
        bar.display = True
        options.focus()

    def _hide_confirm_bar(self) -> None:
        self._pending_tool_args = None
        self.query_one("#confirm-bar", Vertical).display = False

    @on(OptionList.OptionSelected, "#confirm-options")
    def _on_confirm_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        option_id = event.option_id
        if option_id == "always" and self._pending_tool:
            self._always_allow.add(self._pending_tool)
        future = self._confirm_future
        if future is not None and not future.done():
            future.set_result(option_id != "deny")

    def action_show_tool_args(self) -> None:
        """查看当前待确认工具的完整参数（小窗口）"""
        if not self._pending_tool_args or isinstance(self.screen, ToolArgsScreen):
            return
        self.push_screen(
            ToolArgsScreen(self._pending_tool or "工具", self._pending_tool_args)
        )

    def action_escape(self) -> None:
        """Escape：参数窗/确认框在则关闭，否则打断本轮回复"""
        if isinstance(self.screen, ToolArgsScreen):
            self.screen.dismiss()
            return
        future = self._confirm_future
        if future is not None and not future.done():
            future.set_result(False)
            return
        if self._busy and not self._interrupted:
            self._interrupt_turn()

    def _interrupt_turn(self) -> None:
        self._interrupted = True
        self._set_status("正在打断…")
        worker = self._turn_worker
        if worker is not None:
            worker.cancel()

    # ------------------------------------------------------------------ 输入与命令

    @on(TextArea.Changed, "#prompt")
    def _on_input_changed(self, event: TextArea.Changed) -> None:
        self._update_command_hint(event.text_area.text)

    @on(ChatInput.Submitted)
    async def _on_input_submitted(self, event: ChatInput.Submitted) -> None:
        text = event.value.strip()
        self.query_one("#prompt", ChatInput).clear()
        self._hide_command_hint()
        if not text:
            return
        # 用户主动发送/执行命令时，重新贴回底部跟随输出
        self._stick = True
        if text.startswith("#") and self._looks_like_command(text):
            await self._handle_command(text)
            return
        images = self._pending_images
        self._pending_images = []
        if self._busy:
            # 输出期间提交：入队，先渲染成「排队中」，当前轮次结束后自动发送
            block = self.context.add_user(text, queued=True)
            self._mark_dirty(block)
            self._request_scroll()
            self._queued_turns.append((block.id, text, images))
            self.notify(
                f"已入队（第 {len(self._queued_turns)} 条），"
                "当前回复结束后自动发送；Esc 可打断当前回复",
                severity="information",
            )
            return
        self._turn_worker = self._run_turn(text, images)

    def _looks_like_command(self, text: str) -> bool:
        """首个 token 是已知命令/别名才算命令，否则当普通消息。

        这样 Markdown 标题（``# 标题``）、``## xxx`` 或拼错的 ``#foo`` 不会被吞掉。
        """
        parts = text.split(maxsplit=1)
        if not parts:
            return False
        head = parts[0].lower()
        return head in self.TUI_COMMANDS or head in self.COMMAND_ALIASES

    def attach_image(self, path: str | None = None) -> bool:
        """把一张图片附加到下一条消息；``path`` 为空时取系统剪贴板

        ``path`` 也接受带引号的写法（``#paste "C:\\a b\\x.png"``），方便拖拽文件
        进终端后直接粘路径。成功返回 True。
        """
        if path:
            path = path.strip().strip('"').strip("'")
            if not os.path.isfile(path):
                self.notify(f"找不到文件：{path}", severity="warning")
                return False
        else:
            path = _grab_clipboard_image()
            if not path:
                self.notify(
                    "剪贴板里没有图片（或未安装 Pillow）。"
                    "也可以用 #paste 图片路径",
                    severity="warning",
                )
                return False
        self._pending_images.append(path)
        self.notify(
            f"已附加图片：{os.path.basename(path)}"
            f"（待发送 {len(self._pending_images)} 张）"
        )
        return True

    def attach_clipboard_image(self) -> bool:
        """把系统剪贴板里的图片附加到下一条消息；成功返回 True"""
        return self.attach_image()

    def action_attach_image(self) -> None:
        """快捷键入口（Alt+V）：终端吞掉 Ctrl+V 时的替代方案"""
        self.attach_image()

    def _agent_stream(self, instruction: str, images: list[str] | None):
        """按是否带图片选择预测入口：多模态 Agent 用 image=，普通 Agent 忽略"""
        if images:
            try:
                return self.agent.apredict(instruction=instruction, image=images)
            except TypeError:
                self.notify("当前 Agent 不支持图片输入，已忽略图片", severity="warning")
        return self.agent.apredict(instruction=instruction)

    async def _handle_command(self, command: str) -> None:
        text = command.strip()
        cmd = text.lower()
        parts = text.split(maxsplit=1)
        head = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""
        if head in ("#export", "#save"):
            self._export_session(arg)
        elif cmd in ("#exit", "#quit"):
            self.exit()
        elif cmd in ("#help", "#?", "#h"):
            self._show_help()
        elif head == "#tools":
            self._show_tools(arg)
        elif cmd == "#model":
            self._show_model()
        elif cmd == "#tokens":
            self._show_tokens()
        elif cmd == "#balance":
            await self._toggle_balance()
        elif cmd == "#clear":
            await self.action_clear_view()
            self._result("提示", "已清空上下文与界面")
        elif cmd == "#context":
            self._show_context()
        elif head == "#paste":
            self.attach_image(arg)
        elif head == "#sessions":
            self._show_sessions(arg)
        elif head == "#switch":
            await self._switch_session(arg)
        elif head == "#new":
            await self._new_session(arg)
        elif head == "#rename":
            self._rename_session(arg)
        elif head == "#delete":
            await self._delete_session(arg)
        elif cmd in ("#compact", "#compress", "#summary"):
            if self._busy:
                self.notify("正在回复中，Esc 可打断，请稍候。", severity="warning")
            else:
                self._turn_worker = self._compact_context()
        else:
            self._result("提示", f"未知命令：{command}\n输入 #help 查看可用命令")

    def _result(
        self,
        title: str,
        content: str,
        collapsed: bool = False,
        markup: bool = False,
    ) -> None:
        block = self.context.add_result(
            title, content, collapsed=collapsed, markup=markup
        )
        self._sync_block(block)

    def _notice(self, text: str) -> None:
        self._result("提示", text)

    def _show_help(self) -> None:
        lines = [
            "[bold]可用命令[/]   [dim]Enter 发送 · Tab 补全 · #paste / Alt+V 粘贴图片[/]",
            "",
        ]
        for name, desc in self.TUI_COMMANDS.items():
            lines.append(f"[bold cyan]{name:<10}[/] [dim]{desc}[/]")
        lines += [
            "",
            "[bold]快捷键[/]",
            "[dim]Ctrl+↑/↓ 跳转消息 · Ctrl+R 折叠思考 · Ctrl+T 折叠工具/结果 · "
            "Ctrl+O 查看工具参数 · Ctrl+L 清屏 · Esc 打断[/]",
        ]
        self._result("帮助", "\n".join(lines), markup=True)

    def _show_context(self) -> None:
        self.context.commit()
        blocks = self.context.get_blocks()
        lines = [f"{b.role}: {len(b.content)} 字" for b in blocks] or ["（空）"]
        self._result("当前上下文", "\n".join(lines))

    # ------------------------------------------------------------------ 会话管理

    @property
    def session_store(self) -> SessionStore:
        """当前项目的会话仓库（惰性创建，指向 ``.tina/chat_sessions``）"""
        if self._session_store is None:
            self._session_store = SessionStore(root=self._session_root_path())
        return self._session_store

    def _session_root_path(self) -> str:
        """会话文件放在哪里：显式指定 > Agent 上下文管理器的 root > 当前目录"""
        if self._session_root:
            return self._session_root
        root = getattr(getattr(self.agent, "context_manager", None), "root", None)
        return root or os.getcwd()

    def _agent_messages(self) -> list[dict[str, Any]]:
        """Agent 当前的模型消息（落盘与恢复都用它）"""
        context_manager = getattr(self.agent, "context_manager", None)
        if context_manager is None:
            return []
        try:
            return [m for m in context_manager.get_messages() if isinstance(m, dict)]
        except Exception:  # noqa: BLE001 读取失败不该让界面崩溃
            return []

    def _ensure_session(self) -> str:
        """返回当前会话 id；没有就新建一个

        不读取任何磁盘「当前会话」指针：每次打开都是全新对话，会话只在真正开始
        对话时才落盘（见 ``_persist_session``）。
        """
        store = self.session_store
        if self._session_id and store.exists(self._session_id):
            return self._session_id
        self._session_id = store.create(messages=self._agent_messages())
        return self._session_id

    def _has_conversation(self) -> bool:
        """Agent 上下文里是否已有真正的对话（user/assistant/tool）"""
        return any(
            message.get("role") in ("user", "assistant", "tool")
            for message in self._agent_messages()
        )

    def _persist_session(self) -> None:
        """把 Agent 当前消息写回会话文件；只有真正开始对话才落盘

        还没有会话、也还没有对话内容时直接跳过——这样刚打开或 ``#switch`` /
        ``#new`` 不会凭空多出一个空会话。
        """
        if self._session_id is None and not self._has_conversation():
            return
        try:
            session_id = self._ensure_session()
            # 同时保存渲染块快照：恢复后保留思考/工具耗时与助手 timing
            self.session_store.save(
                session_id,
                self._agent_messages(),
                blocks=self.context.dump_snapshot(),
            )
            self._refresh_session_status()
        except (OSError, ValueError) as error:
            self._notice(f"会话保存失败：{error}")

    def _session_label_text(self) -> str:
        """右下角「当前对话」文字：无 / 标题 / id"""
        if not self._session_id:
            return "无"
        meta = self.session_store.get_meta(self._session_id)
        if meta is None or not meta.title:
            return self._session_id
        return meta.title

    def _refresh_session_status(self) -> None:
        """刷新右下角的当前对话指示"""
        label = self._session_status
        if label is None:
            return
        text = _shorten(self._session_label_text(), self.SESSION_LABEL_MAX)
        label.update(_escape_markup(text))

    def _load_messages_into_agent(self, messages: list[dict[str, Any]]) -> None:
        """把消息写进 Agent 的上下文管理器"""
        context_manager = getattr(self.agent, "context_manager", None)
        if context_manager is None:
            return
        try:
            context_manager.set_messages(list(messages))
            # Agent 缓存了初始化时的 messages 引用，这里同步，否则 get_messages()
            # 会返回上一个会话（运行时用 context_manager，故聊天本身不受影响）
            if hasattr(self.agent, "messages"):
                self.agent.messages = context_manager.get_messages()
        except Exception as error:  # noqa: BLE001
            self._notice(f"加载会话失败：{error}")

    def _reset_agent_messages(self) -> None:
        """清空对话消息但保留系统提示（新建 / 删除当前会话后调用）"""
        system: list[dict[str, Any]] = []
        for message in self._agent_messages():
            if message.get("role") == "system":
                system.append(message)
        self._load_messages_into_agent(system)

    async def _restore_view(self, blocks: list | None = None) -> None:
        """重建界面（切换 / 新建会话后调用）

        有渲染块快照时按快照原样恢复（保留耗时/timing）；否则从模型消息重建。
        """
        if blocks:
            self.context.load_snapshot(blocks)
        else:
            self.context.load_messages(self._agent_messages())
        # 历史请求的 usage 属于上一个会话，重建后先归零
        self.counter.reset()
        self._widgets.clear()
        self._message_widgets.clear()
        self._est_cache.clear()
        self._last_render.clear()
        self._dirty.clear()
        self._turn_refs.clear()
        self._jump_index = -1
        self._queued_turns.clear()
        self._active_assistant = None
        # 切换 / 新建后默认跟随底部
        self._stick = True
        # 重建期间禁止分页触发：此时 scroll_y 恒为 0，会被 _maybe_load_earlier
        # 误判成「用户滚到顶」，一挂载就疯狂补挂。刷新后再放开（_resume_paging）。
        self._loading_earlier = True
        await self._clear_messages()
        self.context.commit()
        # 历史分页：只挂最近 HISTORY_INITIAL_ROUNDS 轮，向上滚到顶再补挂；
        # 分页关掉时退回「全部挂载」（长会话切换会很慢）。
        blocks = self.context.get_blocks()
        rounds = _user_round_starts(blocks)
        if self._paging_enabled() and len(rounds) > self.HISTORY_INITIAL_ROUNDS:
            cut_round = len(rounds) - self.HISTORY_INITIAL_ROUNDS
            mounted = blocks[rounds[cut_round] :]
            self._head_hidden = cut_round
        else:
            mounted = blocks
            self._head_hidden = 0
        for block in mounted:
            await self._sync_block_async(block)
        self._update_history_hint()
        # 此刻布局还没算完，max_scroll_y 还是旧值；等刷新后再确认一次到底
        self._scroll_pending = False
        self._request_scroll()
        # 底部 token 占用 / 整轮统计恢复成该会话最后的状态（快照里存着）
        self._restore_bottom_stats()
        self._refresh_tokens()
        # 布局刷新完再放开分页（避开 scroll_y 从 0 归位到底部的那一拍）
        self.call_after_refresh(self._resume_paging)

    def _resume_paging(self) -> None:
        """重建界面后恢复分页触发"""
        self._loading_earlier = False

    def _restore_bottom_stats(self) -> None:
        """把底部的 token 占用与整轮统计恢复成该会话最后的状态

        这两项都随渲染块快照一起存了（`usage` / `timing`），切换会话后不该是空的。
        注意 `timing` 是单次 LLM 请求的计时，而实时运行时底部显示的是「整轮」统计，
        所以恢复出来的数字可能和切走前略有出入——但比空白好，也更贴近这条消息本身。
        """
        self.counter.reset()
        self._set_last_stats("")
        for block in reversed(self.context.get_blocks()):
            if self.counter.calls == 0:
                usage = block.get("usage")
                if usage:
                    self.counter.add_usage(usage)
            if not self._last_stats_text:
                timing = block.get("timing")
                if timing:
                    self._set_last_stats(_format_timing(timing))
            if self.counter.calls and self._last_stats_text:
                break

    # ------------------------------------------------------------------ 历史分页

    def _paging_enabled(self) -> bool:
        """历史分页是否生效（关掉后退回「全部挂载」的老行为）"""
        return self.HISTORY_PAGING

    def _update_history_hint(self) -> None:
        """更新顶部「还有 N 轮更早的对话」提示条；没有未挂载的轮就收成 0 高"""
        hint = self._history_hint
        if hint is None:
            return
        if self._head_hidden <= 0:
            text = ""
            height = 0
        else:
            text = f"↑ 还有 {self._head_hidden} 轮更早的对话，向上滚动加载"
            height = 1
        self._history_hint_text = text
        try:
            hint.update(text)
            hint.styles.height = height
        except Exception:  # noqa: BLE001 提示条只是装饰，坏了不该影响主流程
            pass

    #: 消息区里不是「消息块」的固定成员（吸顶标题 / 占位 / 分页提示 / 欢迎信息）
    _NON_BLOCK_IDS = (
        "sticky-header",
        "spacer-top",
        "history-hint",
        "spacer-bottom",
        "welcome",
    )

    def _first_mounted_message(self) -> Any:
        """当前挂在消息区里的第一个**消息块** widget

        跳过吸顶标题、上下占位、分页提示条和欢迎信息 —— 欢迎信息在 DOM 里一直
        存在（有消息后只是隐藏），不排除的话补挂的块会被插到它前面。
        """
        try:
            for child in self._messages_widget().children:
                if getattr(child, "id", None) in self._NON_BLOCK_IDS:
                    continue
                return child
        except Exception:  # noqa: BLE001 还没挂好
            return None
        return None

    def _maybe_load_earlier(self, scroll: "MessageScroll") -> None:
        """滚动回调：滚到顶且还有未挂载的历史时，触发补挂一批

        只做判定与派发，实际挂载在 ``_load_earlier`` 里异步做（挂几十个块 +
        Markdown 渲染要花时间，不能卡在滚动回调里）。
        """
        if not self._paging_enabled():
            return
        if self._head_hidden <= 0 or self._loading_earlier:
            return
        # 消息区还在重建（占位没挂上）时不能补挂：mount(before=...) 需要锚点有父节点
        try:
            if (
                self._spacer_bottom is None
                or self._spacer_bottom not in self._messages_widget().children
            ):
                return
        except Exception:  # noqa: BLE001
            return
        try:
            if scroll.scroll_y > self.HISTORY_TRIGGER_Y:
                return
            # 跟随底部（正常流式输出）时不该加载历史。唯一例外是内容根本没超过
            # 一屏（max_scroll_y == 0）——那种情况永远滚不动，必须自动补挂，
            # 否则首屏之后的历史就再也看不到了。
            if self._stick and scroll.max_scroll_y > 0:
                return
        except Exception:  # noqa: BLE001
            return
        self._loading_earlier = True
        self.run_worker(self._load_earlier(), group="history", exclusive=False)

    async def _load_earlier(self) -> None:
        """把紧邻的一批「轮」挂到消息区最前面，并让视口里的内容保持不动

        ★ 滚动锚定分两步：
        1. **先按估算高度补一次** —— 这一帧看起来不乱；
        2. **等布局出来再用锚点 widget 的真实坐标精修** —— 只靠估算会系统性
           偏小（Markdown 的段落间距没算进去），实测每补一批往下漂 40 行左右，
           几批之后就「滚回底部」了。

        精修走 ``call_after_refresh``，它确实会在用户可能已经滚动之后才执行；
        但这里只是把「补挂前视口顶部那个块」放回原位，用户没滚就是无感的，
        而且精修里会检查「用户是不是已经自己滚远了」，远了就放弃。
        """
        try:
            blocks = self.context.get_blocks()
            rounds = _user_round_starts(blocks)
            take = min(self.HISTORY_BATCH_ROUNDS, self._head_hidden)
            if take <= 0 or not rounds:
                return
            start_round = self._head_hidden - take
            # 已挂载的第一块 = 第 _head_hidden 轮的起点
            mounted_start = (
                rounds[self._head_hidden]
                if self._head_hidden < len(rounds)
                else len(blocks)
            )
            batch = blocks[rounds[start_round] : mounted_start]
            if not batch:
                return

            scroll = self._messages_widget()
            # 锚点必须还在 DOM 里（重建过程中会换新的占位对象）
            if self._spacer_bottom is None or self._spacer_bottom not in scroll.children:
                return
            anchor = self._first_mounted_message()

            # 补挂前锚点的屏幕 y —— 补挂后它会被往下推，位移量就是「插入的高度」。
            # 用屏幕位移比用内容坐标稳：不用管 content_region 怎么算的。
            anchor_screen_y = None
            scroll_y_before = scroll.scroll_y
            if anchor is not None:
                try:
                    anchor_screen_y = anchor.region.y
                except Exception:  # noqa: BLE001 还没布局
                    anchor_screen_y = None

            # 先算补偿高度：此时这些块还没挂载，走估算路径
            added = sum(self._block_height(block.id) for block in batch)

            # 倒序插到 anchor 之前，插完顺序就是 batch[0] .. batch[-1] .. anchor
            # 注意别覆盖 anchor —— 后面精修要拿它当参照物
            insert_before = anchor
            for block in reversed(batch):
                widget = self._widgets.get(block.id)
                if widget is None:
                    widget = self._create_widget(block)
                    self._widgets[block.id] = widget
                if insert_before is not None and insert_before in scroll.children:
                    scroll.mount(widget, before=insert_before)
                else:
                    scroll.mount(widget, before=self._spacer_bottom)
                insert_before = widget
                self._win_ids.insert(0, block.id)
                self._message_widgets.insert(0, widget)

            # 全部挂好再填内容：Markdown 渲染是异步的，攒着一起 await 更省
            for block in batch:
                pending = self._apply_block(block)
                if pending is not None:
                    await pending

            self._head_hidden = start_round
            self._update_history_hint()

            # ★ 不手动补偿 scroll_y：实测 Textual 在内容/布局变化时会自己调整
            # scroll_y（插到前面时视口位置基本保持），再手动加一次就是双重补偿，
            # 视口会直接冲到最底下。这里只做一件事——等布局稳定后，用锚点的真实
            # 屏幕位移把残余偏差抹平（Textual 调对了 delta 就接近 0，不动作）。
            if anchor is not None and anchor_screen_y is not None:
                self.call_after_refresh(
                    self._pin_anchor, scroll, anchor, anchor_screen_y
                )
        except Exception as error:  # noqa: BLE001 补挂失败不该让界面崩
            logger.warning("加载更早的消息失败：%s", error)
        finally:
            self._loading_earlier = False

    def _pin_anchor(
        self, scroll: Any, anchor: Any, anchor_screen_y: float, tries: int = 0
    ) -> None:
        """把 ``anchor`` 放回它在屏幕上的原位置（补挂后跑一次）

        原理：内容在前面插了 N 行，锚点的屏幕 y 就往下挪 N 行；把 ``scroll_y``
        加同样的量，锚点就回到原位。用真实布局坐标，不受高度估算误差影响。

        为什么要 ``tries`` 重试：Textual 的布局不是一次算完的 —— 第一次刷新时
        ``max_scroll_y`` 还停在中间值，等再一拍才长到位，只修一次会差 20 行左右。
        这里最多补三次，每次都会重新量锚点的真实位置。
        """
        try:
            if not anchor.is_mounted:
                return
            delta = anchor.region.y - anchor_screen_y
        except Exception:  # noqa: BLE001 未布局/已卸载
            return
        if abs(delta) < 0.5:
            return
        scroll.scroll_to(y=scroll.scroll_y + delta, animate=False)
        if tries < 2:
            self.call_after_refresh(
                self._pin_anchor, scroll, anchor, anchor_screen_y, tries + 1
            )

    # ------------------------------------------------------------------ 回收

    def _schedule_reclaim(self) -> None:
        """贴底后起一个延迟回收（期间用户又往上翻就取消）"""
        if not self._paging_enabled():
            return
        # 判断「挂着的轮数是否超过基线」——不能用 _head_hidden，它只表示
        # 「还有多少轮没挂」，全挂载时是 0 但可能有很多可回收的块。
        rounds = _user_round_starts(self.context.get_blocks())
        if len(rounds) - self._head_hidden <= self.HISTORY_INITIAL_ROUNDS:
            return  # 本来就在基线，不用回收
        self._cancel_reclaim()
        try:
            self._reclaim_timer = self.set_timer(
                self.HISTORY_RECLAIM_DELAY, self._reclaim_earlier, name="history-reclaim"
            )
        except Exception:  # noqa: BLE001 定时器起不来不影响使用
            self._reclaim_timer = None

    def _cancel_reclaim(self) -> None:
        timer = self._reclaim_timer
        self._reclaim_timer = None
        if timer is None:
            return
        try:
            timer.stop()
        except Exception:  # noqa: BLE001
            pass

    def _reclaim_earlier(self) -> None:
        """回收多挂的块：只保留最近 HISTORY_INITIAL_ROUNDS 轮，更早的卸掉

        只在「贴底静置」时执行，所以卸载发生在视口上方，不会跳动。
        卸载的块会从 ``_widgets`` 里一并删掉 —— 留着的话 ``_ensure_widget``
        会以为它还在、跳过重新挂载，块就变空白了。代价是再次上翻要重建
        （Markdown 重新渲染，手动展开的折叠状态回到默认）。
        """
        self._reclaim_timer = None
        if not self._paging_enabled() or not self._stick or self._loading_earlier:
            return
        blocks = self.context.get_blocks()
        rounds = _user_round_starts(blocks)
        if len(rounds) <= self.HISTORY_INITIAL_ROUNDS:
            return
        keep_from_round = len(rounds) - self.HISTORY_INITIAL_ROUNDS
        # ★ 保留的内容必须超过一屏，否则回收完立刻又满足「内容不足一屏 → 自动补挂」
        # 的条件，变成「回收 → 补挂 → 回收」的来回抖（实测会稳定在基线 + 一批）。
        try:
            viewport = max(1, self._messages_widget().size.height)
        except Exception:  # noqa: BLE001
            viewport = 20
        need = viewport * 1.2
        while keep_from_round > 0:
            tail = blocks[rounds[keep_from_round] :]
            if sum(self._block_height(b["id"]) for b in tail) >= need:
                break
            keep_from_round -= 1
        keep_count = len(blocks) - rounds[keep_from_round]
        if len(self._win_ids) <= keep_count:
            return

        drop = len(self._win_ids) - keep_count
        drop_ids = self._win_ids[:drop]
        for block_id in drop_ids:
            widget = self._widgets.pop(block_id, None)
            if widget is None:
                continue
            if widget in self._message_widgets:
                self._message_widgets.remove(widget)
            try:
                widget.remove()
            except Exception:  # noqa: BLE001 已经不在 DOM 里就跳过
                pass
            # 这些缓存留着只会占内存，顺手清掉
            self._dirty.pop(block_id, None)
            self._last_render.pop(block_id, None)
            self._est_cache.pop(block_id, None)

        self._win_ids = self._win_ids[drop:]
        self._head_hidden = keep_from_round
        self._update_history_hint()
        # 卸载后内容变短，贴底位置要重新对齐一次
        self._scroll_to_bottom(self._messages_widget())

    def _show_sessions(self, keyword: str = "") -> None:
        metas = self.session_store.find(keyword)
        if not metas:
            text = f"没有匹配「{keyword}」的会话" if keyword else "还没有任何会话"
            self._result("会话", text)
            return
        current = self._session_id
        lines = []
        for index, meta in enumerate(metas, 1):
            mark = "●" if meta.id == current else " "
            lines.append(f"{mark} {index}. {meta.id}  {meta.display_title}")
        self._result("会话", "\n".join(lines))

    async def _switch_session(self, query: str) -> None:
        store = self.session_store
        if not query:
            self._show_sessions()
            return
        meta = store.resolve(query)
        if meta is None:
            self._result("会话", f"没有找到匹配「{query}」的会话（用 #sessions 查看列表）")
            return
        if meta.id == self._session_id:
            self._result("会话", f"已经在会话「{meta.display_title}」中")
            return

        self._persist_session()
        self._load_messages_into_agent(store.get_messages(meta.id))
        self._session_id = meta.id
        # 老会话只在还没有名字时补一个自动标题
        self._title_scheduled = bool(meta.title)
        await self._restore_view(store.get_blocks(meta.id))
        self._set_status("就绪")
        self._refresh_session_status()
        self._result("会话", f"已切换到「{meta.display_title}」({meta.id})")

    async def _new_session(self, title: str = "") -> None:
        self._persist_session()
        store = self.session_store
        session_id = store.create(messages=[], title=title)
        self._session_id = session_id
        self._title_scheduled = bool(title)
        self._reset_agent_messages()
        await self._restore_view()
        self._set_status("就绪")
        self._refresh_session_status()
        self._result("会话", f"已新建会话「{clean_title(title) or '（未命名）'}」({session_id})")

    def _rename_session(self, title: str) -> None:
        title = title.strip()
        if not title:
            self._result("会话", "用法：#rename 新的会话名")
            return
        if self._session_id is None:
            self._result("会话", "还没有会话，先发一条消息再重命名")
            return
        self._persist_session()
        meta = self.session_store.rename(self._session_id, title)
        if meta is None:
            self._result("会话", "当前会话不存在，无法重命名")
            return
        self._refresh_session_status()
        self._result("会话", f"已重命名为「{meta.display_title}」")

    async def _delete_session(self, query: str) -> None:
        store = self.session_store
        if not query:
            self._result("会话", "用法：#delete <会话名或 id>（用 #sessions 查看列表）")
            return
        matches = store.find(query)
        if not matches:
            self._result("会话", f"没有找到匹配「{query}」的会话")
            return
        if len(matches) > 1:
            lines = [f"{m.id}  {m.display_title}" for m in matches[:10]]
            self._result(
                "会话",
                f"「{query}」匹配到多个会话，请用更精确的 id：\n" + "\n".join(lines),
            )
            return

        meta = matches[0]
        if not store.delete(meta.id):
            self._result("会话", f"删除失败：{meta.id}")
            return
        if meta.id == self._session_id:
            # 删掉的是当前会话：清空上下文与界面，下次聊天会自动新建
            self._session_id = None
            self._title_scheduled = False
            self._reset_agent_messages()
            await self._restore_view()
            self._set_status("就绪")
        self._refresh_session_status()
        self._result("会话", f"已删除会话「{meta.display_title}」({meta.id})")

    def _schedule_session_title(self) -> None:
        """首轮对话结束后让模型给会话起个名字（每个会话只做一次）"""
        if self._title_scheduled:
            return
        session_id = self._session_id
        if not session_id:
            return
        self._title_scheduled = True
        meta = self.session_store.get_meta(session_id)
        if meta is not None and meta.is_custom_title:
            return  # 用户自己命名过，不覆盖
        self._generate_session_title(session_id)

    @work(exclusive=False, group="session-title")
    async def _generate_session_title(self, session_id: str) -> None:
        """后台用模型生成标题；失败或会话已切走就静默放弃"""
        llm = getattr(self.agent, "llm", None)
        prompt = self._title_prompt()
        if llm is None or not prompt:
            return
        try:
            reply = await llm.apredict(
                input_text=prompt, stream=False, temperature=0.3, max_tokens=32
            )
        except Exception:  # noqa: BLE001 起名失败不影响聊天
            return
        raw = reply.get("content") if isinstance(reply, dict) else reply
        title = _clean_generated_title(raw)
        if not title:
            return
        store = self.session_store
        if self._session_id == session_id and store.exists(session_id):
            store.set_auto_title(session_id, title)
            self._refresh_session_status()

    def _title_prompt(self) -> str:
        """用首条用户输入与首个助手回复拼起名提示"""
        user_text = ""
        assistant_text = ""
        for message in self._agent_messages():
            text = _content_text(message.get("content")).strip()
            if not text:
                continue
            role = message.get("role")
            if role == "user" and not user_text:
                user_text = text
            elif role == "assistant" and user_text and not assistant_text:
                assistant_text = text
                break
        if not user_text:
            return ""
        snippet = f"用户：{user_text[:400]}"
        if assistant_text:
            snippet += f"\n助手：{assistant_text[:400]}"
        return (
            "根据下面的对话内容，给这段对话起一个简短的中文标题。"
            "要求：不超过 12 个字，不要引号、不要标点、不要解释，只输出标题本身。\n\n"
            + snippet
        )

    def _show_tools(self, pack: str = "") -> None:
        """两段式：#tools 先列工具包（名称/metadata/工具数），#tools 包名 再看包内工具"""
        tools = getattr(self.agent, "tools", None)
        if tools is None:
            self._result("工具", "当前 Agent 没有工具")
            return

        bundles = self._all_bundles()
        direct = list(getattr(tools, "_direct_tools", []) or [])

        if pack:
            target = self._find_tool_bundle(pack)
            if target is None:
                self._result(
                    "工具", f"没有找到工具包「{pack}」（用 #tools 查看列表）"
                )
                return
            self._show_bundle_tools(target)
            return

        if not bundles:
            # 没有子包：直接列出全部工具
            self._show_bundle_tools(tools)
            return

        lines: list[str] = []
        if direct:
            lines.append(f"[bold]· 直属工具[/]  [dim]{len(direct)} 个[/]")
        for bundle in bundles:
            name = bundle.instance_name or "（未命名）"
            meta = _format_meta(bundle.metadata)
            line = (
                f"[bold #7aa2f7]{_escape_markup(name)}[/]  "
                f"[dim]{len(bundle.tools)} 个工具[/]"
            )
            if meta:
                line += f"  [dim]{_escape_markup(meta)}[/]"
            lines.append(line)
        lines.append("")
        lines.append("[dim]· #tools <包名> 查看某个包的工具（Tab 可补全包名）[/]")
        self._result(f"工具包（{len(bundles)}）", "\n".join(lines), markup=True)

    def _all_bundles(self) -> list:
        """顶层子工具包；MCP 未合并或合并的是空包时，从客户端实时补一份，保证能显示"""
        tools = getattr(self.agent, "tools", None)
        bundles = list(getattr(tools, "_sub_bundles", []) or []) if tools else []
        mcp = getattr(self.agent, "mcp_client", None)
        if mcp is not None:
            merged = [b for b in bundles if (b.instance_name or "") == "mcp"]
            if not merged or not merged[0].tools:
                try:
                    live = mcp.to_tina_tools()
                    if live.tools:
                        bundles = [
                            b for b in bundles if (b.instance_name or "") != "mcp"
                        ]
                        bundles.append(live)
                except Exception:  # noqa: BLE001 拿不到就算了
                    pass
        return bundles

    def _find_tool_bundle(self, name: str):
        """按名字找子工具包：精确 > 前缀 > 模糊"""
        bundles = self._all_bundles()
        key = name.strip().lower()
        for bundle in bundles:
            if (bundle.instance_name or "").lower() == key:
                return bundle
        for bundle in bundles:
            if (bundle.instance_name or "").lower().startswith(key):
                return bundle
        for bundle in bundles:
            if key and key in (bundle.instance_name or "").lower():
                return bundle
        return None

    def _tool_bundle_names(self) -> list[str]:
        return [
            bundle.instance_name
            for bundle in self._all_bundles()
            if bundle.instance_name
        ]

    def _show_bundle_tools(self, bundle) -> None:
        try:
            schemas = bundle.get_tools_for_llm()
        except Exception as error:  # noqa: BLE001
            self._result("工具", f"读取工具失败：{error}")
            return
        if not schemas:
            self._result("工具", "（无工具）")
            return
        blocks = self._render_tool_schemas(schemas)
        title = getattr(bundle, "instance_name", None) or "工具"
        self._result(
            f"{title}（{len(schemas)}）", "\n".join(blocks).rstrip(), markup=True
        )

    def _render_tool_schemas(self, schemas: list) -> list[str]:
        """把工具 schema 渲染成带参数的可读文本（name + 描述 + 参数）"""
        blocks: list[str] = []
        for index, schema in enumerate(schemas, 1):
            function = schema.get("function", {})
            name = function.get("name", "?")
            description = _one_line(function.get("description"))
            params = function.get("parameters", {}) or {}
            properties = params.get("properties", {}) or {}
            required = set(params.get("required", []) or [])

            blocks.append(f"{index}. [bold #7aa2f7]{_escape_markup(name)}[/]")
            if description:
                blocks.append(f"   [dim]{_escape_markup(_shorten(description))}[/]")

            if not properties:
                blocks.append("   [dim]参数：（无）[/]")
            else:
                name_width = max(len(str(p_name)) for p_name in properties)
                type_width = max(
                    len(_param_type(p_info)) for p_info in properties.values()
                )
                blocks.append("   [dim]参数：[/]")
                for p_name, p_info in properties.items():
                    param_type = _param_type(p_info)
                    flag = (
                        "[#e0af68]必填[/]"
                        if p_name in required
                        else "[dim]可选[/]"
                    )
                    p_desc = _one_line(
                        p_info.get("description") if isinstance(p_info, dict) else ""
                    )
                    line = (
                        f"     [#7dcfff]{_escape_markup(str(p_name)):<{name_width}}[/]  "
                        f"[dim]{_escape_markup(param_type):<{type_width}}[/]  {flag}"
                    )
                    if p_desc:
                        line += f"  {_escape_markup(_shorten(p_desc, 80))}"
                    blocks.append(line.rstrip())
            blocks.append("")
        return blocks

    def _show_model(self) -> None:
        llm = getattr(self.agent, "llm", None)
        if llm is None:
            self._result("模型", "当前 Agent 没有 llm")
            return
        lines = [
            f"model    {getattr(llm, 'model', '?')}",
            f"base_url {getattr(llm, 'base_url', '?')}",
        ]
        name = getattr(self.agent, "name", None)
        if name:
            lines.insert(0, f"agent    {name}")
        self._result("模型", "\n".join(lines))

    def _show_tokens(self) -> None:
        counter = self.counter
        limit = counter.max_tokens if counter.max_tokens is not None else "未设置"
        lines = [
            f"上下文 total    {counter.total_tokens}",
            f"prompt           {counter.prompt_tokens}",
            f"completion       {counter.completion_tokens}",
            f"请求次数         {counter.calls}",
            f"上限 max_tokens  {limit}",
        ]
        if counter.remaining is not None:
            lines.append(f"剩余             {counter.remaining}")
            lines.append(f"占用比例         {counter.ratio:.1%}")
        rate = counter.cache_hit_rate
        if rate is not None:
            lines.append(
                f"缓存命中         {counter.cache_hit_tokens} "
                f"/ {counter.cache_hit_tokens + counter.cache_miss_tokens} "
                f"({rate:.2%})"
            )
        self._result("Token 统计", "\n".join(lines))

    # ------------------------------------------------------------------ 余额 / 花费

    async def _toggle_balance(self) -> None:
        """#balance：开关余额显示

        打开时先查一次余额，并把它记成基准；之后每轮对话结束都会再查一次，
        用两次余额的差值当作本轮花费——这样不需要维护单价表。
        """
        if self._balance_on:
            self._balance_on = False
            self._refresh_balance_text()
            self._result("余额", "已关闭余额显示")
            return

        balance = await self._query_balance()
        if balance is None:
            self._result(
                "余额",
                "当前服务端没有余额接口（GET /user/balance），无法显示。\n"
                "DeepSeek 支持；OpenAI 官方接口不支持。",
            )
            return

        self._balance_on = True
        self._balance = balance
        self._balance_mark = balance.total
        self._refresh_balance_text()
        self._result(
            "余额",
            f"当前余额 {balance.format()}\n"
            "已开启余额显示：每轮对话结束会刷新余额，并在底部那行末尾显示本轮花费。",
        )

    async def _query_balance(self) -> Balance | None:
        """向 LLM 层要一次余额（api key 不经过界面层）"""
        llm = getattr(self.agent, "llm", None)
        fetch = getattr(llm, "fetch_balance", None)
        if fetch is None:
            return None
        try:
            return parse_balance(await fetch())
        except Exception as error:  # noqa: BLE001 查余额失败不该影响聊天
            try:
                self.log.error(f"余额查询失败: {error}")
            except Exception:  # noqa: BLE001
                pass
            return None

    def _refresh_balance_text(self) -> None:
        """把余额写到底栏（关闭时整块隐藏）"""
        label = self._balance_text
        if label is None:
            return
        if not self._balance_on or self._balance is None:
            label.update("")
            label.display = False
            return
        label.update(f"余额 {self._balance.format()}")
        label.display = True

    def _refresh_balance_after_turn(self) -> None:
        """一轮结束后异步刷新余额，并显示本轮花费"""
        if not self._balance_on:
            return
        self.run_worker(
            self._update_balance_after_turn(), group="balance", exclusive=True
        )

    async def _update_balance_after_turn(self) -> None:
        balance = await self._query_balance()
        if balance is None:
            return
        spent = None
        if self._balance_mark is not None:
            spent = self._balance_mark - balance.total
        self._balance_mark = balance.total
        self._balance = balance
        self._refresh_balance_text()
        if spent is not None and spent > 0:
            self._append_cost(spent)

    def _append_cost(self, spent: float) -> None:
        """把本轮花费追加到底部统计行末尾（先去掉上一次追加的那段）"""
        base = self._last_stats_text.split(" · ¥")[0].rstrip(" ·")
        cost = format_cost(spent)
        self._set_last_stats(f"{base} · {cost}" if base else cost)

    def _export_session(self, target: str = "") -> None:
        """把当前会话导出为 Markdown 文件"""
        path = self._resolve_export_path(target)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            markdown = self.context.to_markdown()
            path.write_text(markdown, encoding="utf-8")
        except OSError as error:
            self._result("导出失败", f"{path}\n{error}")
            return
        self._result("导出", f"已导出会话到 {path}")
        self.notify(f"已导出：{path}", severity="information")

    @staticmethod
    def _resolve_export_path(target: str) -> Path:
        """决定导出路径：默认当前目录 tina_session.md，可自定义"""
        raw = (target or "").strip().strip('"').strip("'")
        if not raw:
            return Path.cwd() / "tina_session.md"
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = Path.cwd() / path
        if raw.endswith(("/", "\\")) or path.is_dir():
            path = path / "tina_session.md"
        return path

    def _update_command_hint(self, value: str) -> None:
        found = self.query("#command-hint")
        if len(found) == 0:
            return  # 组件尚未挂载 / 正在卸载
        hint = found.first()
        text = value.strip()
        if not text.startswith("#"):
            hint.display = False
            return

        head, _, arg = text.partition(" ")
        if head.lower() in self.SESSION_ARG_COMMANDS:
            lines = self._session_hint(head, arg)
            if not lines:
                hint.display = False
                return
            hint.update("\n".join(lines))
            hint.display = True
            return

        if head.lower() == "#tools" and (arg or value.endswith(" ")):
            names = [
                n
                for n in self._tool_bundle_names()
                if not arg or n.lower().startswith(arg.lower())
            ]
            if not names:
                hint.display = False
                return
            lines = ["[dim]#tools：Tab 补全包名[/]"]
            lines += [
                f"[bold #7aa2f7]{_escape_markup(n)}[/]"
                for n in names[: self.SESSION_HINT_LIMIT]
            ]
            rest = len(names) - self.SESSION_HINT_LIMIT
            if rest > 0:
                lines.append(f"[dim]…还有 {rest} 个[/]")
            hint.update("\n".join(lines))
            hint.display = True
            return

        matches = [c for c in self.TUI_COMMANDS if c.startswith(text.lower())]
        if not matches:
            hint.display = False
            return
        if len(text) <= 1:
            # 只输入了 #：只铺命令名，别把每条说明也刷出来
            hint.update("[bold]" + "   ".join(matches) + "[/]")
        else:
            # 具体前缀：一行一条，命令名 + 说明
            hint.update(
                "\n".join(
                    f"[bold]{c}[/] [dim]{self.TUI_COMMANDS[c]}[/]" for c in matches
                )
            )
        hint.display = True

    def _session_hint(self, head: str, arg: str) -> list[str]:
        """会话类命令的参数提示：列出匹配的会话（id · 标题）"""
        metas = self.session_store.find(arg)
        if not metas:
            return []
        current = self._session_id
        lines = [f"[dim]{head}：Tab 补全会话 id[/]"]
        for meta in metas[: self.SESSION_HINT_LIMIT]:
            mark = "●" if meta.id == current else " "
            lines.append(f"{mark} {meta.id} · {_escape_markup(meta.display_title)}")
        rest = len(metas) - self.SESSION_HINT_LIMIT
        if rest > 0:
                lines.append(f"[dim]…还有 {rest} 个[/]")
        return lines

    def _hide_command_hint(self) -> None:
        found = self.query("#command-hint")
        if len(found):
            found.first().display = False

    def complete_command(self, input_widget: ChatInput) -> None:
        """Tab 补全：命令本身，或会话类命令后面的会话 id"""
        raw = input_widget.text
        text = raw.strip()
        if not text.startswith("#"):
            self._completion_matches = []
            return

        head, _, arg = text.partition(" ")
        if arg or raw.endswith(" "):
            # 参数补全：#switch / #delete / #sessions 后面补会话 id，#tools 后面补包名
            if head.lower() in self.SESSION_ARG_COMMANDS:
                candidates = [meta.id for meta in self.session_store.find(arg)]
            elif head.lower() == "#tools":
                candidates = [
                    n
                    for n in self._tool_bundle_names()
                    if n.lower().startswith(arg.lower())
                ]
            else:
                self._completion_matches = []
                return
            prefix = f"{head} "
            probe = arg
        else:
            candidates = [c for c in self.TUI_COMMANDS if c.startswith(text.lower())]
            prefix = ""
            probe = text.lower()

        if self._completion_matches and probe in self._completion_matches:
            # 同一批候选里继续循环
            self._completion_index = (self._completion_index + 1) % len(
                self._completion_matches
            )
            values = self._completion_matches
        else:
            if not candidates:
                self._completion_matches = []
                return
            self._completion_matches = candidates
            self._completion_index = 0
            values = candidates

        value = prefix + values[self._completion_index]
        input_widget.text = value
        input_widget.move_cursor((0, len(value)))
        self._update_command_hint(value)

    # ------------------------------------------------------------------ 推理

    @work(exclusive=True)
    async def _run_turn(
        self,
        instruction: str,
        images: list[str] | None = None,
        queued_block: TuiBlock | None = None,
    ) -> None:
        self._busy = True
        self._interrupted = False
        self._active_assistant = None
        self._turn_refs.clear()
        self._dirty.clear()
        # 整轮（turn）统计：耗时 + 跨多次 LLM 请求累加的生成 token / 生成时长
        turn_started = time.perf_counter()
        turn_tokens = 0
        turn_gen = 0.0
        has_tokens = False
        self._start_loading()
        self._set_status("思考中…")

        if queued_block is None:
            user_block = self.context.add_user(instruction)
        else:
            # 复用入队时已经渲染出来的块，把「排队中」摘掉即可
            user_block = queued_block
            user_block["status"] = "done"
        self._mark_dirty(user_block, turn=True)

        try:
            async for chunk in self._agent_stream(instruction, images):
                timing = chunk.get("timing")
                if timing:
                    if timing.get("tokens") is not None:
                        turn_tokens += timing["tokens"]
                        has_tokens = True
                    if timing.get("gen_duration"):
                        turn_gen += timing["gen_duration"]
                block = self.context.handle_chunk(chunk)
                if chunk.get("usage") is not None:
                    self.counter.add_from_chunk(chunk)
                    self._refresh_tokens()
                self._refresh_status()
                if block is not None:
                    if block.role == "assistant" and block.get("status") == "streaming":
                        self._active_assistant = block
                    self._mark_dirty(block, turn=True)
                # 让出事件循环，保证渲染泵与重绘能插入（应对极快输出）
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 界面上要显示任何异常
            self._mark_dirty(self.context.add_error(error), turn=True)
        finally:
            # 本轮墙钟耗时（含工具执行，不含收尾渲染）
            turn_duration = time.perf_counter() - turn_started
            partial = self._partial_assistant_text()
            self.context.finish_turn()
            self.context.commit()
            # 只渲染本轮涉及到的块，避免每轮重解析全部历史（越用越卡）
            for block in list(self._turn_refs.values()):
                await self._sync_block_async(block)
            if self._interrupted:
                await self._finalize_interrupted_turn(partial)
            self._dirty.clear()
            self._turn_refs.clear()
            self._active_assistant = None
            self._turn_worker = None
            self._stop_loading()
            self._refresh_tokens()
            self._busy = False
            self._set_status("已打断" if self._interrupted else "就绪")
            # 底部统计：整轮（turn）耗时 / 生成量，而非最后一次 LLM 请求
            self._set_last_stats(
                self._format_turn_stats(
                    turn_duration, turn_tokens, turn_gen, has_tokens
                )
            )
            # 开了余额显示的话，异步查一次余额并把本轮花费追加到底部
            self._refresh_balance_after_turn()
            # 每轮结束落盘一次，避免退出时丢历史
            self._persist_session()
            self._schedule_session_title()
            # 有排队消息就接着跑（用 call_next 等本 worker 退出后再起，
            # 否则 @work(exclusive=True) 会取消正在收尾的自己）
            if self._queued_turns:
                self.call_next(self._start_next_queued_turn)

    def _start_next_queued_turn(self) -> None:
        """当前轮次结束后，自动发送队列里的下一条"""
        if self._busy or not self._queued_turns:
            return
        block_id, text, images = self._queued_turns.popleft()
        self._stick = True
        self._turn_worker = self._run_turn(
            text, images, queued_block=self.context.get_block(block_id)
        )

    def _partial_assistant_text(self) -> str:
        """本轮仍在流式的助手正文（尚未写入 Agent 上下文）"""
        block = self._active_assistant
        if block is None or block.get("status") != "streaming":
            return ""
        self.context.commit()
        return block.content

    async def _finalize_interrupted_turn(self, partial: str) -> None:
        """打断收尾：补齐被打断的工具结果、写回部分正文并复位 Agent 状态"""
        agent = self.agent
        try:
            self._mark_interrupted_tool_results(agent.context_manager)
        except Exception:  # noqa: BLE001
            pass
        if partial.strip():
            try:
                agent.context_manager.add_assistant_message(partial)
            except Exception:  # noqa: BLE001
                pass
        try:
            await agent.events.atrigger_on_turn_end()
        except Exception:  # noqa: BLE001
            pass
        try:
            agent.runtime.state = AgentState.IDLE
        except Exception:  # noqa: BLE001
            pass

        self._notice("已打断本轮回复")

    def _mark_interrupted_tool_results(
        self, context_manager: BaseContextManager
    ) -> None:
        """把已发出但还没有结果的 tool_call 补上「该次调用被打断」"""
        messages = context_manager.get_messages()
        last_index = None
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            if message.get("role") == "assistant" and message.get("tool_calls"):
                last_index = index
                break
        if last_index is None:
            return

        answered = {
            message.get("tool_call_id")
            for message in messages[last_index + 1 :]
            if message.get("role") == "tool"
        }
        for call in messages[last_index].get("tool_calls") or []:
            call_id = call.get("id") or call.get("tool_call_id")
            if not call_id or call_id in answered:
                continue
            context_manager.add_tool_call_result("该次调用被打断", call_id, call)

    # ------------------------------------------------------------------ 上下文压缩

    @work(exclusive=True)
    async def _compact_context(self) -> None:
        """让 Agent 自我总结，把总结并入 system，并清空其余消息"""
        self._busy = True
        self._interrupted = False
        self._start_loading()
        self._set_status("压缩上下文中…")
        try:
            messages = self.agent.context_manager.get_messages()
            if not any(m.get("role") != "system" for m in messages):
                self._notice("没有可压缩的对话")
                return

            # 把这条指令当成一次普通用户输入，让 Agent 基于历史自我总结
            parts: list[str] = []
            async for chunk in self.agent.apredict(
                instruction=self.COMPACT_INSTRUCTION
            ):
                if chunk.get("role") == "tool" or chunk.get("tool_calls"):
                    # 换到新的 assistant 消息，只保留最后一段正文
                    parts.clear()
                elif chunk.get("role") == "assistant" and chunk.get("content"):
                    parts.append(chunk["content"])
            summary = "".join(parts).strip()
            if not summary:
                self._notice("压缩失败：模型未返回总结")
                return

            system = self.agent.get_system_prompt() or ""
            new_system = system.rstrip()
            if new_system:
                new_system += "\n\n"
            new_system += "[此前对话摘要]\n" + summary

            # 清空消息，再把总结写回 system
            self.agent.clear_messages()
            self.agent.set_system_prompt(new_system)

            await self._reset_view()
            self._notice(
                f"已压缩上下文（总结 {len(summary)} 字已并入 system）\n\n" + summary
            )
        except Exception as error:  # noqa: BLE001 界面上要显示任何异常
            block = self.context.add_error(error)
            self._sync_block(block)
        finally:
            self._busy = False
            self._turn_worker = None
            self._stop_loading()
            self._refresh_tokens()
            self._set_status("就绪")
            self._persist_session()

    async def _clear_messages(self) -> None:
        """清空消息区，并重建吸顶标题 / 占位 / 欢迎信息"""
        self._cancel_reclaim()
        self._sticky_target = None
        self._win_ids = []
        await self._messages_widget().remove_children()
        self._sticky = StickyHeader(id="sticky-header")
        self._sticky.display = False
        self._spacer_top = Spacer(id="spacer-top")
        self._spacer_bottom = Spacer(id="spacer-bottom")
        # 上下占位恒为 0 高：留着只是当「消息块插到哪」的锚点
        self._spacer_top.styles.height = 0
        self._spacer_bottom.styles.height = 0
        # 历史分页的顶部提示条（还有多少条更早的消息没挂载），默认 0 高
        # 颜色 / 内边距写在 CSS 的 #history-hint 里（styles.color 不认 $变量）
        self._head_hidden = 0
        self._history_hint = Static("", id="history-hint")
        self._history_hint.styles.height = 0
        # 等占位真正挂载好，避免分页补挂时拿到没有父节点的旧占位
        await self._messages_widget().mount(self._sticky)
        await self._messages_widget().mount(self._spacer_top)
        await self._messages_widget().mount(self._history_hint)
        await self._messages_widget().mount(self._spacer_bottom)
        self._render_welcome()

    async def _reset_view(self) -> None:
        self.context.clear()
        self._widgets.clear()
        self._message_widgets.clear()
        self._est_cache.clear()
        self._last_render.clear()
        self._dirty.clear()
        self._turn_refs.clear()
        self._queued_turns.clear()
        self._jump_index = -1
        await self._clear_messages()

    # ------------------------------------------------------------------ 渲染同步

    def _create_widget(self, block: TuiBlock) -> Any:
        role = block.role
        if role == "user":
            return UserMessage(block.content, queued=block.status == "queued")
        if role == "reasoning":
            return ReasoningBlock(collapsed=self.reasoning_collapsed)
        if role == "tool":
            return ToolBlock(collapsed=self.reasoning_collapsed)
        if role == "error":
            return ErrorMessage(block.content)
        if role == "system":
            return SystemMessage(block.content)
        if role == "result":
            return ResultBlock(
                collapsed=bool(block.metadata.get("collapsed", False)),
                markup=bool(block.metadata.get("markup", False)),
            )
        return AssistantBlock()

    def _ensure_widget(self, block: TuiBlock) -> Any:
        widget = self._widgets.get(block.id)
        if widget is None:
            widget = self._create_widget(block)
            self._widgets[block.id] = widget
            # 新块总是最新的：插到底部占位之前
            self._messages_widget().mount(widget, before=self._spacer_bottom)
            self._win_ids.append(block.id)
            self._message_widgets.append(widget)
            self._hide_welcome()
        return widget

    # ------------------------------------------------------------------ 块高度估算

    def _welcome_widget(self) -> Any:
        try:
            return self.query_one("#welcome", Static)
        except Exception:  # noqa: BLE001 还没挂上
            return None

    def _hide_welcome(self) -> None:
        """有第一条消息后把欢迎信息藏掉（切回空会话时 _clear_messages 会重建它）"""
        welcome = self._welcome_widget()
        if welcome is not None and welcome.display:
            welcome.display = False

    def _block_height(self, block_id: int) -> int:
        """块高度估算（历史分页补挂时用来补偿滚动位置）"""
        return self._estimate_height(block_id)

    def _estimate_height(self, block_id: int) -> int:
        """粗略估计一个块占几行

        只求「够接近」：补挂历史时用它算 scroll_y 补偿量，估得偏了只是视口
        偏移几行，不影响正确性。折叠的思考 / 工具 / 结果块实际只占 1 行（标题），
        必须按 1 行算，否则历史一长就会严重高估。
        """
        block = self.context.get_block(block_id)
        if block is None:
            return 1
        content = block.get("content") or ""
        if not isinstance(content, str):
            content = _stringify(content)
        width = max(20, self._messages_widget().size.width or 80)
        collapsed = self._is_collapsed(block)
        key = (len(content), width, collapsed)
        cached = self._est_cache.get(block_id)
        if cached is not None and cached[0] == key:
            return cached[1]
        lines = _visual_lines(content, width)
        if block.get("role") in ("reasoning", "tool", "result"):
            # Collapsible：折叠时只有标题一行；展开时标题 + 内容
            height = 1 if collapsed else 1 + lines
        else:
            height = lines
        self._est_cache[block_id] = (key, height)
        return height

    def _is_collapsed(self, block: Any) -> bool:
        """该块当前是否折叠（折叠的 Collapsible 只占一行）"""
        widget = self._widgets.get(block.get("id"))
        if widget is not None and hasattr(widget, "collapsed"):
            return bool(widget.collapsed)
        role = block.get("role")
        if role == "result":
            return bool(block.get("metadata", {}).get("collapsed", False))
        if role in ("reasoning", "tool"):
            return self.reasoning_collapsed
        return False

    @staticmethod
    def _scroll_to_bottom(scroll: Any) -> None:
        """同步滚到底部（不走 scroll_end 的延迟回调）

        必须用 ``scroll_to(animate=False)`` 而不是直接写 ``scroll_y``：Textual 的
        滚轮/方向键实现是 ``scroll_to(y=scroll_target_y ± 1)``，只写 ``scroll_y``
        会把 ``scroll_target_y`` 留在陈旧值上，用户一滚动就被拽回那个旧位置
        （表现为「从上次的位置跳过去」）。``scroll_to(animate=False)`` 在
        ``Widget._scroll_to`` 里同步地把两者一起赋值，且不产生延迟回调。
        """
        try:
            end = scroll.max_scroll_y
            if abs(scroll.scroll_offset.y - end) >= 0.5:
                scroll.scroll_to(y=end, animate=False)
        except Exception:  # noqa: BLE001 未挂载/未布局时忽略
            pass

    def _render_markdown(self, widget: Markdown, content: str) -> Any:
        """增量渲染助手 Markdown：只解析新增片段，避免整篇重解析。

        `Markdown.update()` 每次都会整篇重解析并重建所有子块，流式输出时呈
        O(n²) 开销，正文越长越卡。挂载完成后改用 `append()`，只解析新增片段，
        开销与新增内容成正比。

        注意：`_initial_markdown` 要始终保持为最新内容，供 `Markdown._on_mount`
        首次渲染使用，避免挂载时用空串覆盖已写入的内容。
        """
        widget._initial_markdown = content
        current = widget.source
        if content == current:
            return None  # 内容未变化，跳过昂贵的 Markdown 解析
        if not widget.is_mounted:
            # 还没挂载：_initial_markdown 已更新，挂载时由 _on_mount 首次渲染
            return None
        if content.startswith(current):
            # 纯追加：append() 只解析新增部分
            return widget.append(content[len(current):])
        # 内容被替换/回退：整篇刷新一次
        return widget.update(content)

    def _apply_block(self, block: TuiBlock) -> Any:
        """把块更新到组件；Markdown 为异步渲染，返回可等待对象"""
        widget = self._ensure_widget(block)
        if isinstance(widget, AssistantBlock):
            awaitable = self._render_markdown(widget.markdown, block.content)
            # 单次请求的耗时/tok/tps：只在轮次进行中实时显示；
            # 轮次结束后由 _run_turn 用整轮统计覆盖（避免被单次请求盖回去）
            if block.timing and self._busy:
                self._set_last_stats(_format_timing(block.timing))
            return awaitable
        if isinstance(widget, Markdown):
            return self._render_markdown(widget, block.content)
        if isinstance(widget, (ReasoningBlock, ToolBlock, ResultBlock)):
            widget.set_block(block)
        elif block.role == "user":
            # 入队的消息在轮次真正开始时要把「排队中」摘掉
            widget.set_queued(block.status == "queued")
        elif block.role in ("error", "system"):
            pass
        else:
            widget.update(block.content)
        return None

    def _set_last_stats(self, text: str) -> None:
        """更新底部「最近一条消息」的耗时/tok/tps"""
        self._last_stats_text = text
        label = self._last_stats
        if label is None:
            return
        label.update(text)

    def _format_turn_stats(
        self, duration: float, tokens: int, gen: float, has_tokens: bool
    ) -> str:
        """整轮（turn）统计：耗时 + 跨多次 LLM 请求累加的生成 token 与 tps

        `duration` 是整轮墙钟耗时（含工具执行）；`tokens`/`gen` 是本轮所有 LLM
        请求的 completion token 与生成窗口之和，故 tps 是「本轮平均生成速度」。
        """
        return _format_timing(
            {
                "duration": round(duration, 2),
                "tokens": tokens if has_tokens else None,
                "tps": (
                    round(tokens / gen, 2) if has_tokens and gen > 0 else None
                ),
            }
        )

    def _should_render(self, block_id: int, length: int = 0) -> bool:
        """流式节流：增量 append 足够便宜，仅轻微随长度放宽间隔"""
        now = time.monotonic()
        interval = min(
            self.RENDER_INTERVAL_MAX, self.RENDER_INTERVAL + length / 100000
        )
        last = self._last_render.get(block_id, 0.0)
        if now - last >= interval:
            self._last_render[block_id] = now
            return True
        return False

    def _mark_dirty(self, block: TuiBlock | None, turn: bool = False) -> None:
        if block is None:
            return
        self._dirty[block.id] = block
        if turn:
            self._turn_refs[block.id] = block

    async def _render_pump(self) -> None:
        """定时渲染：界面工作量只与时间有关，与 chunk 速率无关"""
        if self._stick and self._messages is not None:
            # 跟随底部时每拍确认一次：内容刚变过时 max_scroll_y 还是旧值，等布局
            # 算完这一拍会把它补上（同步设置，不产生会在用户滚动后才执行的延迟回调）
            self._scroll_to_bottom(self._messages)
        if not self._dirty:
            return
        self.context.commit()
        rendered = False
        for block in list(self._dirty.values()):
            if block.is_streaming and not self._should_render(
                block.id, len(block.content)
            ):
                continue  # 仍在节流窗口内，保留脏标记，下个 tick 再试
            pending = self._apply_block(block)
            if pending is not None:
                await pending
            self._dirty.pop(block.id, None)
            rendered = True
        if rendered:
            self._request_scroll()
            self._request_sticky_update()

    def _request_scroll(self) -> None:
        """合并滚动请求：同一时刻最多挂一个回调"""
        if not self._stick or self._scroll_pending:
            return
        self._scroll_pending = True
        self.call_after_refresh(self._do_scroll)

    def _do_scroll(self) -> None:
        self._scroll_pending = False
        # 同步设置 scroll_y，避免 scroll_end 的延迟回调在用户滚动之后才执行
        if self._stick and self._messages is not None:
            self._scroll_to_bottom(self._messages)

    def _request_sticky_update(self) -> None:
        """合并吸顶标题更新请求：布局刷新后统一计算一次"""
        if self._sticky_pending:
            return
        self._sticky_pending = True
        self.call_after_refresh(self._do_sticky_update)

    def _do_sticky_update(self) -> None:
        """找出跨越消息区顶部边缘的折叠块并吸顶显示其标题"""
        self._sticky_pending = False
        sticky = self._sticky
        if sticky is None:
            return
        try:
            top = self._messages_widget().content_region.y
        except Exception:
            return

        target = None
        for widget in self._message_widgets:
            if not isinstance(widget, (ReasoningBlock, ToolBlock, ResultBlock)):
                continue
            if not widget.display:
                continue
            region = widget.region
            if region.height <= 0 or region.y + region.height <= top:
                continue  # 完全在视口上方
            if region.y < top and not widget.collapsed:
                target = widget  # 该块的标题已被滚出视口
            break  # 后续块都在更下方，无需再看

        if target is self._sticky_target:
            if target is None:
                sticky.display = False
            elif sticky.display is False:
                sticky.display = True
            return

        self._sticky_target = target
        if target is None:
            sticky.display = False
            return
        title = _one_line(target.title) or "内容"
        sticky.update(f"▼ {_escape_markup(title)}  [dim]点击折叠[/]")
        sticky.display = True

    def _toggle_sticky_header(self) -> None:
        target = self._sticky_target
        if target is None:
            return
        target.collapsed = not target.collapsed
        self._sticky_target = None
        self._request_sticky_update()

    def _sync_block(self, block: TuiBlock) -> None:
        """同步更新（命令结果等 Static/Collapsible 块）"""
        self._apply_block(block)
        self._dirty.pop(block.id, None)
        self._request_scroll()
        self._request_sticky_update()

    async def _sync_block_async(self, block: TuiBlock) -> None:
        """异步更新（助手 Markdown 流式），渲染完成后再跟随滚动"""
        pending = self._apply_block(block)
        if pending is not None:
            await pending
        self._dirty.pop(block.id, None)
        self._request_scroll()
        self._request_sticky_update()

    def _update_stick(self, scroll: "MessageScroll") -> None:
        """根据滚动位置更新粘性：在底部则跟随输出，否则保持用户浏览位置"""
        was = self._stick
        try:
            self._stick = scroll.is_vertical_scroll_end
        except Exception:  # noqa: BLE001
            return
        if self._stick and not was:
            # 用户看完历史回到当前 → 静置一会儿后回收，把 DOM 降回基线
            self._schedule_reclaim()
        elif not self._stick and was:
            # 又往上翻了，取消回收（避免白卸载一次又要重建）
            self._cancel_reclaim()

    def _is_at_bottom(self) -> bool:
        messages = self._messages_widget()
        try:
            return messages.is_vertical_scroll_end
        except Exception:
            return messages.scroll_offset.y >= messages.max_scroll_y - 1

    def _start_loading(self) -> None:
        if self._loading is not None:
            self._loading.display = True

    def _stop_loading(self) -> None:
        if self._loading is not None:
            self._loading.display = False

    def _refresh_status(self) -> None:
        state = getattr(self.agent, "state", None)
        name = getattr(state, "name", None) or str(state)
        mapping = {
            "IDLE": "就绪",
            "THINKING": "思考中…",
            "RESPONDING": "回复中…",
            "TOOL_CALLING": "调用工具中…",
            "ON_TOOL_CONFIRM": "等待工具确认…",
            "ERROR": "出错",
        }
        self._set_status(mapping.get(name, name))

    def _set_status(self, text: str) -> None:
        if text == self._last_status:
            return
        self._last_status = text
        if self._status_text is not None:
            self._status_text.update(text)

    def _refresh_tokens(self) -> None:
        counter = self.counter
        bar = self._token_bar
        label = self._token_label
        if bar is None or label is None:
            return

        if counter.max_tokens:
            bar.display = True
            bar.update(total=counter.max_tokens, progress=counter.total_tokens)
            text = f"{counter.total_tokens}/{counter.max_tokens} ({counter.ratio:.1%})"
        else:
            bar.display = False
            text = f"{counter.total_tokens} tokens"

        # 上下文越长、命中率越高（前缀被服务端缓存），直接决定实际费用。
        # 用两位小数：99.97% 若只保留一位会显示成 100.0%，容易误导
        rate = counter.cache_hit_rate
        if rate is not None:
            text += f" · 缓存 {rate:.2%}"
        label.update(text)

        if counter.is_exceeded:
            bar.add_class("exceeded")
            label.add_class("exceeded")
            label.remove_class("warning")
        elif counter.ratio >= 0.8:
            bar.remove_class("exceeded")
            label.remove_class("exceeded")
            label.add_class("warning")
        else:
            bar.remove_class("exceeded")
            label.remove_class("exceeded")
            label.remove_class("warning")

    # ------------------------------------------------------------------ 快捷键动作

    def action_jump_next(self) -> None:
        self._jump(1)

    def action_jump_prev(self) -> None:
        self._jump(-1)

    def action_jump_first(self) -> None:
        if self._message_widgets:
            self._jump_index = 0
            self._highlight_current()

    def action_jump_last(self) -> None:
        if self._message_widgets:
            self._jump_index = len(self._message_widgets) - 1
            self._highlight_current()

    def _jump(self, step: int) -> None:
        if not self._message_widgets:
            return
        if self._jump_index < 0:
            self._jump_index = len(self._message_widgets) - 1 if step < 0 else 0
        else:
            self._jump_index = max(
                0, min(self._jump_index + step, len(self._message_widgets) - 1)
            )
        self._highlight_current()

    def _highlight_current(self) -> None:
        for widget in self._message_widgets:
            widget.remove_class("jump-highlight")
        widget = self._message_widgets[self._jump_index]
        widget.add_class("jump-highlight")
        widget.scroll_visible(animate=True)
        self.set_timer(1.2, lambda: widget.remove_class("jump-highlight"))

    def action_toggle_reasoning(self) -> None:
        self._toggle_collapsibles(ReasoningBlock)

    def action_toggle_tools(self) -> None:
        self._toggle_collapsibles((ToolBlock, ResultBlock))

    def _toggle_collapsibles(self, widget_types: type | tuple) -> None:
        if not isinstance(widget_types, tuple):
            widget_types = (widget_types,)
        collapsibles = [
            w for w in self._message_widgets if isinstance(w, widget_types)
        ]
        if not collapsibles:
            return
        should_collapse = any(not w.collapsed for w in collapsibles)
        for widget in collapsibles:
            widget.collapsed = should_collapse
        self._request_sticky_update()

    async def action_clear_view(self) -> None:
        self.context.clear()
        self.counter.reset()
        self._widgets.clear()
        self._message_widgets.clear()
        self._last_render.clear()
        self._dirty.clear()
        self._turn_refs.clear()
        self._queued_turns.clear()
        self._jump_index = -1
        await self._clear_messages()
        self._refresh_tokens()
        self._set_status("就绪")


def run_agent_in_tui(
    agent: Agent | MultimodalAgent,
    max_tokens: int | None = None,
    *,
    reasoning_collapsed: bool = True,
    auto_confirm: bool = True,
    unlimited_context: bool = False,
    session_root: str | None = None,
) -> None:
    """在终端启动 tina 界面

    Args:
        agent: tina.Agent / tina.MultimodalAgent 实例
        max_tokens: 用户设置的最大 token 数，用于进度展示与超限警告
        reasoning_collapsed: 推理内容默认是否折叠
        auto_confirm: 是否自动为 Agent 注册工具确认弹窗
        unlimited_context: 是否用 tina 提供的无限制上下文管理器替换 Agent 的
            （不裁剪历史、不截断工具结果，现有历史会保留）
        session_root: 会话归档目录的根（默认用 Agent 的上下文管理器 root，
            都没有则用当前工作目录），会话放在 ``<root>/.tina/chat_sessions/``

    每次启动都是全新对话：只有在发出第一条真正的消息（非 ``#switch`` 等切换
    历史的指令）时才会创建会话文件；想接着上次聊，用 ``#switch`` 切回历史会话。
    """
    app = TinaTUI(
        agent,
        max_tokens=max_tokens,
        reasoning_collapsed=reasoning_collapsed,
        auto_confirm=auto_confirm,
        unlimited_context=unlimited_context,
        session_root=session_root,
    )
    app.run()


__all__ = ["TinaTUI", "run_agent_in_tui"]
