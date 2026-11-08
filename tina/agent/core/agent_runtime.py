from ...llm.base_api import BaseAPI
from ...llm.base_multimodal_api import BaseMultimodalAPI
from ...mcp import MCPClient
from .tools import Tools
from .context_manager import BaseContextManager
from typing import Generator
from .state import AgentState
from .events import AgentEvents
from ...utils.usage import Usage


class BaseAgentRuntime:
    """
    Agent运行时环境，包含LLM、工具、系统提示等信息
    可以继承并重写对应的方法：
    run_prediction_no_stream(instruction: str = None,...) 同步版本的非流式预测流程
    run_prediction_stream(instruction: str = None,...) 同步版本的流式预测流程
    arun_prediction_no_stream(instruction: str = None,...) 异步版本的非流式预测流程
    arun_prediction_stream(instruction: str = None,...) 异步版本的流式预测流程
    我提供了工具执行的方法，只需要传递tool_calls参数：
    _execute_tool(_tool_calls) 同步版本的工具执行方法
    _aexecute_tool(_tool_calls) 异步版本的工具执行方法
    """

    llm: BaseAPI
    tools: Tools
    context_manager: BaseContextManager
    mcp_client: MCPClient
    state: AgentState

    def __init__(
        self, llm, tools, context_manager, events=None, mcp_client=None, keyword_actions=None
    ):
        self.llm = llm
        self.tools = tools
        self.context_manager = context_manager
        self.mcp_client = mcp_client
        self.events: AgentEvents = events
        self.keyword_actions = keyword_actions
        self.state = AgentState.IDLE

    def attach(self, agent) -> None:
        """拿到所属 Agent 的引用（可选实现，默认什么也不做）

        绝大多数运行时只依赖 ``llm`` / ``tools`` / ``context_manager``，
        不需要 Agent 本身。自定义运行时如果确实要回调 Agent（例如在每轮
        推理前做上下文压缩、读 Agent 的运行时状态），覆写这个方法把引用
        存下来即可 —— ``Agent.set_runtime()`` 会调用它。

        注意：拿到 agent 后也别去 ``setattr(agent, "_xxx", ...)`` 挂私有状态，
        那是隐式契约，IDE 和类型检查都发现不了。需要跨对象共享状态，
        就给它一个公开的属性或方法。
        """
        return

    def run_prediction_no_stream(
        self,
        instruction: str = None,
        temperature: float = 0.5,
        top_p: float = 0.9,
        top_k: int = 1,
        min_p: float = 0.0,
    ):
        """
        非流式的预测
        """
        self._reset_keyword_buffer()
        self._instruction(instruction)

    def run_prediction_stream(
        self,
        instruction: str = None,
        temperature: float = 0.5,
        top_p: float = 0.9,
        top_k: int = 1,
        min_p: float = 0.0,
    ):
        """
        流式的预测
        """
        self._reset_keyword_buffer()
        self._instruction(instruction)

    async def arun_prediction_no_stream(
        self,
        instruction: str = None,
        temperature: float = 0.5,
        top_p: float = 0.9,
        top_k: int = 1,
        min_p: float = 0.0,
    ):
        self._reset_keyword_buffer()
        await self._ainstruction(instruction)

    async def arun_prediction_stream(
        self,
        instruction: str = None,
        temperature: float = 0.5,
        top_p: float = 0.9,
        top_k: int = 1,
        min_p: float = 0.0,
    ):
        self._reset_keyword_buffer()
        await self._ainstruction(instruction)

    def _reset_keyword_buffer(self):
        if self.keyword_actions is not None:
            self.keyword_actions.reset_buffer()

    def _filter_stream_content(self, content: str) -> str:
        """Hide 在事件之前：只过滤 content，reasoning_content 原样透传。"""
        if self.keyword_actions is None:
            return content or ""
        return self.keyword_actions.filter_visible(content or "")

    def _flush_stream_visible(self) -> str:
        if self.keyword_actions is None:
            return ""
        return self.keyword_actions.flush_visible()

    def _emit_visible_content_chunk(
        self, content: str = "", usage=None, source: dict = None
    ) -> dict | None:
        """
        组装并触发可见 content chunk。content 应为已过滤文本。

        source 存在时就地复用它（保留 usage / timing 等字段），只覆盖 content；
        无可见内容、无 usage、无 timing 时不发射。
        """
        has_timing = bool(source) and source.get("timing") is not None
        if not content and usage is None and not has_timing:
            return None
        if source is not None:
            chunk = source
            chunk["role"] = chunk.get("role") or "assistant"
            chunk["content"] = content or ""
        else:
            chunk = {"role": "assistant", "content": content or ""}
            if usage is not None:
                chunk["usage"] = usage
        self.events.trigger_on_stream_chunk(chunk)
        return chunk

    async def _aemit_visible_content_chunk(
        self, content: str = "", usage=None, source: dict = None
    ) -> dict | None:
        has_timing = bool(source) and source.get("timing") is not None
        if not content and usage is None and not has_timing:
            return None
        if source is not None:
            chunk = source
            chunk["role"] = chunk.get("role") or "assistant"
            chunk["content"] = content or ""
        else:
            chunk = {"role": "assistant", "content": content or ""}
            if usage is not None:
                chunk["usage"] = usage
        await self.events.atrigger_on_stream_chunk(chunk)
        return chunk

    def _record_usage(self, usage_raw) -> None:
        """把一次 LLM 返回的 usage 归一化后通过 on_usage 事件广播"""
        usage = Usage.from_raw(usage_raw)
        if usage is not None:
            self.events.trigger_on_usage(usage)

    async def _arecord_usage(self, usage_raw) -> None:
        usage = Usage.from_raw(usage_raw)
        if usage is not None:
            await self.events.atrigger_on_usage(usage)

    def _check_keyword_actions(self, text: str):
        """assistant 正文凑齐后触发（含 tool_calls 前的中间段）；匹配用原文。"""
        if self.keyword_actions is not None and text:
            self.keyword_actions.check(text)

    async def _acheck_keyword_actions(self, text: str):
        """异步路径；支持 async 绑定函数。"""
        if self.keyword_actions is not None and text:
            await self.keyword_actions.acheck(text)

    def _instruction(self, instruction):
        if instruction is not None:
            instruction = self.events.trigger_before_user_instruction(
                user_message=instruction
            )
            self.context_manager.add_user_message(instruction)

    async def _ainstruction(self, instruction):
        if instruction is not None:
            instruction = await self.events.atrigger_before_user_instruction(
                user_message=instruction
            )
            self.context_manager.add_user_message(instruction)

    def _ensure_tool_results(self, _tool_calls) -> None:
        """保证「已经写进上下文的 tool_calls」都配齐了 tool 消息

        OpenAI 格式是硬性要求：带 `tool_calls` 的 assistant 消息后面必须紧跟
        全部对应的 tool 消息，少一条整份上下文就**永久非法** —— 之后每次请求
        都 400（DeepSeek 的原文：`An assistant message with 'tool_calls' must be
        followed by tool messages responding to each 'tool_call_id'`）。

        正常路径由 `add_tool_calls_result()` 一次写齐，但下面几种情况会漏：
        工具执行被 cancel / 消费者在流式 `yield` 处 break / 某个工具抛 BaseException。
        所以异常路径上补一条「被中断」的占位结果，再把原异常原样抛出去。

        幂等：已经存在的 tool_call_id 不会被重复补。
        """
        written = {
            message.get("tool_call_id")
            for message in self.context_manager.get_messages()
            if message.get("role") == "tool"
        }
        # 只补「上下文里**确实声明过**的 tool_calls」。流式路径是先 yield 再写
        # add_tool_calls，消费者 break 时压根没声明过，这时补 tool 消息反而会造出
        # 另一种非法上下文（tool 消息没有对应的 assistant(tool_calls)）。
        declared = set()
        for message in self.context_manager.get_messages():
            if message.get("role") == "assistant":
                for call in message.get("tool_calls") or []:
                    declared.add(call.get("id"))
        missing = [
            call
            for call in (_tool_calls or [])
            if call.get("id") in declared and call.get("id") not in written
        ]
        if not missing:
            return

        # tool_name 故意留空：多模态上下文管理器会拿它去查「这个工具是不是返回
        # 图片」，而占位文本不是文件路径，填了只会多打一条「文件不存在」的警告，
        # 还可能在上下文里多塞一条无用的 user 消息。
        self.context_manager.add_tool_calls_result(
            [
                {
                    "tool_call_id": call.get("id"),
                    "tool_name": None,
                    "content": "该次工具调用被中断，未产生结果",
                }
                for call in missing
            ]
        )

    def _execute_tool(self, _tool_calls) -> str:
        """执行工具调用并返回结果"""

        # before_tool_calls 事件
        self.events.trigger_before_tool_calls(_tool_calls)

        # 默认工具执行方式
        try:
            tool_result = self.tools.execute(
                _tool_calls, self.mcp_client, events=self.events
            )
        except BaseException:
            # 工具结果没写进上下文就把异常抛出去 → 上下文留下孤儿 tool_calls
            self._ensure_tool_results(_tool_calls)
            raise
        self.context_manager.add_tool_calls_result(tool_result)

        # after_tool_calls 事件
        self.events.trigger_after_tool_calls(tool_result)

        return tool_result

    async def _aexecute_tool(self, _tool_calls) -> str:
        """异步执行工具调用并返回结果"""

        await self.events.atrigger_before_tool_calls(_tool_calls)

        try:
            tool_result = await self.tools.aexecute(
                _tool_calls, self.mcp_client, events=self.events
            )
        except BaseException:
            # 打断（CancelledError）/ 生成器被关闭（GeneratorExit）都走这里
            self._ensure_tool_results(_tool_calls)
            raise
        self.context_manager.add_tool_calls_result(tool_result)

        # after_tool_calls 事件
        await self.events.atrigger_after_tool_calls(tool_result)

        return tool_result


class ToolCallingAgentRuntime(BaseAgentRuntime):
    def __init__(
        self,
        llm: BaseAPI,
        tools: Tools,
        context_manager: BaseContextManager,
        events,
        max_tool_loop: int = 30,
        mcp_client: MCPClient = None,
        keyword_actions=None,
    ):
        super().__init__(
            llm, tools, context_manager, events, mcp_client, keyword_actions
        )
        self.max_tool_loop = max_tool_loop

    def run_prediction_no_stream(
        self,
        instruction: str = None,
        temperature: float = 0.5,
        top_p: float = 0.9,
        top_k: int = 1,
        min_p: float = 0.0,
    ) -> dict:
        super().run_prediction_no_stream(instruction, temperature, top_p, top_k, min_p)
        counter = 0
        while counter < self.max_tool_loop:
            self.events.trigger_before_llm_call()
            self.state = AgentState.THINKING
            llm_response = self.llm.predict_no_stream(
                messages=self.context_manager.get_messages(),
                temperature=temperature,
                tools=self.tools.get_tools_for_llm(),
                top_p=top_p,
                top_k=top_k,
                min_p=min_p,
            )
            self._record_usage(llm_response.get("usage"))

            if "tool_calls" in llm_response:
                self.state = AgentState.TOOL_CALLING
                _content = llm_response.get("content") or ""
                if _content:
                    self._check_keyword_actions(_content)
                    self.context_manager.add_assistant_message(_content)
                _tool_calls = llm_response["tool_calls"]
                self.context_manager.add_tool_calls(_tool_calls)
                self._execute_tool(_tool_calls)

                counter += 1

                continue
            else:
                self.state = AgentState.RESPONDING
                _, llm_response["content"] = self.events.trigger_after_user_instruction(
                    user_message=instruction, assistant_message=llm_response["content"]
                )
                self.context_manager.add_assistant_message(llm_response["content"])
                self._check_keyword_actions(llm_response["content"])
                # 用户输入后事件（同步非流式）

                self.events.trigger_on_turn_end()
                return llm_response
        self.events.trigger_on_turn_end()
        self.state = AgentState.IDLE
        if counter >= self.max_tool_loop:
            self.state = AgentState.ERROR
            raise RuntimeError(f"超过了最大工具循环次数{self.max_tool_loop}")

    def run_prediction_stream(
        self, instruction=None, temperature=0.5, top_p=0.9, top_k=1, min_p=0
    ) -> Generator[dict, None, None]:
        super().run_prediction_stream(instruction, temperature, top_p, top_k, min_p)
        counter = 0
        while counter < self.max_tool_loop:
            self.events.trigger_before_llm_call()
            tool_called = False
            llm_response = self.llm.predict_stream(
                messages=self.context_manager.get_messages(),
                tools=self.tools.get_tools_for_llm(),
                temperature=temperature,
                top_p=top_p,
                top_k=top_k,
                min_p=min_p,
            )
            content_parts: list = []
            reasoning_buffer: str = ""

            self.state = AgentState.RESPONDING

            for chunk in llm_response:
                if chunk.get("content") is None:
                    chunk["content"] = ""
                self._record_usage(chunk.get("usage"))

                if "tool_name" in chunk or "tool_arguments" in chunk:
                    self.state = AgentState.TOOL_CALLING
                    self.events.trigger_on_stream_chunk(chunk)
                    yield chunk
                # id用于检验这次的工具传输有没有断流 如果没有id则说明这次的工具调用是不完整的
                elif "tool_calls" in chunk and chunk["id"] != "":
                    whole_content = "".join(content_parts)

                    if whole_content:
                        self.context_manager.add_assistant_message(whole_content)
                        self._check_keyword_actions(whole_content)

                    content_parts = []
                    reasoning_buffer = ""

                    self.events.trigger_on_stream_chunk(chunk)
                    try:
                        yield chunk
                        # 先写 assistant(tool_calls) 再执行，但**不能**写在 yield
                        # 之前：消费者 break 后生成器可能迟迟不被关闭，上下文就会
                        # 留下没有对应 tool 消息的 tool_calls（之后每次请求都 400）
                        self.context_manager.add_tool_calls(
                            tool_calls=chunk["tool_calls"]
                        )
                        results = self._execute_tool(chunk["tool_calls"])
                    except BaseException:
                        # 执行期间被打断：已写入的 tool_calls 必须补齐 tool 消息
                        self._ensure_tool_results(chunk["tool_calls"])
                        raise
                    for result in results:
                        self.events.trigger_on_stream_chunk(result)
                        yield result

                    counter += 1
                    tool_called = True
                    # 进入下一轮循环
                    break

                elif "reasoning_content" in chunk:
                    self.state = AgentState.THINKING
                    reasoning_content = chunk.get("reasoning_content", "")
                    if reasoning_content:
                        reasoning_buffer += reasoning_content
                        reasoning_content_chunk = {
                            "role": "assistant",
                            "reasoning_content": reasoning_content,
                            "content": "",
                        }
                        self.events.trigger_on_stream_chunk(reasoning_content_chunk)
                        yield reasoning_content_chunk
                else:
                    content = chunk.get("content", "")
                    usage = chunk.get("usage")
                    if content:
                        content_parts.append(content)
                    visible = (
                        self._filter_stream_content(content) if content else ""
                    )
                    emitted = self._emit_visible_content_chunk(
                        visible, usage, source=chunk
                    )
                    if emitted is not None:
                        yield emitted

            whole_content = "".join(content_parts)
            if whole_content:
                _, whole_content = self.events.trigger_after_user_instruction(
                    user_message=instruction, assistant_message=whole_content
                )
                self.context_manager.add_assistant_message(whole_content)
                self._check_keyword_actions(whole_content)
                # 用户输入后事件（同步流式）

            if tool_called:
                continue
            break
        flush = self._flush_stream_visible()
        if flush:
            emitted = self._emit_visible_content_chunk(flush)
            if emitted is not None:
                yield emitted
        self.events.trigger_on_turn_end()
        self.state = AgentState.IDLE

        if counter >= self.max_tool_loop:
            self.state = AgentState.ERROR
            raise RuntimeError(f"超过了最大工具循环次数{self.max_tool_loop}")

    async def arun_prediction_no_stream(
        self, instruction=None, temperature=0.5, top_p=0.9, top_k=1, min_p=0
    ):
        await super().arun_prediction_no_stream(
            instruction, temperature, top_p, top_k, min_p
        )
        counter = 0
        while counter < self.max_tool_loop:
            await self.events.atrigger_before_llm_call()
            self.state = AgentState.THINKING
            llm_result = await self.llm.apredict(
                messages=self.context_manager.get_messages(),
                temperature=temperature,
                tools=self.tools.get_tools_for_llm(),
                top_p=top_p,
                top_k=top_k,
                min_p=min_p,
            )
            await self._arecord_usage(llm_result.get("usage"))
            if "tool_calls" in llm_result:
                self.state = AgentState.TOOL_CALLING
                _content = llm_result.get("content") or ""
                if _content:
                    await self._acheck_keyword_actions(_content)
                    self.context_manager.add_assistant_message(_content)
                _tool_calls = llm_result["tool_calls"]
                self.context_manager.add_tool_calls(_tool_calls)
                await self._aexecute_tool(_tool_calls)

                counter += 1

                continue
            else:
                self.state = AgentState.RESPONDING
                _, llm_result["content"] = (
                    await self.events.atrigger_after_user_instruction(
                        user_message=instruction,
                        assistant_message=llm_result["content"],
                    )
                )
                self.context_manager.add_assistant_message(llm_result["content"])
                await self._acheck_keyword_actions(llm_result["content"])
                # 用户输入后事件（异步非流式）

                await self.events.atrigger_on_turn_end()
                return llm_result
        await self.events.atrigger_on_turn_end()
        self.state = AgentState.IDLE
        if counter >= self.max_tool_loop:
            self.state = AgentState.ERROR
            raise RuntimeError(f"超过了最大工具循环次数{self.max_tool_loop}")

    async def arun_prediction_stream(
        self, instruction=None, temperature=0.5, top_p=0.9, top_k=1, min_p=0
    ):
        await super().arun_prediction_stream(
            instruction, temperature, top_p, top_k, min_p
        )
        counter = 0
        while counter < self.max_tool_loop:
            await self.events.atrigger_before_llm_call()
            tool_called = False
            llm_response = await self.llm.apredict(
                messages=self.context_manager.get_messages(),
                tools=self.tools.get_tools_for_llm(),
                temperature=temperature,
                top_p=top_p,
                top_k=top_k,
                min_p=min_p,
                stream=True,
            )
            content_parts: list = []
            reasoning_buffer: str = ""
            self.state = AgentState.RESPONDING
            async for chunk in llm_response:
                if chunk.get("content") is None:
                    chunk["content"] = ""
                await self._arecord_usage(chunk.get("usage"))

                if "tool_name" in chunk or "tool_arguments" in chunk:
                    await self.events.atrigger_on_stream_chunk(chunk)
                    self.state = AgentState.TOOL_CALLING
                    yield chunk

                elif "tool_calls" in chunk and chunk["id"] != "":
                    whole_content = "".join(content_parts)

                    if whole_content:
                        self.context_manager.add_assistant_message(whole_content)
                        await self._acheck_keyword_actions(whole_content)

                    content_parts = []
                    reasoning_buffer = ""

                    await self.events.atrigger_on_stream_chunk(chunk)
                    try:
                        yield chunk
                        # 先写 assistant(tool_calls) 再执行，但**不能**写在 yield
                        # 之前：消费者 break 后生成器可能迟迟不被关闭，上下文就会
                        # 留下没有对应 tool 消息的 tool_calls（之后每次请求都 400）
                        self.context_manager.add_tool_calls(
                            tool_calls=chunk["tool_calls"]
                        )
                        results = await self._aexecute_tool(chunk["tool_calls"])
                    except BaseException:
                        # 打断（CancelledError）/ 执行期异常：已写入的必须补齐
                        self._ensure_tool_results(chunk["tool_calls"])
                        raise
                    for result in results:
                        await self.events.atrigger_on_stream_chunk(result)
                        yield result

                    counter += 1
                    tool_called = True
                    # 进入下一轮循环
                    break

                elif "reasoning_content" in chunk:
                    self.state = AgentState.THINKING
                    reasoning_content = chunk.get("reasoning_content", "")
                    if reasoning_content:
                        reasoning_buffer += reasoning_content
                        reasoning_content_chunk = {
                            "role": "assistant",
                            "reasoning_content": reasoning_content,
                            "content": "",
                        }
                        await self.events.atrigger_on_stream_chunk(
                            reasoning_content_chunk
                        )
                        yield reasoning_content_chunk
                else:
                    content = chunk.get("content", "")
                    usage = chunk.get("usage")
                    if content:
                        content_parts.append(content)
                    visible = (
                        self._filter_stream_content(content) if content else ""
                    )
                    emitted = await self._aemit_visible_content_chunk(
                        visible, usage, source=chunk
                    )
                    if emitted is not None:
                        yield emitted

            whole_content = "".join(content_parts)
            if whole_content:
                _, whole_content = await self.events.atrigger_after_user_instruction(
                    user_message=instruction, assistant_message=whole_content
                )
                self.context_manager.add_assistant_message(whole_content)
                await self._acheck_keyword_actions(whole_content)
                # 用户输入后事件（异步流式）

            if tool_called:
                continue
            break
        flush = self._flush_stream_visible()
        if flush:
            emitted = await self._aemit_visible_content_chunk(flush)
            if emitted is not None:
                yield emitted
        await self.events.atrigger_on_turn_end()
        self.state = AgentState.IDLE

        if counter >= self.max_tool_loop:
            self.state = AgentState.ERROR
            raise RuntimeError(f"超过了最大工具循环次数{self.max_tool_loop}")


class ToolCallingMutilemodalAgentRuntime(BaseAgentRuntime):
    """多模态 Agent 运行时（支持图片 / 音频 / URL / file_id 输入）

    名字里的 `Mutilemodal` 是历史拼写错误（应为 `Multimodal`）。为了不破坏
    已有代码，这个旧名字保留；新代码请用文件末尾的别名
    `ToolCallingMultimodalAgentRuntime`，两者是同一个类。
    """

    def __init__(
        self,
        llm: BaseMultimodalAPI,
        tools: Tools,
        context_manager: BaseContextManager,
        events,
        max_tool_loop: int = 30,
        mcp_client: MCPClient = None,
        keyword_actions=None,
    ):
        self.llm = llm
        self.tools = tools
        self.context_manager = context_manager
        self.events = events
        self.mcp_client = mcp_client
        self.keyword_actions = keyword_actions
        self.max_tool_loop = max_tool_loop
        self.state = AgentState.IDLE

    def run_prediction_no_stream(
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
    ) -> dict:
        self._reset_keyword_buffer()
        self.context_manager.add_user_message(
            instruction=instruction,
            image=image,
            audio=audio,
            url=url,
            file_id=file_id,
        )
        counter = 0
        while counter < self.max_tool_loop:
            self.events.trigger_before_llm_call()
            self.state = AgentState.THINKING
            llm_response = self.llm.predict_no_stream(
                messages=self.context_manager.get_messages(),
                temperature=temperature,
                tools=self.tools.get_tools_for_llm(),
                top_p=top_p,
                top_k=top_k,
                min_p=min_p,
            )
            self._record_usage(llm_response.get("usage"))

            if "tool_calls" in llm_response:
                self.state = AgentState.TOOL_CALLING
                _content = llm_response.get("content") or ""
                if _content:
                    self._check_keyword_actions(_content)
                    self.context_manager.add_assistant_message(_content)
                _tool_calls = llm_response["tool_calls"]
                self.context_manager.add_tool_calls(_tool_calls)
                self._execute_tool(_tool_calls)

                counter += 1

                continue
            else:
                self.state = AgentState.RESPONDING
                self.context_manager.add_assistant_message(llm_response["content"])
                # 用户输入后事件（同步非流式）
                llm_assistant_message = llm_response["content"]
                _, llm_assistant_message = self.events.trigger_after_user_instruction(
                    user_message=instruction, assistant_message=llm_assistant_message
                )
                self._check_keyword_actions(llm_assistant_message)
                self.events.trigger_on_turn_end()
                return llm_response
        self.events.trigger_on_turn_end()
        self.state = AgentState.IDLE
        if counter >= self.max_tool_loop:
            self.state = AgentState.ERROR
            raise RuntimeError(f"超过了最大工具循环次数{self.max_tool_loop}")

    def run_prediction_stream(
        self,
        instruction: str = None,
        image: str | list[str] = None,
        audio: str | list[str] = None,
        url: str | list[str] = None,
        temperature: float = 0.5,
        top_p: float = 0.9,
        top_k: int = 1,
        min_p: float = 0,
        file_id: str | list[str] = None,
    ) -> Generator[dict, None, None]:
        self._reset_keyword_buffer()
        self.context_manager.add_user_message(
            instruction=instruction,
            image=image,
            audio=audio,
            url=url,
            file_id=file_id,
        )
        counter = 0
        while counter < self.max_tool_loop:
            self.events.trigger_before_llm_call()

            tool_called = False
            llm_response = self.llm.predict_stream(
                messages=self.context_manager.get_messages(),
                tools=self.tools.get_tools_for_llm(),
                temperature=temperature,
                top_p=top_p,
                top_k=top_k,
                min_p=min_p,
            )
            content_parts: list = []
            reasoning_buffer: str = ""

            self.state = AgentState.RESPONDING

            for chunk in llm_response:
                if chunk.get("content") is None:
                    chunk["content"] = ""
                self._record_usage(chunk.get("usage"))

                if "tool_name" in chunk or "tool_arguments" in chunk:
                    self.events.trigger_on_stream_chunk(chunk)
                    self.state = AgentState.TOOL_CALLING

                    yield chunk

                elif "tool_calls" in chunk and chunk["id"] != "":
                    whole_content = "".join(content_parts)

                    if whole_content:
                        self.context_manager.add_assistant_message(whole_content)
                        self._check_keyword_actions(whole_content)

                    content_parts = []
                    reasoning_buffer = ""

                    self.events.trigger_on_stream_chunk(chunk)
                    try:
                        yield chunk
                        # 先写 assistant(tool_calls) 再执行，但**不能**写在 yield
                        # 之前：消费者 break 后生成器可能迟迟不被关闭，上下文就会
                        # 留下没有对应 tool 消息的 tool_calls（之后每次请求都 400）
                        self.context_manager.add_tool_calls(
                            tool_calls=chunk["tool_calls"]
                        )
                        results = self._execute_tool(chunk["tool_calls"])
                    except BaseException:
                        # 执行期间被打断：已写入的 tool_calls 必须补齐 tool 消息
                        self._ensure_tool_results(chunk["tool_calls"])
                        raise
                    for result in results:
                        self.events.trigger_on_stream_chunk(result)
                        yield result

                    counter += 1
                    tool_called = True
                    # 进入下一轮循环
                    break

                elif "reasoning_content" in chunk:

                    self.state = AgentState.THINKING

                    reasoning_content = chunk.get("reasoning_content", "")
                    if reasoning_content:
                        reasoning_buffer += reasoning_content
                        reasoning_content_chunk = {
                            "role": "assistant",
                            "reasoning_content": reasoning_content,
                            "content": "",
                        }
                        self.events.trigger_on_stream_chunk(reasoning_content_chunk)
                        yield reasoning_content_chunk
                else:
                    content = chunk.get("content", "")
                    usage = chunk.get("usage")
                    if content:
                        content_parts.append(content)
                    visible = (
                        self._filter_stream_content(content) if content else ""
                    )
                    emitted = self._emit_visible_content_chunk(
                        visible, usage, source=chunk
                    )
                    if emitted is not None:
                        yield emitted

            whole_content = "".join(content_parts)
            if whole_content:
                # 用户输入后事件（同步流式）
                _, whole_content = self.events.trigger_after_user_instruction(
                    user_message=instruction, assistant_message=whole_content
                )
                self.context_manager.add_assistant_message(whole_content)
                self._check_keyword_actions(whole_content)

            if tool_called:
                continue
            break

        flush = self._flush_stream_visible()
        if flush:
            emitted = self._emit_visible_content_chunk(flush)
            if emitted is not None:
                yield emitted
        self.events.trigger_on_turn_end()
        self.state = AgentState.IDLE

        if counter >= self.max_tool_loop:

            self.state = AgentState.ERROR

            raise RuntimeError(f"超过了最大工具循环次数{self.max_tool_loop}")

    async def arun_prediction_no_stream(
        self,
        instruction: str = None,
        image: str | list[str] = None,
        audio: str | list[str] = None,
        url: str | list[str] = None,
        temperature=0.5,
        top_p=0.9,
        top_k=1,
        min_p=0,
        file_id: str | list[str] = None,
    ):
        self._reset_keyword_buffer()
        self.context_manager.add_user_message(
            instruction=instruction,
            image=image,
            audio=audio,
            url=url,
            file_id=file_id,
        )
        counter = 0
        while counter < self.max_tool_loop:
            await self.events.atrigger_before_llm_call()
            self.state = AgentState.THINKING
            llm_result = await self.llm.apredict(
                messages=self.context_manager.get_messages(),
                temperature=temperature,
                tools=self.tools.get_tools_for_llm(),
                top_p=top_p,
                top_k=top_k,
                min_p=min_p,
            )
            await self._arecord_usage(llm_result.get("usage"))
            if "tool_calls" in llm_result:
                self.state = AgentState.TOOL_CALLING
                _content = llm_result.get("content") or ""
                if _content:
                    await self._acheck_keyword_actions(_content)
                    self.context_manager.add_assistant_message(_content)
                _tool_calls = llm_result["tool_calls"]
                self.context_manager.add_tool_calls(_tool_calls)
                await self._aexecute_tool(_tool_calls)

                counter += 1

                continue
            else:
                self.state = AgentState.RESPONDING
                self.context_manager.add_assistant_message(llm_result["content"])
                # 用户输入后事件（异步非流式）
                _, llm_result["content"] = (
                    await self.events.atrigger_after_user_instruction(
                        user_message=instruction,
                        assistant_message=llm_result["content"],
                    )
                )
                await self._acheck_keyword_actions(llm_result["content"])
                await self.events.atrigger_on_turn_end()
                return llm_result
        await self.events.atrigger_on_turn_end()
        self.state = AgentState.IDLE
        if counter >= self.max_tool_loop:
            self.state = AgentState.ERROR
            raise RuntimeError(f"超过了最大工具循环次数{self.max_tool_loop}")

    async def arun_prediction_stream(
        self,
        instruction: str = None,
        image: str | list[str] = None,
        audio: str | list[str] = None,
        url: str | list[str] = None,
        temperature=0.5,
        top_p=0.9,
        top_k=1,
        min_p=0,
        file_id: str | list[str] = None,
    ):
        self._reset_keyword_buffer()
        self.context_manager.add_user_message(
            instruction=instruction,
            image=image,
            audio=audio,
            url=url,
            file_id=file_id,
        )
        counter = 0
        while counter < self.max_tool_loop:
            await self.events.atrigger_before_llm_call()
            tool_called = False
            llm_response = await self.llm.apredict(
                messages=self.context_manager.get_messages(),
                tools=self.tools.get_tools_for_llm(),
                temperature=temperature,
                top_p=top_p,
                top_k=top_k,
                min_p=min_p,
                stream=True,
            )
            content_parts: list = []
            reasoning_buffer: str = ""
            self.state = AgentState.RESPONDING
            async for chunk in llm_response:
                if chunk.get("content") is None:
                    chunk["content"] = ""
                await self._arecord_usage(chunk.get("usage"))

                if "tool_name" in chunk or "tool_arguments" in chunk:
                    await self.events.atrigger_on_stream_chunk(chunk)
                    self.state = AgentState.TOOL_CALLING
                    yield chunk

                elif "tool_calls" in chunk and chunk["id"] != "":
                    whole_content = "".join(content_parts)

                    if whole_content:
                        self.context_manager.add_assistant_message(whole_content)
                        await self._acheck_keyword_actions(whole_content)

                    content_parts = []
                    reasoning_buffer = ""

                    await self.events.atrigger_on_stream_chunk(chunk)
                    try:
                        yield chunk
                        # 先写 assistant(tool_calls) 再执行，但**不能**写在 yield
                        # 之前：消费者 break 后生成器可能迟迟不被关闭，上下文就会
                        # 留下没有对应 tool 消息的 tool_calls（之后每次请求都 400）
                        self.context_manager.add_tool_calls(
                            tool_calls=chunk["tool_calls"]
                        )
                        results = await self._aexecute_tool(chunk["tool_calls"])
                    except BaseException:
                        # 打断（CancelledError）/ 执行期异常：已写入的必须补齐
                        self._ensure_tool_results(chunk["tool_calls"])
                        raise
                    for result in results:
                        await self.events.atrigger_on_stream_chunk(result)
                        yield result

                    counter += 1
                    tool_called = True
                    # 进入下一轮循环
                    break

                elif "reasoning_content" in chunk:
                    self.state = AgentState.THINKING
                    reasoning_content = chunk.get("reasoning_content", "")
                    if reasoning_content:
                        reasoning_buffer += reasoning_content
                        reasoning_content_chunk = {
                            "role": "assistant",
                            "reasoning_content": reasoning_content,
                            "content": "",
                        }
                        await self.events.atrigger_on_stream_chunk(
                            reasoning_content_chunk
                        )
                        yield reasoning_content_chunk
                else:
                    content = chunk.get("content", "")
                    usage = chunk.get("usage")
                    if content:
                        content_parts.append(content)
                    visible = (
                        self._filter_stream_content(content) if content else ""
                    )
                    emitted = await self._aemit_visible_content_chunk(
                        visible, usage, source=chunk
                    )
                    if emitted is not None:
                        yield emitted

            whole_content = "".join(content_parts)
            if whole_content:
                _, whole_content = await self.events.atrigger_after_user_instruction(
                    user_message=instruction, assistant_message=whole_content
                )

                self.context_manager.add_assistant_message(whole_content)
                await self._acheck_keyword_actions(whole_content)
                # 用户输入后事件（异步流式）

            if tool_called:
                continue
            break
        flush = self._flush_stream_visible()
        if flush:
            emitted = await self._aemit_visible_content_chunk(flush)
            if emitted is not None:
                yield emitted
        await self.events.atrigger_on_turn_end()
        self.state = AgentState.IDLE

        if counter >= self.max_tool_loop:
            self.state = AgentState.ERROR
            raise RuntimeError(f"超过了最大工具循环次数{self.max_tool_loop}")


# 拼写修正别名：`Mutilemodal` → `Multimodal`。
# 旧名字保留，避免破坏下游代码；新代码请用这个。
ToolCallingMultimodalAgentRuntime = ToolCallingMutilemodalAgentRuntime
