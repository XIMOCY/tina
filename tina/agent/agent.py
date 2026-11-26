"""
编写者：王出日
日期：2026，3，13
版本 0.5.0
功能：Agent类，实现了智能体的功能。
包含：
Agent类：基础智能体类，默认支持API调用
"""

from __future__ import annotations

import re
from typing import (
    List,
    Literal,
    Union,
    Generator,
    Dict,
    Any,
    Optional,
    AsyncGenerator,
    overload,
)

from tina.agent.core.agent_response import AgentResponse, ToolCall
from tina.agent.core.state import AgentState

from ..llm.base_api import BaseAPI
from .core.tools import Tools
from .core.keyword_actions import KeywordActions
from ..mcp.client import MCPClient, RemoteType, StdioType
from tina.context import ContextManager
from .core.agent_runtime import ToolCallingAgentRuntime, BaseAgentRuntime
from .core.events import AgentEvents
from ..core.error import TinaError
from ..core import logger


_KEYWORD_ACTION_BLOCK_RE = re.compile(
    r"\n*\s*<keyword_action>.*?</keyword_action>\s*",
    re.DOTALL | re.IGNORECASE,
)


class Agent:
    """
    基础智能体类，默认支持API调用方式
    默认实现了ToolCallingAgent
    """

    llm: BaseAPI
    tools: Tools
    keyword_actions: KeywordActions | None

    def __init__(
        self,
        llm: BaseAPI,
        tools: Tools | list[Tools] = None,
        system_prompt: str = None,
        mcp: MCPClient = None,
        events: AgentEvents = None,
        context_manager: ContextManager = None,
        agent_runtime: BaseAgentRuntime = None,
        max_tool_loop: int = 100,
        name: str = None,
        keyword_actions: KeywordActions = None,
    ):
        """
        实例化一个Agent对象

        Args:
            LLM: tina.BaseAPI类型，调用的LLM对象
            tools: tina.Tools类型，工具集
            sys_prompt: str 系统提示词
            MCP: tina.MCPClient类型，MCP客户端对象，如果不传入，则不进行MCP调用。
            max_tool_loop: int 最大工具调用次数，超过该次数则停止调用工具
            name: str 智能体名字，用于多Agent区分
            keyword_actions: KeywordActions，可选关键词动作（不进 tools schema）；
                有绑定时会自动追加到 system prompt 末尾的 <keyword_action> 块
        """
        # 智能体的名称
        self.name = name

        # 运行需要的实例
        self.llm = llm
        self._init_tools(tools, name)
        self.keyword_actions = keyword_actions
        self.mcp_client = mcp
        # 上下文管理器解析：显式参数 > agent_runtime 自带的 > 新建默认
        if context_manager is None:
            if agent_runtime is not None:
                context_manager = agent_runtime.context_manager
            if context_manager is None:  # runtime 自己也没带，兜底新建一个
                context_manager = ContextManager()
        self.context_manager = context_manager
        # 初始化MCP
        self._mcp_to_tools(mcp)
        self.events = AgentEvents() if events is None else events
        if system_prompt is not None:
            self.context_manager.set_system_message(system_prompt)
        # 没给 system_prompt 就**不注入任何默认提示词**：
        # 要么沿用 context_manager 自带的（如 CodingContextManager），要么就没有
        # system 消息。角色设定是产品决策，框架不该替你选。
        # 想要现成的可以用 `Prompt("tina").prompt` 自己传。
        self._inject_keyword_actions_prompt()

        if agent_runtime is None:
            self.runtime = ToolCallingAgentRuntime(
                self.llm,
                self.tools,
                self.context_manager,
                self.events,
                max_tool_loop=max_tool_loop,
                mcp_client=mcp,
                keyword_actions=self.keyword_actions,
            )
        else:
            self.set_runtime(agent_runtime)
        self.other_agents = []

    def set_runtime(self, runtime: BaseAgentRuntime) -> None:
        """替换运行时，并把它需要的引用同步过去

        直接用 ``agent.runtime = xxx`` 也行，但那样得自己记得同步
        ``context_manager`` / ``keyword_actions``，漏一个就会两边各说各话
        （运行时用的是旧上下文管理器 → 模型看到的和 Agent 维护的不是一份）。

        自定义运行时如果想拿到 Agent 本身的引用（比如要在一轮推理前后回调
        Agent），实现 ``attach(agent)`` 即可，这里会调用它。
        """
        self.runtime = runtime
        # 运行时必须跟着当前 Agent 的上下文管理器走
        runtime.context_manager = self.context_manager
        # keyword_actions 只在运行时自己没有时才补，别覆盖它自己的配置
        if (
            self.keyword_actions is not None
            and getattr(runtime, "keyword_actions", None) is None
        ):
            runtime.keyword_actions = self.keyword_actions
        attach = getattr(runtime, "attach", None)
        if callable(attach):
            attach(self)

    def set_keyword_actions(self, keyword_actions: KeywordActions | None) -> None:
        """挂载或替换 KeywordActions；会同步更新 system prompt 末尾的说明块。"""
        self.keyword_actions = keyword_actions
        if hasattr(self, "runtime") and self.runtime is not None:
            self.runtime.keyword_actions = keyword_actions
        self._inject_keyword_actions_prompt()

    def _strip_keyword_action_block(self, prompt: str) -> str:
        if not prompt:
            return ""
        return _KEYWORD_ACTION_BLOCK_RE.sub("", prompt).rstrip()

    def _inject_keyword_actions_prompt(self) -> None:
        """
        将 KeywordActions 说明块追加到 system prompt 末尾：
        <keyword_action>...</keyword_action>
        """
        existing = self.context_manager.get_system_message() or ""
        prompt = self._strip_keyword_action_block(existing)
        block = ""
        if self.keyword_actions is not None:
            block = self.keyword_actions.build_prompt_block()

        if block:
            wrapped = f"<keyword_action>\n{block}\n</keyword_action>"
            new_prompt = f"{prompt}\n\n{wrapped}" if prompt else wrapped
            logger.warn("使用了关键词动作，会影响你的系统提示词")
        else:
            new_prompt = prompt

        # 没变化就不动 —— 否则「没给 system_prompt 也没关键词」的情况下，
        # 这里会凭空造出一条 content 为空的 system 消息。
        if new_prompt == existing:
            return
        self.context_manager.set_system_message(new_prompt)

    def build_keyword_actions_prompt_block(self) -> str:
        """生成可拼进 system prompt 的关键词动作说明块。"""
        if self.keyword_actions is None:
            return ""
        return self.keyword_actions.build_prompt_block()

    def _init_tools(self, tools, name):
        if tools is None:
            self._create_self_tools(name)
        elif isinstance(tools, list):
            self._create_self_tools(name)
            self.tools.add_tools(tools)
        elif isinstance(tools, Tools):
            self.tools = tools

    def _create_self_tools(self, name):
        self.tools = Tools(
                name="_self",
                metadata={
                    "name": name,
                    "description": "Agent自己的工具包，实例化时指定的工具包会被添加到这个工具包里面",
                },
            )

    @property
    def state(self) -> AgentState:
        """
        获取当前Agent的状态
        """
        return self.runtime.state

    def add_tools(self, tools: Tools | list[Tools]) -> None:
        """
        添加工具包
        """
        self.tools.add_tools(tools)

    # 事件管理
    def add_on_stream_chunk_handler(self, func: callable | list[callable]):
        """
        在大模型处理用户输入时，每处理一个chunk，都会调用此函数
        需要事件处理函数接受下面的参数：
        chunk: dict[str,str] or AgentResponse
        """
        self.events.add_on_stream_chunk_handler(func)

    def add_before_tool_call_handler(self, func: callable | list[callable]):
        """
        在执行工具调用之 前
        需要事件处理函数接受下面的参数：
        tool_name: str,tool_arguments: dict,
        """
        self.events.add_before_tool_call_handler(func)

    def add_after_tool_call_handler(self, func: callable | list[callable]):
        """
        在执行工具调用之 后
        需要事件处理函数接受下面的参数：
        tool_name: str,tool_arguments: dict,tool_result: any
        """
        self.events.add_after_tool_call_handler(func)

    def add_before_tool_calls_handler(self, func: callable | list[callable]):
        """
        在工具调用被大模型处理之前
        需要事件处理函数接受下面的参数：
        tool_calls: list[dict[str,str]]
        """
        self.events.add_before_tool_calls_handler(func)

    def add_after_tool_calls_handler(self, func: callable | list[callable]):
        """
        在工具调用被大模型处理之后
        需要事件处理函数接受下面的参数：
        tool_calls: list[dict[str,str]]
        """
        self.events.add_after_tool_calls_handler(func)

    def add_on_tool_confirmation_handler(self, func: callable):
        """
        如果一个工具被登记为需要验证猜可以运行，请监听此事件
        需要事件处理函数接受下面的参数：
        tool_name: str tool_arguments: dict
        """
        self.events.add_on_tool_confirmation_handler(func)

    def add_before_user_instruction_handler(self, func: callable | list[callable]):
        """
        在用户输入被大模型处理之前
        需要事件处理函数接受下面的参数：
        user_message: str
        """
        self.events.add_before_user_instruction_handler(func)

    def add_after_user_instruction_handler(self, func: callable | list[callable]):
        """
        在用户输入被大模型处理之后
        需要事件处理函数接受下面的参数：
        user_message: str assistant_message: str
        """
        self.events.add_after_user_instruction_handler(func)

    def before_tool_call(self):
        """
        在执行工具调用之 前
        需要事件处理函数接受下面的参数：
        tool_name: str,tool_arguments: dict,
        """
        return self.events.before_tool_call()

    def after_tool_call(self):
        """
        在执行工具调用之 后
        需要事件处理函数接受下面的参数：
        tool_name: str,tool_arguments: dict,tool_result: any
        """
        return self.events.after_tool_call()

    def before_tool_calls(self):
        """
        在工具调用被大模型处理之前
        需要事件处理函数接受下面的参数：
        tool_calls: list[dict[str,str]]
        """
        return self.events.before_tool_calls()

    def after_tool_calls(self):
        """
        在工具调用被大模型处理之后
        需要事件处理函数接受下面的参数：
        tool_calls: list[dict[str,str]]
        """
        return self.events.after_tool_calls()

    def before_user_instruction(self):
        """
        在用户输入被大模型处理之前
        需要事件处理函数接受下面的参数：
        user_message: str
        """
        return self.events.before_user_instruction()

    def after_user_instruction(self):
        """
        在用户输入被大模型处理之后
        需要事件处理函数接受下面的参数：
        user_message: str assistant_message: str
        """
        return self.events.after_user_instruction()

    def on_tool_confirmation(self):
        """
        如果一个工具被登记为需要验证才可以运行，请监听此事件
        需要事件处理函数接受下面的参数：
        tool_name: str tool_arguments: dict
        """
        return self.events.on_tool_confirmation()

    def on_stream_chunk(self):
        """
        当大模型生成一个结果时，会触发此事件
        需要事件处理函数接受下面的参数：
        chunk: dict 或者 AgentResponse
        """
        return self.events.on_stream_chunk()

    def on_turn_end(self):
        """
        在每次推理完结后执行，不需要参数
        """
        return self.events.on_turn_end()

    def add_on_turn_end_handler(self, func: callable | list[callable]):
        """
        在每次推理完结后执行，不需要参数
        """
        self.events.add_on_turn_end_handler(func)

    def before_llm_call(self):
        """
        在每一次 LLM 调用之前触发（含工具循环的每一轮），不需要参数。
        这是安全的上下文注入点。
        """
        return self.events.before_llm_call()

    def add_before_llm_call_handler(self, func: callable | list[callable]):
        """
        在每一次 LLM 调用之前触发（含工具循环的每一轮），不需要参数。
        """
        self.events.add_before_llm_call_handler(func)

    def on_usage(self):
        """
        每次 LLM 请求返回 usage 时触发

        需要事件处理函数接受下面的参数：
        usage: tina.utils.Usage
        """
        return self.events.on_usage()

    def add_on_usage_handler(self, func: callable | list[callable]):
        """
        每次 LLM 请求返回 usage 时触发

        需要事件处理函数接受下面的参数：
        usage: tina.utils.Usage
        """
        self.events.add_on_usage_handler(func)

    def _mcp_to_tools(self, MCP):
        """如果传入了MCP，则将MCP的工具集加入到当前的工具集中"""
        try:
            if MCP is not None:
                self.mcp_client = MCP
                _tools = self.mcp_client.to_tina_tools()
                self.tools.add_tools(_tools)
        except Exception as e:
            raise e

    def refresh_mcp_tools(self) -> None:
        """按当前 MCP 连接重新合并工具（新增 / 移除 server 后调用）

        ``add_mcp_server`` / ``remove_mcp_server`` 会调用它；这样动态增删的 MCP
        服务其工具才会真正进入工具集（既可被模型调用，也能在 TUI 的 `#tools` 看到）。
        """
        if self.mcp_client is None:
            return
        try:
            new_tools = self.mcp_client.to_tina_tools()
        except Exception:  # noqa: BLE001 连接异常时不打断
            return
        subs = getattr(self.tools, "_sub_bundles", None)
        if subs is not None:
            subs[:] = [b for b in subs if b.instance_name != "mcp"]
        try:
            self.tools.add_tools(new_tools)
        except Exception:  # noqa: BLE001 工具集未命名等情况下静默跳过
            pass

    @property
    def messages(self) -> list:
        """当前上下文的消息对象列表（活引用，永远和 context_manager 同步）

        读它总是拿到最新的那一份（不会因为换过 context_manager 而拿到旧列表）。
        赋值等价于 `context_manager.set_messages(...)`。

        往里 append 原生 dict 会当场抛 TypeError —— 那是 0.7.3 的写法，
        现在要加 OpenAI 格式的消息请用 `add_messages([...])` 或 `set_raw_messages([...])`。
        """
        return self.context_manager.get_messages()

    @messages.setter
    def messages(self, value) -> None:
        self.context_manager.set_messages(value)

    def get_messages(self) -> list:
        """
        获取当前Agent的完整消息列表（包含 system 系统提示词）

        返回的是**消息对象**（`Message` / `ToolCalls`），改了立刻生效。
        要 OpenAI wire format 的 `list[dict]`，用 `get_raw_messages()`。
        """
        return self.messages

    def get_raw_messages(self) -> list[dict]:
        """
        获取 OpenAI wire format 的消息列表（`list[dict]`）

        喂 LLM、存盘、或者交给不认 tina 对象的老代码时用这个。
        """
        return self.context_manager.get_raw_messages()

    def set_raw_messages(self, messages: list[dict]) -> None:
        """
        用 OpenAI wire format 的 `list[dict]` 替换整个上下文
        """
        self.context_manager.set_raw_messages(messages)

    def get_conversation(self) -> list:
        """
        获取当前Agent的对话消息列表（不包含 system 系统提示词）

        返回的是**消息对象**；要 wire format 用 `get_raw_conversation()`。
        """
        return self.context_manager.get_conversation()

    def get_raw_conversation(self) -> list[dict]:
        """
        获取不含 system 的 OpenAI wire format 对话列表（`list[dict]`）

        存盘 / 导出 / 交给老代码时用这个。
        """
        return self.context_manager.get_raw_conversation()

    def copy_conversation(self) -> list:
        """获取对话消息对象的深拷贝（不含 system），改它不影响上下文"""
        return self.context_manager.copy_conversation()

    def set_context_manager(self, context_manager: ContextManager) -> None:
        """
        替换上下文管理器，并同步给运行时

        `messages` 是 property，会自动跟着新的 context_manager 走，不需要再手动同步。

        Args:
            context_manager: 新的上下文管理器
        """
        self.context_manager = context_manager
        self.runtime.context_manager = context_manager

    def clear_messages(self) -> None:
        """
        清理当前Agent的消息列表，只保留前三个系统消息
        """
        self.context_manager.clear_messages()

    def get_tools(self) -> list:
        """
        获取当前Agent的工具列表
        """
        return self.tools.get_tools()

    def get_system_prompt(self) -> str:
        """
        获取当前Agent的提示词
        """
        return self.context_manager.get_system_message()

    def set_system_prompt(self, prompt: str) -> None:
        """
        设置系统提示词
        Args:
            prompt: 系统提示词
        """
        self.context_manager.set_system_message(prompt)
        self._inject_keyword_actions_prompt()

    def get_last_tool_call(self) -> ToolCall | None:
        """
        获取最近一次工具调用信息
        Returns:
            ToolCall | None: 最近一次工具调用，如果没有则返回 None
        """
        calls = self.context_manager.get_tool_calls()
        if not calls:
            return None
        return ToolCall(calls[-1])

    def get_last_tool_result(self) -> dict | None:
        """
        获取最近一次工具调用的结果
        Returns:
            dict | None: 最近一次工具调用结果，如果没有则返回 None
        """
        results = self.context_manager.get_tools_result()
        return results[-1] if results else None

    def connect_agent(self, agent: "Agent" | list["Agent"]):
        """
        与另一个Agent共享消息列表
        Args:
            agent:Agent对象
        """
        if type(agent) == list:
            for _agent in agent:
                self.other_agents.append(_agent)
        else:
            self.other_agents.append(agent)

    def disconnect_agent(self, agent: "Agent" | list["Agent"]):
        """
        与另一个Agent断开连接
        Args:
            agent:Agent对象
        """
        if type(agent) == list:
            for _agent in agent:
                self.other_agents.remove(_agent)
        else:
            self.other_agents.remove(agent)

    def add_message(
        self, role: str = None, content: str = None, name: str = None
    ) -> None:
        """
        添加消息
        """
        if role is None or content is None:
            raise TinaError("role和content参数不能为空")
        if role == "user":
            self.context_manager.add_user_message(content)
            return
        elif role == "assistant":
            self.context_manager.add_assistant_message(content, name)
            return

    def add_messages(self, messages: list[dict[str, str]] = None) -> None:
        """
        在当前的Agent添加新的消息
        Args:
            messages:消息列表，可以一次性添加多个消息,格式为[{"role": "user", "content": "你好，我是用户"}]
        """
        self.context_manager.add_messages(messages)

    def get_tools_call_result(self) -> list:
        """
        获取当前Agent的工具调用结果列表
        """
        return self.context_manager.get_tools_result()

    def get_tools_call(self) -> list:
        return self.context_manager.get_tool_calls()

    @overload
    def add_mcp_server(
        self,
        server_id: str,
        *,
        type: StdioType,
        command: str,
        args: Optional[List[str]] = None,
        env: Optional[Dict[str, str]] = None,
        max_retries: int = 3,
        timeout: int = 90,
    ) -> bool: ...

    @overload
    def add_mcp_server(
        self,
        server_id: str,
        *,
        type: RemoteType,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        max_retries: int = 3,
        timeout: int = 90,
    ) -> bool: ...

    def add_mcp_server(
        self,
        server_id: str,
        *,
        type: str,
        command: Optional[str] = None,
        args: Optional[List[str]] = None,
        env: Optional[Dict[str, str]] = None,
        url: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        max_retries: int = 3,
        timeout: int = 90,
    ) -> bool:
        """
        添加MCP服务器
        Args:
            server_id:服务器ID
            type:传输类型（`stdio` / `sse` / `http`）
            command:`stdio` 类型的启动命令
            args:`stdio` 类型的命令参数
            env:`stdio` 类型的环境变量
            url:`sse` / `http` 类型的服务地址
            headers:`sse` / `http` 类型的请求头
            max_retries:最大重试次数
            timeout:超时时间
        """
        if self.mcp_client is not None:
            ok = self.mcp_client.add_server(
                server_id,
                type=type,
                command=command,
                args=args,
                env=env,
                url=url,
                headers=headers,
                max_retries=max_retries,
                timeout=timeout,
            )
            self.refresh_mcp_tools()
            return ok
        else:
            raise ValueError("MCP客户端未初始化，请先初始化MCP客户端")

    def remove_mcp_server(self, server_id: str) -> bool:
        """
        移除MCP服务器
        Args:
            server_id:服务器ID
        """
        if self.mcp_client is not None:
            ok = self.mcp_client.remove_server(server_id)
            self.refresh_mcp_tools()
            return ok
        else:
            raise ValueError("MCP客户端未初始化，请先初始化MCP客户端")

    def get_mcp_server_info(
        self, server_id: str = None
    ) -> Union[Dict[str, Any], List[Dict[str, Any]]]:
        """
        获取MCP服务器信息
        Args:
            server_id:服务器ID，如果不传入，则返回所有服务器信息
        """
        if self.mcp_client is not None:
            return self.mcp_client.get_server_info(server_id)
        else:
            raise ValueError("MCP客户端未初始化，请先初始化MCP客户端")

    @overload
    def predict(
        self,
        instruction: str = None,
        temperature: float = 0.5,
        top_p: float = 0.9,
        top_k: int = 1,
        min_p: float = 0.0,
        stream: Literal[True] = True,
    ) -> Generator[AgentResponse, None, None]: ...

    @overload
    def predict(
        self,
        instruction: str = None,
        temperature: float = 0.5,
        top_p: float = 0.9,
        top_k: int = 1,
        min_p: float = 0.0,
        stream: Literal[False] = False,
    ) -> AgentResponse: ...

    def predict(
        self,
        instruction: str = None,
        temperature: float = 0.5,
        top_p: float = 0.9,
        top_k: int = 1,
        min_p: float = 0.0,
        stream: bool = True,
    ):
        """
        调用agent进行生成文本回复，默认流式输出
        """
        if stream:

            def gen():
                for chunk in self.runtime.run_prediction_stream(
                    instruction,
                    temperature,
                    top_p,
                    top_k,
                    min_p,
                ):
                    yield AgentResponse(**chunk)

            return gen()
        else:
            result = self.runtime.run_prediction_no_stream(
                instruction,
                temperature,
                top_p,
                top_k,
                min_p,
            )
            return AgentResponse(**result)

    async def apredict(
        self,
        instruction: str = None,
        temperature: float = 0.5,
        top_p: float = 0.9,
        top_k: int = 1,
        min_p: float = 0.0,
    ) -> AsyncGenerator[AgentResponse, None]:
        """
        异步版本的 predict，流式输出,如果需要非流式的输出，请使用 apredict_no_stream
        """
        async for chunk in self.runtime.arun_prediction_stream(
            instruction,
            temperature,
            top_p,
            top_k,
            min_p,
        ):
            yield AgentResponse(**chunk)

    async def apredict_no_stream(
        self,
        instruction: str = None,
        temperature: float = 0.5,
        top_p: float = 0.9,
        top_k: int = 1,
        min_p: float = 0.0,
    ) -> AgentResponse:
        """
        异步版本的 predict，非流式输出,如果需要流式的输出，请使用 apredict
        """
        result = await self.runtime.arun_prediction_no_stream(
            instruction,
            temperature,
            top_p,
            top_k,
            min_p,
        )
        return AgentResponse(**result)
