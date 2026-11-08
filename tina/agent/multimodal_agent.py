"""
编写者：王出日
日期：2026，3，13
版本 0.5.0
功能：Agent类，实现了智能体的功能。
包含：
Agent类：基础智能体类，默认支持API调用
AgentByLocalModel类：本地模型智能体类，继承自Agent
"""

from __future__ import annotations

from typing import (
    List,
    Literal,
    Union,
    Generator,
    Iterator,
    Dict,
    Any,
    AsyncGenerator,
    overload,
)

from ..llm.base_multimodal_api import BaseMultimodalAPI
from .core.tools import Tools
from .core.keyword_actions import KeywordActions
from ..mcp.client import MCPClient
from .core.prompt import Prompt
from .core.context_manager import MultimodalContextManager
from .core.agent_runtime import BaseAgentRuntime, ToolCallingMutilemodalAgentRuntime
from .core.events import AgentEvents

from .agent import Agent
from .core.agent_response import AgentResponse


class MultimodalAgent(Agent):
    """
    基础智能体类，默认支持API调用方式
    默认实现了ToolCallingAgent
    """

    llm: BaseMultimodalAPI
    tools: Tools

    def __init__(
        self,
        llm: BaseMultimodalAPI,
        tools: Tools | list[Tools],
        system_prompt: str = None,
        mcp: MCPClient = None,
        events: AgentEvents = None,
        context_manager: MultimodalContextManager = None,
        agent_runtime: BaseAgentRuntime = None,
        max_tool_loop: int = 30,
        name: str = "None",
        keyword_actions: KeywordActions = None,
    ):
        """
        实例化一个Agent对象

        Args:
            LLM: tina.BaseAPI类型，调用的LLM对象
            tools: tina.Tools类型，工具集
            sys_prompt: str 系统提示词
            MCP: tina.MCPClient类型，MCP客户端对象，如果不传入，则不进行MCP调用。
            events: tina.AgentEvents类型，事件管理器，用于管理事件，
            context_manager: tina.ContextManager类型，上下文管理器，
            agent_runtime: tina.BaseAgentRuntime类型，运行时，
            max_tool_loop: int 默认30，最多循环次数
            name: str 智能体名字，用于多Agent区分
            keyword_actions: KeywordActions，可选关键词动作

        注意：框架**不管理上下文长度**。历史会一直增长，裁剪/压缩策略由
        使用者决定 —— 传入自己的 `context_manager`，覆写它的
        `limit_messages()`，或在上层做压缩。默认的 `MultimodalContextManager`
        不做任何裁剪，工具结果也原样保留。
        """
        # 智能体的名称
        self.name = name

        # 运行需要的实例
        self.llm = llm
        self._init_tools(tools, name)
        self.keyword_actions = keyword_actions

        self.tools_call_result = []
        self.tools_call = []
        self.mcp_client = mcp
        # 上下文管理器解析：显式参数 > agent_runtime 自带的 > 新建默认
        if context_manager is None:
            if agent_runtime is not None:
                context_manager = agent_runtime.context_manager
            if context_manager is None:  # runtime 自己也没带，兜底新建一个
                context_manager = MultimodalContextManager(tools=self.tools)
        self.context_manager = context_manager
        # 初始化MCP
        self._mcp_to_tools(mcp)
        self.events = AgentEvents() if events is None else events
        if system_prompt is not None:
            self.context_manager.set_system_message(system_prompt)
        elif not self.context_manager.get_system_message():
            # 未显式给 system_prompt 时，保留传入的 context_manager 自带的系统提示；
            # 只有它没有系统提示时才填默认。
            self.context_manager.set_system_message(Prompt("tina").prompt)
        self._inject_keyword_actions_prompt()
        # 初始化消息，可以直接使用context_manager来修改messages
        self.messages = self.context_manager.get_messages()
        self.other_agents = []

        if agent_runtime is None:
            self.runtime = ToolCallingMutilemodalAgentRuntime(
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

    def set_runtime(self, runtime: BaseAgentRuntime) -> None:
        """替换运行时，并把它需要的引用同步过去

        直接用 ``agent.runtime = xxx`` 也行，但那样得自己记得同步
        ``context_manager`` / ``keyword_actions``，漏一个就会两边各说各话。

        自定义运行时如果想拿到 Agent 本身的引用（比如要在一轮推理前后回调
        Agent），实现 ``attach(agent)`` 即可，这里会调用它。
        """
        self.runtime = runtime
        runtime.context_manager = self.context_manager
        if (
            self.keyword_actions is not None
            and getattr(runtime, "keyword_actions", None) is None
        ):
            runtime.keyword_actions = self.keyword_actions
        attach = getattr(runtime, "attach", None)
        if callable(attach):
            attach(self)

    def set_context_manager(self, context_manager: MultimodalContextManager) -> None:
        """
        替换上下文管理器，并同步给运行时与 messages

        Args:
            context_manager: 新的上下文管理器
        """
        self.context_manager = context_manager
        self.runtime.context_manager = context_manager
        self.messages = context_manager.get_messages()

    @overload
    def predict(
        self,
        instruction: str = None,
        image: str | list[str] = None,
        audio: str | list[str] = None,
        url: str | list[str] = None,
        temperature: float = 0.5,
        top_p: float = 0.9,
        top_k: int = 1,
        min_p: float = 0.0,
        file_id: str | list[str] = None,
        stream: Literal[True] = True,
    ) -> Generator[AgentResponse, None, None]: ...

    @overload
    def predict(
        self,
        instruction: str = None,
        image: str | list[str] = None,
        audio: str | list[str] = None,
        url: str | list[str] = None,
        temperature: float = 0.5,
        top_p: float = 0.9,
        top_k: int = 1,
        min_p: float = 0.0,
        file_id: str | list[str] = None,
        stream: Literal[False] = False,
    ) -> AgentResponse: ...
    def predict(
        self,
        instruction: str = None,
        image: str | list[str] = None,
        audio: str | list[str] = None,
        url: str | list[str] = None,
        temperature: float = 0.5,
        top_p: float = 0.9,
        top_k: int = 1,
        min_p: float = 0.0,
        file_id: str | list[str] = None,
        stream: bool = True,
    ):
        """
        调用agent进行生成文本回复，默认流式输出
        """
        if stream:
            return self.runtime.run_prediction_stream(
                instruction,
                image,
                audio,
                url,
                temperature,
                top_p,
                top_k,
                min_p,
                file_id,
            )
        else:

            return self.runtime.run_prediction_no_stream(
                instruction,
                image,
                audio,
                url,
                temperature,
                top_p,
                top_k,
                min_p,
                file_id,
            )

    async def apredict(
        self,
        instruction: str = None,
        image: str | list[str] = None,
        audio: str | list[str] = None,
        url: str | list[str] = None,
        temperature: float = 0.5,
        top_p: float = 0.9,
        top_k: int = 1,
        min_p: float = 0.0,
        file_id: str | list[str] = None,
    ) -> AsyncGenerator[AgentResponse, None]:
        """
        异步版本的 predict，默认流式输出
        """
        async for chunk in self.runtime.arun_prediction_stream(
            instruction,
            image,
            audio,
            url,
            temperature,
            top_p,
            top_k,
            min_p,
            file_id,
        ):
            yield AgentResponse(**chunk)

    async def apredict_no_stream(
        self,
        instruction: str = None,
        image: str | list[str] = None,
        audio: str | list[str] = None,
        url: str | list[str] = None,
        temperature: float = 0.5,
        top_p: float = 0.9,
        top_k: int = 1,
        min_p: float = 0.0,
        file_id: str | list[str] = None,
    ) -> AgentResponse:
        result = await self.runtime.arun_prediction_no_stream(
            instruction,
            image,
            audio,
            url,
            temperature,
            top_p,
            top_k,
            min_p,
            file_id,
        )
        return AgentResponse(**result)
