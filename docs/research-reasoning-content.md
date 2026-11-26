# 推理内容（`reasoning_content`）回传机制调研

这份文档是一份**调研任务书**：tina 在 DeepSeek 思考模式下使用工具会 400，
需要先搞清楚「回传推理内容」是 DeepSeek 的个别要求，还是推理模型的通用规则，
再决定怎么修。

---

## 一、问题现象

用 tina 跑「Agent + 工具 + DeepSeek」，**第一轮正常，第二轮请求 400**：

```json
{"error":{"message":"The `reasoning_content` in the thinking mode must be passed back to the API.",
"type":"invalid_request_error","param":null,"code":"invalid_request_error"}}
```

复现（最小写法）：

```python
from tina import Agent
from tina.llm import BaseAPI
from tina.utils.coding_tools import CodingTools

agent = Agent(
    llm=BaseAPI(),                                    # tina.env 里配的是 deepseek-flash
    tools=CodingTools(root=".").get_tools(),
    system_prompt="你是编码助手。需要看文件时用 code_read。",
)
await agent.apredict("读 pyproject.toml 的前 10 行")   # 第二轮请求 400
```

失败请求里实际发出的 messages：

```python
{'role': 'system',    'content': '你是编码助手...'}
{'role': 'user',      'content': '读 pyproject.toml 的前 10 行'}
{'role': 'assistant', 'content': '我先读取这个文件。'}            # ← 没有 reasoning_content
{'role': 'assistant', 'content': '', 'tool_calls': [...]}       # ← 没有 reasoning_content
{'role': 'tool',      'content': 'pyproject.toml（共 81 行...', 'tool_call_id': '...'}
```

---

## 二、tina 当前行为（代码事实）

### 2.1 上下文里的消息对象

`ContextManager.messages` 存的是对象，不是 dict：

| 类 | 位置 | 有 `reasoning_content` 字段吗 |
|---|---|---|
| `AssistantMessage` | `tina/context/message.py` | **有**，会序列化进 wire format |
| `ToolCalls` | 同上 | **有**，同样会序列化 |
| `UserMessage` / `SystemMessage` / `ToolResultMessage` | 同上 | 没有（不需要） |

也就是说**结构上完全支持**，问题在于 runtime 没往里填。

### 2.2 三条路径的行为不同

#### 路径 A：流式（`predict` / `apredict`）

`tina/agent/core/agent_runtime.py` 里，每个 chunk 的 `reasoning_content` 被累积到
`reasoning_buffer`，**只用于向调用方 yield 出来显示**：

```python
elif "reasoning_content" in chunk:
    reasoning_content = chunk.get("reasoning_content", "")
    if reasoning_content:
        reasoning_buffer += reasoning_content
        ...
        yield reasoning_content_chunk
```

写上下文时（同一文件，`run_prediction_stream` / `arun_prediction_stream`）：

```python
self.context_manager.add_assistant_message(whole_content)   # 不带 reasoning
...
self.context_manager.add_tool_calls(_tool_calls)            # 不带 reasoning
```

两个后果：

1. `reasoning_buffer` 用完就丢，**上下文里没有推理内容**
2. 有正文 + 有 tool_calls 时产生**两条连续的 assistant 消息**

#### 路径 B：非流式（`predict(stream=False)` / `apredict_no_stream`）

`BaseAPI.predict_no_stream` 构造返回值时**只取四个字段**（`tina/llm/base_api.py`）：

```python
result = {
    "role": "assistant",
    "content": response_data["choices"][0]["message"]["content"],
}
if "tool_calls" in ...:
    result["tool_calls"] = tool_calls
if response_data.get("usage"):
    result["usage"] = response_data["usage"]
```

**`reasoning_content` 在这一层就被丢弃了**，runtime 根本拿不到。

#### 路径 C：现有补丁 `enable_deepseek_reasoning_tools(agent)`

`tina/utils/deepseek.py` 通过三个事件把推理内容补回去：

| 事件 | 做什么 |
|---|---|
| `on_stream_chunk` | 累积本轮 `reasoning_content` |
| `before_tool_calls` | 把累积的思考写进 `ToolCalls`；若前面紧挨着一条纯 `AssistantMessage`，**合并 content 并删掉前一条**（避免两条连续 assistant） |
| `on_turn_end` | 给所有 assistant 消息补 `reasoning_content`（缺失的补空串） |

它的 docstring 自己写着：

> tina 核心不会自动处理 …… **该机制依赖流式输出（非流式路径不会通过事件派发 reasoning_content）**

### 2.3 实测结果（DeepSeek `deepseek-flash`）

| 场景 | 结果 |
|---|---|
| 流式 + 工具，**不加补丁** | 第一轮成功，**第二轮 400** |
| 流式 + 工具，**加补丁** | 成功，上下文 `['system','user','assistant','tool','assistant']` |
| 非流式 + 工具，**加补丁**（简单任务，1 次工具调用） | 成功 |
| 非流式 + 工具，**加补丁**（复杂任务，6 次工具调用） | 成功 |

**非流式为什么不报错？** 推测（待确认）：

- 补丁依赖流式事件，非流式路径下 `reasoning_buffer` 永远是空的
- 于是上下文里**从来没有出现过** `reasoning_content` 字段
- 服务端可能据此判断「这个会话没在用思考模式」，于是不检查

**如果这个推测成立，意味着**：

- 纯非流式：不会 400，但模型产生的推理链被**完全丢弃**（多轮推理质量下降，且用户无感知）
- 纯流式：不补丁就 400
- **流式和非流式混用**：流式那次把 `reasoning_content` 写进了上下文，之后非流式那次可能反而 400

---

## 三、待确认的问题（调研清单）

### Q1. DeepSeek（重点）

1. 思考模式下，是**所有** assistant 消息都必须带 `reasoning_content`，还是**只有带 `tool_calls` 的那条**？
2. 传**空字符串 `""`** 是否合法？还是必须是本轮真实产生的思考文本？
3. 工具调用之后的最终回答（不带 tool_calls 的那条 assistant）也必须带吗？
4. 如果一条 assistant 消息**同时**有 `content`、`tool_calls`、`reasoning_content`，是否合法？（tina 现在会拆成两条，想确认合并成一条行不行）
5. 「thinking mode」是怎么判定的？请求参数决定，还是上下文里是否出现过 `reasoning_content` 决定？

### Q2. OpenAI o 系列（o1 / o3 / o4-mini）

- API 是否要求把推理内容回传？
- 是否向 API 用户暴露原始推理内容？（我理解是只有可选的 `reasoning.summary`）

### Q3. Anthropic Claude（extended thinking）

- `thinking` block 里的 `signature` 是否必须**原样**回传？
- 漏了会怎样（400 / 降级 / 忽略）？

### Q4. 阿里 Qwen3（`enable_thinking` / `reasoning_content`）

- 是否要求回传？空串是否合法？

### Q5. 其他 OpenAI 兼容厂商（Kimi K2、GLM-4.5、MiniMax 等）

- 是否有同类要求？

### Q6. **最关键的一条**

**不要求回传的厂商，收到 `reasoning_content` 字段会怎样？**

- 忽略（安全）
- 报错 unknown field（危险）

这条决定了 tina 能不能「无脑给所有 assistant 消息都带上这个字段」。

---

## 四、判断标准与对应的修复方案

| 调研结果 | 结论 | 修复方案 |
|---|---|---|
| **≥2 家要求回传**，且其他家忽略未知字段 | 推理内容是**通用机制** | tina 核心默认保存并回传，补丁函数可以删掉或退化为兜底 |
| **只有 DeepSeek 要求**，其他家会报错 | 厂商特判 | 保留补丁，但改成「检测到 DeepSeek 时自动启用」 |
| 所有厂商都要求 | 通用机制 | 核心默认支持，且在 `Agent` 里默认开启 |
| 各家规则都不一样（有的要、有的禁） | 需要策略层 | 提供 `reasoning_policy` 开关，默认按 `base_url` 猜 |

---

## 五、修复候选（代码位置）

如果结论是「通用机制」，改这几处：

### 5.1 让 `ContextManager` 能接收推理内容

```python
# tina/context/manager.py
def add_assistant_message(
    self, message: str, name: str = None, reasoning_content: str = None
) -> list:
    extra = {"name": name} if name is not None else None
    self.messages.append(
        AssistantMessage(message, reasoning_content=reasoning_content, extra=extra)
    )
    self.limit_messages()
    return self.messages
```

`add_tool_calls` 已经有 `content` / `reasoning_content` 参数（`ToolCalls.__init__` 支持），
只是 runtime 没传。

### 5.2 runtime 把 `reasoning_buffer` 传进去

`tina/agent/core/agent_runtime.py` 有 **8 个**预测方法（2 个 runtime 类 × 4），
每处 `add_assistant_message(...)` / `add_tool_calls(...)` 都要改。

同时建议把「正文 + tool_calls」合并成一条：

```python
# 现在（产生两条连续 assistant）
if whole_content:
    self.context_manager.add_assistant_message(whole_content)
self.context_manager.add_tool_calls(_tool_calls)

# 建议（一条消息同时有 content 和 tool_calls）
self.context_manager.add_tool_calls(
    _tool_calls,
    content=whole_content,
    reasoning_content="".join(reasoning_buffer),
)
```

需要 Q1-4 确认「同时有 content 和 tool_calls」是否合法。

### 5.3 `BaseAPI` 非流式响应保留 `reasoning_content`

```python
# tina/llm/base_api.py, predict_no_stream
message = response_data["choices"][0]["message"]
if message.get("reasoning_content"):
    result["reasoning_content"] = message["reasoning_content"]
```

---

## 六、附录：同一轮 dogfooding 中发现的其他问题

这些是实际用 tina 写了 4 个 Agent 时撞到的，按严重度排序，与 Q1-Q6 无直接关系。

### 6.1 图片路径写错会静默丢消息

`tina/utils/multimodal_formatter.py` 的 `build_multimodal_message`：

```python
build_multimodal_message(input_text="看看", input_image=["不存在.png"])
# → {'role': 'user', 'content': [{'type': 'text', 'text': '看看'}]}   图片没了，不报错

build_multimodal_message(input_image=["不存在.png"])
# → None   整条消息被丢弃，用户说的话也消失了
```

第二种最危险：截图问答时只传图不传文字，路径写错 → 消息完全消失，
模型拿上一轮的上下文回答，看起来像「答非所问」。

### 6.2 需要确认的工具没有默认处理器

`CodingTools` 的写操作（`code_write` / `code_bash`）默认 `require_confirmation=True`。
不注册 `on_tool_confirmation` 处理器时，工具执行直接失败：

```
ToolsExecutor - 异步执行异常: No confirmation handler is given.
你设定了工具需要被确认执行，但是没有设置处理程序，请注册on_tool_confirmation事件
```

只在日志里，模型和用户都不容易发现。建议：`Agent` 构造时如果没有确认处理器，
给一个默认实现（例如「一律拒绝并说明原因」），或者把错误写进 tool 结果让模型看到。

### 6.3 `apredict` 不接受 `stream` 参数

| | 流式 | 非流式 |
|---|---|---|
| 同步 | `predict(stream=True)` | `predict(stream=False)` |
| 异步 | `apredict(...)` | `apredict_no_stream(...)` |

写异步代码时第一反应是 `apredict(..., stream=False)`，会 `TypeError`。

### 6.4 事件装饰器必须加括号

```python
@agent.events.on_stream_chunk      # TypeError: takes 1 positional argument but 2 were given
@agent.events.on_stream_chunk()    # ✓
```

无参事件的括号看起来多余，很容易忘。

### 6.5 图片每轮重传

图片以 base64 内联（`dash1.png` → 45,190 字符），留在上下文里每轮都重传。
已有 `file_id` 方案（0.7.3 加的），但没有任何提示告诉用户长会话该用它。

---

## 七、给调研者的输出要求

1. 每个厂商给出**官方文档链接**和原文摘录
2. 明确标注：**必须回传 / 可选 / 禁止**
3. 特别确认：传**空字符串**是否合法
4. 最后给出「按第四节判断标准」属于哪种情况，以及推荐方案
