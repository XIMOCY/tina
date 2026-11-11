# agent层
## Agent类
Agent类是tina里面对代理（智能体）的基本封装  
它满足下面的构成:  
Agent = llm+Tools+Context manager  
它默认实现的是ToolCalling的智能体  
也叫做ReAct 模式  
### 实例化一个Agent
下面是一个最简单的agent实例化示例
```python
from tina import Agent,Tools
from tina.llm import BaseAPI

llm=BaseAPI() #使用了tina.env
tools=Tools()
agent = Agent(
    llm=llm,
    tools=tools,
    system_prompt="你是一个优秀的助手..."
)
```
Agent的实例化参数十分丰富，它分为下面几种:
1. 必要的参数，agent的基础 ；
2.  tina用于管理Agent运行时的类；
3.  快捷参数，用于快速给Agent提供一些参数。


| 参数名称  | 参数类型  | 默认值 |参数含义 | 
|----| ---- | ---- |---- |
|  llm |  tina.llm.BaseAPI |必填|Agent的大脑| 
|  tools |  tina.Tools |None|Agent的工具包，不传入时使用内部空工具集|
|  keyword_actions |  tina.KeywordActions |None|可选关键词动作（不进 tools schema，见 [keyword_actions.md](./keyword_actions.md)）|
|  system_prompt | str |None|Agent的系统提示词。**不传就没有**（框架不注入默认人设）；传了会覆盖 context_manager 自带的系统提示|  
|  mcp |  tina.mcp.MCPClient |None|MCP客户端用于链接MCP生态| 
|  events |  tina.AgentEvents |None|Agent的事件管理类| 
|  context_manager |  tina.ContextManager |None|上下文管理器，不传入时自动新建一个空的|
|  max_tool_loop |  int |100|自带的runtime支持的最大工具执行循环| 
| agent_runtime | tina.agent.core.agent_runtime.BaseAgentRuntime |None|Agent运行的逻辑类；None 时内部使用 ToolCallingAgentRuntime| 
|  name |  str |None|Agent的名字|   

mcp参数在这里你可以一样视为Tools，他们都是可以被Agent调用的工具包  
上面提到的 context_manager，agent_runtime可以看专门的文档

> **不再提供默认提示词。** `Agent(llm=..., tools=...)` 不传 `system_prompt` 时，
> 上下文里**没有** system 消息（除非 context_manager 自带，比如
> `CodingContextManager`）。角色设定是产品决策，框架不该替你选。
> 想要现成的可以自己传 `tina.agent.core.prompt.Prompt("tina").prompt`。

> **框架不管上下文长度。** 默认的 `ContextManager` 不做任何裁剪，工具结果也原样保留 ——
> 历史会一直增长，直到模型的窗口撑爆。裁剪/压缩策略由你自己决定：
> 传一个自己的 `context_manager`，或覆写它的 `limit_messages()`。
> （0.8.0 之前这里有 `max_context_length` / `max_tool_result_length` 两个参数，
> 现在已移除。）
### 状态 state 属性
你可以直接访问Agent的状态属性
```python
...
# 假设使用了实例化里面的代码
print(agent.state)
```
agent.state的类型为AgentState  
> 关于AgentState，请看agent层的文档的后面的AgentState类

|名称|值|含义|
|----|----|----|
|IDLE|“idle”|Agent空闲中，不在输出状态|
|RESPONDING|“responding”|Agent正在输出中|
|THINKING|“thinking”|推理模型流式输出时表示处于输出推理块的状态，非流式表示等待大模型层完整输出的状态|
|TOOL_CALLING|“tool_calling”|Agent正在使用工具|
|ON_TOOL_CONFIRM|“on_tool_confirm”|Agent使用的工具需要验证状态|
|ERROR|“error”|Agent出错了|
### 使用agent类输出 predict apredict
这是agent最关键的输出方法，也许你应该还记得，在llm层，我们用的是相同的方法名称  
同样的，apredict是对应的异步方法  
Agent的`predict`方法和llm的有很大的不同，在Agent中，一次`predict`会被视为一个完整的工作闭环：

它自动执行大模型输出的工具调用本返回结果，然后再一次让大模型根据工具的结果继续进行，由大模型决定什么时候结束  
虽然这样设计，但是也请你把`predict`方法视为一个原子动作，它并不是其他框架里面定义的run方法，请你自由的操控这个方法。
```python
agent.predict(
    instruction="",
    temperature=0.5,
    top_p=0.9,
    top_k=1,
    min_p=0.0,
    stream=True
)

async for chunk in agent.apredict(
    instruction="",
    temperature=0.5,
    top_p=0.9,
    top_k=1,
    min_p=0.0
)
# 异步的非流式方法修改为了：
await agent.apredict_no_stream()
```
| 参数名称 | 类型 | 默认值 | 描述 |
| :--- | :--- | :--- | :--- |
| **`instruction`** | `str` | `None` | **用户指令**。本次需要 Agent 执行的具体任务内容或对话文本。 |
| **`temperature`** | `float` | `0.5` | **采样温度**。控制生成的随机性。Agent 默认使用 0.5 以确保逻辑推理的稳定性。 |
| **`top_p`** | `float` | `0.9` | **核采样**。模型只从累积概率达到该值的词集中进行选择，过滤低频词。 |
| **`top_k`** | `int` | `1` | **Top-K 采样**。限制模型只考虑概率最高的前 K 个词，设为 1 时趋向于贪婪搜索（最确定路径）。 |
| **`min_p`** | `float` | `0.0` | **最小概率采样**。仅考虑概率相对于最可能词达到一定比例的词，进一步精简输出。 |
| **`stream`** | `bool` | `True` | **流式输出**。默认为 `True`。开启后将返回生成器，实时输出推理过程与内容。 |
`predict`方法根据参数`stream`的不同有不同的返回值：

1. 非流式 （stream = False）：
返回一个如下的dict
```python
{
    "role": "assistant",
    "content": "...",
}
我强烈建议都使用流式模式来使用agent，在非流式的情况下，agent执行的动作不会立刻返回，而是自己运行了完之后，再返回*最终*的结果

2. 流式（stream = True）：
以下的内容会一直出现：
{
    "role":"assistant",
    "content":"..."
}
当出现了tool_name时，Agent会先返回工具名称，让开发者可以提前知道大模型使用了什么工具：
{
    "role":"assistant",
    "content":"...",
    "tool_name":"...",
}
接下来工具参数会以片段的方式一段一段的输出
{
    "role":"assistant",
    "content":"...",
    "tool_arguments":"...",
    "tool_name":"..." #在多个工具调用中，这个tool_name帮助你区分工具调用
}
出现了tool_calls之后，Agent会自动地执行工具，然后返回下面的结果，角色会变为tool，内容是工具返回的结果：
{
    "role":"tool"
    "content":"...",
    "tool_name":"..."
}
注意如果是思考模型。思考内容会在reasoning_content里面：
{
    "role":"assistant",
    "content":"...",
    "reasoning_content":""
}
然后会接着返回正常的输出
```
### 消息管理 get_messages get_conversation clear_messages get_system_prompt add_message add_messages get_tools_call_result get_tools_call
#### 获取完整的消息列表 get_messages
不需要接受参数，返回值参考如下：
```python
[
    {"role": "system","content":""},
    {"role": "user","content":""},
    ...
    {"role": "assistant","content":""},
    {"role": "assistant","content":"","tool_calls":[]},
    {"role": "tool","content":""},
]
```
#### 获取对话消息列表 get_conversation
不需要接受参数，返回不含 `system` 系统提示词的对话消息列表（仅 `user`/`assistant`/`tool`），参考如下：
```python
[
    {"role": "user","content":""},
    ...
    {"role": "assistant","content":""},
    {"role": "tool","content":""},
]
```
#### 清空消息列表 clear_messages
不需要接受参数，没有返回值  
它会把**系统提示词一起清空**，如需保留请重新调用 `set_system_prompt`
#### 获取系统提示词 get_system_prompt
不需要接受参数，返回值为str类型  
#### 添加消息 add_message
接受下面的参数：
| 参数名称 | 类型 | 默认值 | 描述 |
| :--- | :--- | :--- | :--- |
| **`role`** | `str` | `None` | **这次消息的身份**。实际支持 `"user"`、`"assistant"`（传入 `"system"` 会被忽略，请用 `set_system_prompt`）|
| **`content`** | `str` | `None` | **消息内容**。消息的具体内容|
| **`name`** | `str` | `None` | **名称**。只在指定了`role`为`"assistant"`时使用，表示这个消息的是哪个Agent|
#### 添加消息列表 add_messages
接受一个符合openai 规范的消息列表:
```python
[
    {"role": "system","content":""},
    {"role": "user","content":""},
    {"role": "assistant","content":""},
]
```
#### 获取工具调用结果 get_tools_call_result
获取工具调用结果，返回值为list
```python
[
    {
        "role": "tool",
        "content": "",
        "tool_name": "",
        "result": "",
        "tool_call_id": ""
    }
]
```
> 注意：这里没有 `tool_call` 字段；只有直接调用 `context_manager.add_tool_call_result(...)` 时才会额外带上它。
#### 获取工具调用 get_tools_call
返回值为list
```python
[]
```
### 事件回调

Agent 通过事件系统把运行过程开放出来 —— **想插一脚就用它，别改内部**。

```python
@agent.before_llm_call()
async def auto_compact():
    ...      # 每次请求 LLM 前都会触发，处理器可以是 async
```

11 个事件的触发时机、参数、返回值规则，以及「该用事件 / 包一层 / 换 runtime」的决策指南，
都在 **[events.md](events.md)**。

> 核心要点：事件处理器可以是同步或异步的，但**异步处理器只在 `apredict` 时执行**，
> 同步 `predict` 会跳过。

## MultimodalAgent类
它是一个多模态的Agent类，继承自Agent类。  
主要是在predict方法中添加了额外的参数，  
其他的例如事件管理，都是一致的
### 实例化一个MutlimodalAgent
只有llm的参数支持的不一样，在多模态的agent中，你需要传递多模态的llm
```python
from tina import MultimodalAgent,Tools
from tina.llm import BaseMultimodalAPI
mllm = BaseMultimodalAPI() #一样可以使用tina.env文件
tools = Tools()

magent = MultimodalAgent(
    llm=mllm,
    tools=tools
)
```
### 使用MultimodalAgent输出 predict apredict
和Agent类的方法名称是一致的，但是参数多出了以下的参数：
| 参数名称 | 类型 | 默认值 | 描述 |
| :--- | :--- | :--- | :--- |
| **`image`** | `str`|`list[str]` | `None` | **图片路径**。图片的本地路径 |
| **`audio`** | `str`|`list[str]` | `None` | **音频路径**。音频的本地路径 |
| **`url`** | `str`|`list[str]` | `None` | **url** 多模态内容的url |
在`tina`中，你输入的路径会被自动化的转化为base64编码，然后传递给llm，  
输出值和Agent类一致
### 多模态工具
在MutlimodalAgent中，可以使用多模态的工具，  
多模态工具可以参考Tools类文档，指的是下面这样的工具：
```python
from tina import Tools,MultimodalAgent
from tina.llm import BaseMultimodalAPI
mllm = BaseMultimodalAPI()
tools = Tools()
# 在注册时指定返回参数
@tools.register(return_image=True)
async def read_image(image_path):
    """
    读取图片
    """
    return image_path
agent = MultimodalAgent(
    llm=mllm,
    tools=tools
)
```
当你在注册工具的时候指定了下面的参数的时候，`tina`会自动地帮你把返回地图片路径转化为base64编码，并传递给llm，如果说你地路径出现了问题 ，也不需要担心，只有合法的路径才会被转化
| **`return_image`** | `bool` | `False` | **图片回传**。针对多模态 Agent。若工具返回图片路径，Tina 会自动将图片转为 Base64 并喂给模型“观看”。 |
| **`return_audio`** | `bool` | `False` | **音频回传**。针对多模态 Agent。工具返回的音频数据会自动提交给支持音频分析的模型。 |
| **`return_url`** | `bool` | `False` | **URL 回传**。针对多模态 Agent。自动将工具返回的资源 URL 链接给模型进行进一步访问。 |
> **注意：**：请不要同时指定多个返回参数


## AgentEvents 类
AgentEvents 类用于管理 Agent 的事件。
你可以使用这个类，在展示不需要实例化`Agent`的时候使用，
它包含的事件和Agent类的一致，以下是一个示例：
```python
from tina import AgentEvents,Agent,Tools
from tina.llm import BaseAPI
events = AgentEvents()
@events.on_stream_chunk()
def on_stream(chunk):
    print(chunk)
agent = Agent(
    llm = BaseAPI(),
    tools = Tools(),
    events = events,
)
```

## AgentState 类
`AgentState`是字符枚举类，其状态定义可以参考`Agent`类里面的说明
它的主要使用方法如下：
```python
from tina import AgentState

from tina import Agent,Tools
from tina.llm import BaseAPI

agent = Agent(
    llm = BaseAPI(),
    tools = Tools(),
)
if agent.state == AgentState.IDLE:
    ...
elif agent.state == AgentState.RESPONDING:
    ...
elif agent.state == AgentState.THINKING:
    ...
elif agent.state == AgentState.TOOL_CALLING:
    ...
elif agent.state == AgentState.ON_TOOL_CONFIRM:
    ...
elif agent.state == AgentState.ERROR:
    ...
# 如果你不想导入tina.AgentState，你可以使用以下方法：
if agent.state == 'idle':
    ...
elif agent.state == 'responding':
    ...
elif agent.state == 'thinking':
    ...
elif agent.state == 'tool_calling':
    ...
elif agent.state == 'on_tool_confirm':
    ...
elif agent.state == 'error':
    ...
```
## ContextManager 上下文管理器类
`天啊，写文档真是太累了，所以我小小的使用一下ai来帮我写吧`  
在 `tina` 中，`ContextManager` 是 Agent 的“记忆中枢”。它负责维护对话历史消息列表 (`messages`) 与工具调用记录。

**这一层单独成包了：`tina.context`**

```python
from tina.context import (
    ContextManager, MultimodalContextManager, BaseContextManager,
    Message, SystemMessage, UserMessage, AssistantMessage,
    ToolCalls, ToolResultMessage, RawMessage,
    parse_messages, dump_messages, check_pairs,
)
```

| 模块 | 内容 |
|---|---|
| `tina.context.message` | 消息对象 + `parse_messages` / `dump_messages` / `check_pairs` |
| `tina.context.manager` | `BaseContextManager` / `ContextManager` / `MultimodalContextManager` |

> 老路径 `tina.agent.core.context_manager` / `tina.agent.core.message_view` 保留为兼容层
> （转发到新模块），已有代码不用改。

当你创建 `Agent` 时，如果不传 `context_manager` 参数，Tina 会自动实例化一个默认的 `ContextManager`。

> **默认不做任何裁剪。** 这是刻意的设计 —— 框架不替使用者决定「多长算长」。
> 历史会一直增长，`limit_messages()` 是个**空钩子**（只补齐缺失的 `content` 字段），
> 想裁剪就覆写它。

### 编排上下文：`get_messages()` / `get_raw_messages()`

`ContextManager.messages` 里存的是**消息对象**，不是原生 dict：

```python
from tina.context import SystemMessage, UserMessage, AssistantMessage, ToolCalls

cm.set_messages([
    SystemMessage("你是一个有用的助手"),
    UserMessage("帮我看看这个报错"),
    AssistantMessage("我先跑一下测试"),
    ToolCalls(
        calls=[call_1, call_2],                       # 并行调两个工具
        results={call_1["id"]: "结果一",
                 call_2["id"]: "结果二"},
    ),
])

cm.get_messages()       # [SystemMessage, UserMessage, AssistantMessage, ToolCalls]
cm.get_raw_messages()   # OpenAI wire format 的 list[dict]
cm.set_raw_messages(x)  # 用 wire format 替换（存盘读回来用）
cm.copy_messages()      # 深拷贝，改它不影响上下文

# 去掉 system 的「纯对话」版本，存盘 / 导出用
cm.get_conversation()       # 对象列表
cm.get_raw_conversation()   # list[dict]
cm.copy_conversation()      # 深拷贝
```

**`ToolCalls` 是原子单位**：一条 `assistant(tool_calls)` 和它的**全部** `tool` 结果绑在
同一个对象里，物理上删不掉一半。某个 call 没有结果时，序列化会自动补一条
「该次工具调用被中断」—— 所以上下文永远合法，不会出现「assistant 说要调工具但没有
tool 消息」（那种上下文之后每次请求都 400）。

注意 **一条 `ToolCalls` 展开是 1 + N 条 wire 消息**，所以 `len(get_messages())` 不等于
`len(get_raw_messages())`。

其它几个好处：

| 方法 | 说明 |
|---|---|
| `msg.chars()` | 正确统计 `content`（含多模态块列表）+ `reasoning_content` + **`tool_calls` 的 JSON**。最后这项往往占一半以上，手写 `len(content)` 会严重低估 |
| `msg.extra` | 不认识的字段（`name` / `refusal` / 各家私货）原样保留，往返不丢数据 |
| `msg.meta` | 应用自定义元数据，**不会**序列化进 wire format |
| `check_pairs(messages)` | 检查配对问题，返回问题列表（空 = 合法） |
| `set_messages()` | 对象列表和 dict 列表都收，老代码 `set_messages([{...}])` 不用改 |

### 自定义裁剪策略

`limit_messages()` 在每次添加消息后都会被调用，覆写它即可接入自己的策略。例如按字符数滚动截断：

```python
from tina import ContextManager


class RollingWindowCM(ContextManager):
    """超过 MAX 字符就从最老的（非 system）消息开始丢"""

    MAX = 100_000

    def limit_messages(self) -> None:
        super().limit_messages()          # 先补齐 content 字段
        total = sum(m.chars() for m in self.messages)
        i = 1                             # 0 是 system，不动
        while total > self.MAX and i < len(self.messages):
            # 整个 ToolCalls 一起删 —— 它自带全部 tool 结果，
            # 不可能出现「删了 tool 消息忘了删 assistant(tool_calls)」
            total -= self.messages[i].chars()
            self.messages.pop(i)
```

`msg.chars()` 已经把 `content`（含多模态块列表）、`reasoning_content`、
`tool_calls` 的 JSON 都算进去了，不用自己写长度函数。

其他常见做法：按 token 数裁剪、调 LLM 把早期消息总结成摘要再替换、把旧消息归档到向量库后删除。

### 替换上下文管理器
运行时可以用 `agent.set_context_manager(cm)` 替换整个上下文管理器，它会同时更新 Agent、运行时（`agent.runtime.context_manager`）和 `agent.messages` 的引用：

```python
from tina import Agent, Tools

agent = Agent(llm=llm, tools=Tools())
agent.set_context_manager(RollingWindowCM())
```

构造 `Agent` 时：

*   同时传 `context_manager` 与 `agent_runtime` 时，以显式传入的 `context_manager` 为准；
*   只传 `agent_runtime` 时，采用该运行时自带的上下文管理器（不会再新建默认实例）。

### 替换运行时

运行时负责「一轮推理」的流程（LLM 调用 + 工具循环）。想换实现，用 `agent.set_runtime(rt)`，而不是直接 `agent.runtime = rt` —— 它会帮你同步 `context_manager` / `keyword_actions`，并调用运行时的 `attach(agent)`（如果你实现了）：

```python
from tina.agent import ToolCallingAgentRuntime


class MyRuntime(ToolCallingAgentRuntime):
    def attach(self, agent):
        # 需要回调 Agent 才实现它；不需要就别写，基类默认是空方法
        self.agent = agent


agent.set_runtime(MyRuntime(agent.llm, agent.tools, agent.context_manager))
```

> ⚠️ **别在 `attach` 里 `setattr(agent, "_xxx", ...)` 挂私有状态** —— 那是隐式契约，
> IDE 和类型检查都发现不了，读的一方还得靠 `getattr(..., default)` 猜。
> 需要跨对象共享状态，就给它一个公开的属性或方法。

### 复杂场景：包一层，别改内部

`Agent` 的定位是**内核**：只负责「跑一轮推理」。队列、流式分发、多轮压缩、重试、多 Agent 派活，都应该包在外层 —— 那里本来就是异步的，放什么都不别扭。

```python
class ChatAgent:
    def __init__(self):
        self.agent_core = Agent(llm=llm, tools=tools, system_prompt="你是负责聊天的 Agent")
        self.message = Queue(maxsize=10)
        # 别的 Agent 可以给它派活：注册成工具即可
        self.tools.register_tool(tool=self.put_instruction)

    async def put_instruction(self, instruction: str):
        await self.message.put(item=instruction)

    def set_stream_chunk_processer(self, func: callable):
        # 把流式输出暴露出去；tina 支持挂多个处理器
        self.stream_chunk_processer = func
        self.agent_core.add_on_stream_chunk_handler(func)

    async def run(self):
        while True:
            instruction = await self.message.get()
            try:
                await self.prediction(instruction)
            except Exception as e:      # 别让一轮出错把 worker 带走
                print(f"Agent 执行出错: {e}")
            finally:
                self.message.task_done()

    async def prediction(self, instruction):
        await self._maybe_compact()     # ← 压缩放这里，天然异步，不用塞进 runtime
        async for _ in self.agent_core.apredict(instruction=instruction):
            continue
```

`tina.utils.AgentWorker` 是这个模式的**示例实现**（队列 + 串行处理），可以直接抄。
它默认不往 Agent 里塞工具；需要「Agent 自己也能往队列里塞指令」时传
`register_put_tool=True`。

### 主要方法

#### 1. 消息管理基础
这些方法用于直接操作消息列表。

*   **`set_messages(messages: list)`**: 重置整个消息列表。对象列表和 dict 列表都收（自动识别）。通常用于初始化或加载历史存档。
*   **`get_messages() -> list`**: 获取当前完整的消息列表（含 `system` 系统提示词），返回的是**消息对象**（`Message` / `ToolCalls`）。这是 Agent 在每次调用 LLM 前会调用的方法。
*   **`get_raw_messages() -> list[dict]`**: 同一份内容的 OpenAI wire format（喂 LLM、存盘用）。
*   **`set_raw_messages(messages: list[dict])`**: 用 wire format 替换整个上下文（存盘读回来用）。
*   **`copy_messages() -> list`**: 消息对象的深拷贝，改它不影响上下文。
*   **`get_conversation() -> list`**: 获取不含 `system` 的对话消息列表（消息对象），适合展示或导出。
*   **`get_raw_conversation() -> list[dict]`**: 同上，但返回 wire format（**会话存档用这个**）。
*   **`copy_conversation() -> list`**: 同上，但是深拷贝。
*   **`add_messages(messages: list)`**: 批量追加消息列表（对象或 dict 都收），并触发长度限制检查。
*   **`clear_messages()`**: 清空所有对话历史（包括 system prompt、tool_calls 记录等），让 Agent 重新开始。

#### 2. 结构化消息添加
Tina 提供了专门的方法来添加不同类型的消息，确保格式符合 OpenAI 标准。

*   **`add_user_message(message: str)`**:
    *   添加一条用户消息 `{"role": "user", "content": ...}`。
    *   会调用 `limit_messages()`（默认空操作）。
*   **`add_assistant_message(message: str, name: str = None)`**:
    *   添加一条助手回复。
    *   支持 `name` 参数（用于多 Agent 场景标识身份）。
    *   同样会调用 `limit_messages()`。
*   **`add_tool_calls(tool_calls: list)`**:
    *   记录模型发出的工具调用请求。
    *   **自动补全 ID**：如果 `tool_call` 中有 `id` 但缺少 `tool_call_id`，会自动复制填充。
    *   生成一条 `role: assistant` 且包含 `tool_calls` 字段的消息（content 通常为空）。
*   **`add_tool_calls_result(results: list)`** / **`add_tool_call_result(...)`**:
    *   记录工具执行后的结果。
    *   **结果原样保留**，不截断（框架不再替使用者决定多长算长）。
    *   生成一条 `role: tool` 的消息，并关联 `tool_call_id`。
    *   同时内部维护 `tool_calls_result` 列表，方便后续通过 `get_tools_result()` 查询完整历史记录。

#### 3. 系统提示词管理
*   **`get_system_message() -> str`**: 获取当前的系统提示词内容。如果第一条消息不是 system 或列表为空，返回空字符串。
*   **`set_system_message(message: str)`**:
    *   如果列表为空，创建一条 system 消息。
    *   如果第一条消息不是 system，**强制替换**第一条消息为 system。
    *   如果第一条已经是 system，更新其 content。
    *   *注意：这保证了 system prompt 始终锚定在索引 0 的位置。*

#### 4. 高级查询
*   **`get_tool_calls() -> list`**: 获取本轮或历史所有的工具调用请求原始数据。
*   **`get_tools_result() -> list`**: 获取完整的工具执行结果列表（包含 `tool_name`, `result`, `tool_call_id` 等详细信息），而不仅仅是发送给 LLM 的简略版。
*   **`get_tool_result_contents() -> list[str]`**: 仅提取工具结果的纯文本内容列表，方便快速打印或日志记录。


## BaseContextManager 基础上下文管理器类

`BaseContextManager` 是 Tina 中所有上下文管理器的**抽象基类 (Abstract Base Class)**。它定义了 Agent 如何存储、检索和管理对话历史消息的标准接口。

如果你需要实现自定义的记忆策略（例如：将历史记录存入数据库、使用向量检索 RAG、或实现基于语义的自动摘要），你需要继承此类并实现所有标记为 `@abstractmethod` 的方法。

### 导入方式

```python
from tina.agent import BaseContextManager
```

### 类结构定义

```python
from typing import Any
from abc import ABC, abstractmethod

class BaseContextManager(ABC):
    # 存储消息的主列表，格式需符合 OpenAI 标准
    messages: list[dict[str, Any]]

    @abstractmethod
    def set_messages(self, messages: list[dict[str, Any]]) -> None:
        """初始化或重置整个消息列表"""
        pass

    @abstractmethod
    def get_messages(self) -> list[dict[str, Any]]:
        """获取当前完整的消息列表（发送给 LLM 前调用）"""
        pass
    
    def add_user_message(self, message: str) -> list[dict[str, Any]]:
        """添加一条用户消息（默认实现可能为空，建议子类重写）"""
        pass

    @abstractmethod
    def add_tool_calls(self, tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """记录模型发出的工具调用请求"""
        pass

    @abstractmethod
    def add_tool_calls_result(self, tool_calls_result: list[dict[str, Any]]) -> None:
        """批量添加工具执行结果"""
        pass

    @abstractmethod
    def add_assistant_message(self, message: str) -> list[dict[str, Any]]:
        """添加一条助手回复消息"""
        pass

    @abstractmethod
    def clear_messages(self) -> None:
        """清空所有消息历史"""
        pass
```

### 核心接口

你必须在你自定义的子类中实现以下所有抽象方法：

#### 1. `set_messages(messages)`
*   **作用**：初始化或完全替换当前的消息列表。通常在 Agent 初始化或加载历史存档时调用。
*   **参数**：
    *   `messages` (`list[dict[str, Any]]`): 符合 OpenAI 格式的消息列表。
*   **返回值**: `None`

#### 2. `get_messages()`
*   **作用**：获取当前完整的消息列表（`Message` / `ToolCalls` 对象）。Agent 在每次调用 `llm.predict` 之前会取它的 wire format（`get_raw_messages()`）。
*   **参数**: 无
*   **返回值**: `list[Message | ToolCalls]`
*   **注意**: 返回的是**活引用**，改了立刻生效。想安全编辑用 `copy_messages()`。

#### 3. `add_tool_calls(tool_calls)`
*   **作用**：记录大模型发出的工具调用请求。
*   **参数**：
    *   `tool_calls` (`list[dict[str, Any]]`): 模型返回的工具调用列表（包含 `id`, `function`, `type` 等字段）。
*   **返回值**: `list[dict[str, Any]]` - 通常返回处理后的 tool_calls 列表。
*   **实现提示**: 通常需要构建一条 `role: "assistant"` 且包含 `tool_calls` 字段的消息并加入列表。

#### 4. `add_tool_calls_result(tool_calls_result)`
*   **作用**：批量添加工具执行后的结果。
*   **参数**：
    *   `tool_calls_result` (`list[dict[str, Any]]`): 包含工具执行结果的列表。每个元素通常包含 `tool_call_id`, `name`, `result` (或 `content`)。
*   **返回值**: `None`
*   **实现提示**: 需要为每个结果构建一条 `role: "tool"` 的消息并加入列表。在此处可实施结果长度截断逻辑。

#### 5. `add_user_message(message)`
*   **作用**：添加一条用户消息。你可能注意到它没有被@abstractmethod，这是因为如果你需要重写多模态的上下文管理器事，参数不是固定为message的  
*   **参数**: `message` (`str`) - 用户输入的文本。
*   **返回值**: `list[dict[str, Any]]` - 更新后的消息列表。

#### 6. `add_assistant_message(message)`
*   **作用**：添加一条助手的普通文本回复（非工具调用场景）。
*   **参数**：
    *   `message` (`str`): 助手回复的文本内容。
*   **返回值**: `list[dict[str, Any]]` - 更新后的消息列表。
*   **实现提示**: 构建 `role: "assistant", content: message` 的消息。

#### 7. `clear_messages()`
*   **作用**：清空所有对话历史。
*   **参数**: 无
*   **返回值**: `None`
*   **注意**: 具体实现需决定是否保留 `system` 消息。Tina 的默认实现通常会清空所有内容，由 Agent 层重新注入 system prompt。

## AgentRuntime 类

`AgentRuntime` 是 Agent 的执行引擎，定义了 Agent 调用 LLM、执行工具、维护循环的完整流程。

tina 提供了两个内置的运行时实现：

| 类名 | 说明 |
|------|------|
| **`ToolCallingAgentRuntime`** | 标准工具调用式 Agent 运行时，实现 ReAct 循环 |
| **`ToolCallingMutilemodalAgentRuntime`** | 多模态 Agent 运行时，支持图片/音频/URL/file_id 输入。名字里的 `Mutilemodal` 是历史拼写错误，另有等价别名 **`ToolCallingMultimodalAgentRuntime`**（新代码用这个） |
| **`BaseAgentRuntime`** | 抽象基类，可继承并重写方法实现自定义逻辑 |

### 自定义 AgentRuntime

你可以通过继承 `BaseAgentRuntime` 来完全自定义 Agent 的执行逻辑：

```python
from tina import Agent, Tools
from tina.llm import BaseAPI
from tina.agent import BaseAgentRuntime, ToolCallingAgentRuntime

class MyCustomRuntime(ToolCallingAgentRuntime):
    """自定义运行时的示例"""
    
    def run_prediction_no_stream(self, instruction=None, **kwargs):
        # 在这里添加自定义逻辑
        print(f"接收到指令: {instruction}")
        return super().run_prediction_no_stream(instruction, **kwargs)

llm = BaseAPI()
tools = Tools()
runtime = MyCustomRuntime(llm, tools, ...)

agent = Agent(
    llm=llm,
    tools=tools,
    agent_runtime=runtime  # 使用自定义运行时
)
```

### 可重写的方法

| 方法 | 说明 |
|------|------|
| `run_prediction_no_stream()` | 同步非流式预测流程 |
| `run_prediction_stream()` | 同步流式预测流程 |
| `arun_prediction_no_stream()` | 异步非流式预测流程 |
| `arun_prediction_stream()` | 异步流式预测流程 |
| `_execute_tool(_tool_calls)` | 执行工具（同步） |
| `_aexecute_tool(_tool_calls)` | 执行工具（异步） |
