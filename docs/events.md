# 事件系统（Event Hooks）

> **一句话**：想在 Agent 跑的过程中插一脚 —— 压缩、注入、审计、限流、实时 UI —— **先用事件**。
> 事件是异步的、能改上下文、能改输入输出，绝大多数「我想加点逻辑」的需求它都能接住。

---

## 1. 为什么它是首选

对比一下「给 Agent 加一段逻辑」的三条路：

| 做法 | 要写什么 | 代价 |
|---|---|---|
| **事件**（推荐） | 一个函数，`@agent.before_llm_call()` 挂上去 | 无 |
| 包一层（`ChatAgent`） | 一个新的包装类 | 适合「管多轮」（队列/重试/路由） |
| 继承 `ToolCallingAgentRuntime` | 覆写 4 个推理入口 + 透传 7 个构造参数 | **只在真要换掉整个工具循环时才用** |

继承 runtime 之所以重，是因为它意味着「我是这个类的另一种实现」，你得把同步/异步 × 流式/非流式的四个入口都实现一遍，否则用户换一种调用方式你的逻辑就丢了。

**你只是想插一脚，不是想重写引擎。**

---

## 2. 决策指南

| 你想干的事 | 用什么 |
|---|---|
| 每次请求 LLM 前做点事（压缩、限流、注入上下文） | `before_llm_call` |
| 改用户的输入 / 改模型的最终输出 | `before_user_instruction` / `after_user_instruction` |
| 改工具参数、拦下某个工具调用 | `before_tool_call` |
| 记录每次工具调用的耗时 / 结果 | `before_tool_call` + `after_tool_call` |
| 拿流式输出做实时 UI、字幕、转发 | `on_stream_chunk` |
| 统计 token 用量 | `on_usage` |
| 一轮结束后落库 / 发通知 | `on_turn_end` |
| 工具需要人工确认 | `on_tool_confirmation` |
| 换「一轮怎么跑」（工具循环逻辑） | `set_runtime()` —— 很少用 |
| 管多轮（队列、重试、多 Agent 路由） | 包一层（见 [agent.md](agent.md#复杂场景包一层别改内部)） |

---

## 3. 快速上手

两种写法等价，装饰器更简洁：

```python
from tina import Agent, Tools

agent = Agent(llm=llm, tools=Tools(name="t"), system_prompt="你是助手")


@agent.before_llm_call()
async def log_request():
    print("要请求 LLM 了")


# 或者
agent.add_before_llm_call_handler(log_request)
```

同一个事件可以挂**多个**处理器，按注册顺序执行：

```python
agent.add_before_llm_call_handler([audit, rate_limit, compact])
```

### 同步 vs 异步

```python
@agent.on_stream_chunk()
def render(chunk):          # 同步处理器：predict / apredict 都会执行
    ...

@agent.on_stream_chunk()
async def forward(chunk):   # 异步处理器：**只在 apredict 时执行**，同步 predict 会跳过
    await ws.send(chunk["content"])
```

> ⚠️ 异步处理器只在调用 `apredict` 时生效。用同步 `predict` 时它会被**静默跳过**。

---

## 4. 事件列表

### 4.1 观察型（不改流程）

这些事件只通知你发生了什么，**返回值会被忽略**。

| 事件 | 触发时机 | 参数 |
|---|---|---|
| `on_stream_chunk` | 每个流式 chunk（正文 / 思考 / tool_calls / 工具结果） | `chunk: dict` |
| `on_usage` | 每次从响应里拿到 usage | `usage: Usage` |
| `before_llm_call` | **每次**请求 LLM 之前（工具循环里调几次就触发几次） | 无 |
| `before_tool_calls` | 一批工具执行**前** | `tool_calls: list` |
| `after_tool_calls` | 一批工具执行**后** | `tool_results: list` |
| `on_turn_end` | 整轮结束（成功 / 出错 / 超 `max_tool_loop` **都会触发**） | 无 |

```python
@agent.on_stream_chunk()
def render(chunk):
    if chunk.get("content"):
        print(chunk["content"], end="", flush=True)

@agent.on_usage()
def count(usage):
    print(f"prompt={usage.prompt_tokens} completion={usage.completion_tokens}")

@agent.on_turn_end()
def done():
    print("\n--- 本轮结束 ---")
```

> `on_usage` 也能用 `@agent.on_usage()` 装饰器，和上面几个一样。

### 4.2 拦截型（能改参数）

这些事件的**返回值会覆盖原值**，不返回或返回错就会出问题。

| 事件 | 触发时机 | 参数 | 必须返回 |
|---|---|---|---|
| `before_user_instruction` | 用户输入写进上下文**之前** | `user_message: str` | `str` |
| `after_user_instruction` | 一轮正文产出后、写进上下文**之前** | `user_message, assistant_message` | `(user, assistant)` |
| `before_tool_call` | 单个工具执行**前** | `tool_name, tool_arguments` | `(tool_name, tool_arguments)` |
| `after_tool_call` | 单个工具执行**后** | `tool_name, tool_args, result` | `(tool_name, tool_args, result)` |
| `on_tool_confirmation` | 工具需要人工确认时 | `tool_name, tool_arguments` | `(allow: bool, 拒绝原因: str)` |

```python
@agent.before_user_instruction()
def add_source(user_message):
    return f"【来自网页端】{user_message}"

@agent.before_tool_call()
def clamp_args(tool_name, tool_arguments):
    if tool_name == "web_search":
        tool_arguments["count"] = min(tool_arguments.get("count", 5), 10)
    return tool_name, tool_arguments       # 必须原样返回两个

@agent.after_user_instruction()
def scrub(user_message, assistant_message):
    return user_message, assistant_message.replace("密码", "***")

@agent.on_tool_confirmation()
def always_allow(tool_name, tool_arguments):
    return True, ""                        # (是否允许, 拒绝时的提示)
```

> ⚠️ **`before_tool_call` 的返回值是强制解包的**（`name, args = ...`）。
> 处理器如果返回 `None`，会直接抛异常中断整批工具调用。

---

## 5. 实战：用 `before_llm_call` 做自动压缩

这是「插一脚」最典型的场景。要点：

- 压缩是**单次无工具调用**，用 `llm.apredict()` 直接调，**不要用 `agent.apredict()`**
  （后者会带工具 schema、走工具循环、把压缩指令写进主上下文）
- 压缩器有**自己的一套提示词**，跟主 Agent 的人设无关
- 结果只把摘要写回上下文

```python
import contextvars

_in_compact = contextvars.ContextVar("in_compact", default=False)

COMPACT_PROMPT = (
    "请用中文总结以下对话，保留：目标与需求、已做的决定和结论、"
    "涉及的文件路径、还没做完的事。直接输出摘要，不要客套。\n\n"
)


def _size(cm) -> int:
    return sum(len(str(m.get("content") or "")) for m in cm.get_messages())


@agent.before_llm_call()
async def auto_compact():
    # 防重入：万一有人在压缩里又触发了 LLM 请求
    if _in_compact.get():
        return
    cm = agent.context_manager
    if _size(cm) < 600_000:            # 按字符数估，也可以换成真实 token
        return

    token = _in_compact.set(True)
    try:
        messages = cm.get_messages()
        system = messages[0] if messages and messages[0].get("role") == "system" else None
        history = messages[1:] if system else messages

        transcript = "\n".join(
            f"{m.get('role')}: {m.get('content')}" for m in history
        )[:600_000]

        # ★ 独立的一次调用：自己的系统提示、不带工具、不写进主上下文
        stream = await agent.llm.apredict(
            messages=[
                {"role": "system", "content": "你是对话压缩器，只输出摘要。"},
                {"role": "user", "content": COMPACT_PROMPT + transcript},
            ],
            stream=True,
        )
        parts = []
        async for chunk in stream:
            parts.append(chunk.get("content") or "")
        summary = "".join(parts).strip()
        if not summary:
            return

        base = system["content"] if system else ""
        cm.set_messages(
            [{"role": "system", "content": f"{base}\n\n【历史摘要】\n{summary}"}]
            + history[-2:]              # 保留最后一轮，接得上话
        )
    finally:
        _in_compact.reset(token)
```

---

## 6. 注意事项

### 递归

在事件处理器里调 `agent.apredict()` 会**再次触发同一个事件**。压缩、重试这类逻辑如果用 `agent.apredict()`，必须自己加防重入（上面例子里的 `_in_compact`），或者干脆改用 `llm.apredict()` 绕过 runtime。

### 异常会中断流程

处理器抛异常会往上冒，直接中断本轮推理。需要「出错不影响主流程」就在处理器内部自己 try/except。

### `on_turn_end` 一定会触发

包括正常结束、抛异常、超 `max_tool_loop`。用它做清理是安全的。

### 事件不会自动帮你裁剪上下文

框架不管上下文长度（见 [agent.md](agent.md)）。`before_llm_call` 只是给了你一个「检查并处理」的时机，具体策略自己定。

---

## 7. 完整事件一览

| 事件 | 类型 | 参数 | 返回值 |
|---|---|---|---|
| `before_user_instruction` | 拦截 | `user_message: str` | `str` |
| `before_llm_call` | 观察 | — | — |
| `on_stream_chunk` | 观察 | `chunk: dict` | — |
| `on_usage` | 观察 | `usage: Usage` | — |
| `before_tool_calls` | 观察 | `tool_calls: list` | — |
| `before_tool_call` | 拦截 | `tool_name: str, tool_arguments: dict` | `(str, dict)` |
| `after_tool_call` | 拦截 | `tool_name, tool_arguments, result` | `(str, dict, any)` |
| `after_tool_calls` | 观察 | `tool_results: list` | — |
| `on_tool_confirmation` | 拦截 | `tool_name: str, tool_arguments: dict` | `(bool, str)` |
| `after_user_instruction` | 拦截 | `user_message, assistant_message` | `(str, str)` |
| `on_turn_end` | 观察 | — | — |
