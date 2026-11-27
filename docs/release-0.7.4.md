# 0.7.4 更新说明

从 `v0.7.3` 到 `0.7.4` 共 38 个提交，`tina` + `packages` 净增 851 行（+2166 / −1315）。

这一版的主线是**把策略从框架里拿出去，只留下结构和安全保证**。三件事：

| 主题 | 一句话 |
|---|---|
| 上下文层重构 | 消息改存对象，`ToolCalls` 成为原子单位，孤儿 `tool_calls` 从结构上不可能产生 |
| 策略下放 | 框架不再管上下文长度，也不再默认注入提示词 |
| 推理内容回传 | 思考模型 + 工具调用的组合以前必然 400，现在默认就能用 |

---

## 一、上下文层重构（最大改动）

### 1.1 消息改存对象

`ContextManager.messages` 里不再存原生 `dict`，而是 `Message` / `ToolCalls` 对象：

| 方法 | 返回 |
|---|---|
| `get_messages()` | `list[Message \| ToolCalls]`（**活引用**，改了立刻生效） |
| `get_raw_messages()` | `list[dict]`（OpenAI wire format，喂 LLM / 存盘用） |
| `set_raw_messages(x)` | 用 wire format 替换整个上下文 |
| `copy_messages()` | 深拷贝，想安全编辑时用 |
| `get_conversation()` / `get_raw_conversation()` / `copy_conversation()` | 同上，但去掉 `system` |

### 1.2 `ToolCalls` 是原子单位

一条 `assistant(tool_calls)` 和它的**全部** `tool` 结果绑在同一个对象里：

```python
del cm.get_messages()[2]        # 删掉一整轮工具调用
check_pairs(cm.get_raw_messages())   # → []  永远合法
```

缺结果的调用在序列化时自动补「该次工具调用被中断，未产生结果」。

**一条 `ToolCalls` 展开是 1 + N 条 wire 消息**，所以：

```python
len(cm.get_messages())      # 4 个对象
len(cm.get_raw_messages())  # 6 条 wire
```

### 1.3 上下文层独立成包

```python
from tina.context import ContextManager, Message, ToolCalls, check_pairs
```

老路径 `tina.agent.core.context_manager` / `tina.agent.core.message_view` 保留为兼容层（转发到新模块，指向同一批对象），已有代码不用改。

### 1.4 顺手修掉的三个真问题

| 问题 | 现象 |
|---|---|
| 打断推理留下孤儿 `tool_calls` | 之后每次请求都 400，永久损坏 |
| `Agent.messages` 和上下文脱钩 | 直接操作 `context_manager` 后，`agent.messages` 还是旧列表 |
| `tool_calls` / `tool_calls_result` 两份数据源 | 删掉消息后，`get_tools_call_result()` 还返回已删内容 |

`Agent.messages` 现在是 **property**，永远和 `context_manager` 同步；`ContextManager.messages` 换成 `MessageList`，往里塞 dict 会**当场** `TypeError`：

```
TypeError: messages 里只能放 Message / ToolCalls 对象，收到 dict。
要添加 OpenAI 格式的 dict，请用 cm.add_messages([...]) 或 cm.set_raw_messages([...])
```

---

## 二、策略下放

### 2.1 框架不再管上下文长度

**移除**：`Agent(max_context_length=...)`、`Agent(max_tool_result_length=...)`、
`ContextManager(max_length=...)`、工具结果 6000 字符截断。

`limit_messages()` 保留为**空钩子**，想裁剪就覆写：

```python
class RollingWindowCM(ContextManager):
    def limit_messages(self):
        # 整轮删掉不会留下孤儿 tool_calls
        ...
```

`docs/agent.md` 有完整的 `RollingWindowCM` 例子。**覆写时不需要调 `super()`**。

### 2.2 不再默认注入 tina 的提示词

```python
Agent(llm=llm, tools=tools)   # 上下文里没有 system 消息
```

想要原来的效果：

```python
from tina.agent.core.prompt import Prompt
agent = Agent(llm=llm, tools=tools, system_prompt=Prompt("tina").prompt)
```

理由：角色设定是产品决策，同一份提示词对客服 agent、编码 agent、桌宠都不合适。

---

## 三、推理内容（`reasoning_content`）默认回传

**以前**：`Agent + 工具 + DeepSeek 思考模式`，第一轮正常，**第二轮必然 400**：

```
The `reasoning_content` in the thinking mode must be passed back to the API.
```

必须手动调 `enable_deepseek_reasoning_tools(agent)` 才能用。

**现在**：核心默认保存并回传，不需要任何额外调用。

### 规则（出处见 `docs/reasoning-content-replay.md`）

- DeepSeek / Claude / MiMo 在**带 tools** 的请求里要求历史 assistant 消息携带推理内容
- DeepSeek 接受**空串**
- OpenAI / vLLM / SGLang / Together / Groq 会**忽略**这个未知字段

所以「默认带上」对所有厂商都安全。

### 行为变化

流式路径以前会产生「正文」+「tool_calls」**两条连续的 assistant 消息**，现在合并成一条：

```python
# 以前
{'role': 'assistant', 'content': '我先读取这个文件。'}
{'role': 'assistant', 'content': '', 'tool_calls': [...]}

# 现在
{'role': 'assistant', 'content': '我先读取这个文件。',
 'tool_calls': [...], 'reasoning_content': '...'}
```

因此 `len(get_messages())` 和 `len(get_raw_messages())` 都会比以前少。

### `enable_deepseek_reasoning_tools` 已废弃

变成空操作，只打一条 warning，调用可以删掉。`tinacode` 里按后端特判的逻辑也删了。

---

## 四、其他新能力

| 能力 | 说明 |
|---|---|
| `set_runtime()` / `attach()` 钩子 | 换运行时不用再手动同步 `context_manager` / `keyword_actions` |
| `on_usage` 事件代理 | 11 个事件在 `Agent` 上全部有代理 |
| `ToolCallingMultimodalAgentRuntime` 别名 | 修 `Mutilemodal` 拼写，旧名保留 |
| TUI 历史分页 | 切旧会话只挂最近 20 轮，600 块切会话 4.45s → 0.70s |
| `MessagesView`（`messages_view()` / `set_messages_view()`） | 用对象编排上下文 |
| `ToolCalls.chars()` | 正确统计 `content` + `reasoning_content` + `tool_calls` 的 JSON |
| `check_pairs(messages)` | 检查 tool_calls 配对，返回问题列表 |

---

## 五、其他修复

| 问题 | 严重度 |
|---|---|
| 单条版工具结果丢图片（`add_tool_call_result`） | 中 |
| 非流式路径漏传 `top_k` / `min_p` | 中 |
| `pythonw` 无控制台时 executor 写 stdout 抛 `AttributeError` | 高 |
| `MultimodalContextManager.add_assistant_message` 漏 `name` 参数 | 中 |
| `messages_view()` 解析不深拷贝，原地改会穿透上下文 | 低 |
| `limit_messages()` 每次追加都遍历全部历史（O(n²)） | 中（性能） |
| `ToolCallingMutilemodalAgentRuntime.__init__` 没调 `super().__init__()` | 中 |

**性能数据**（这次实测）：

| 操作 | 数据 |
|---|---|
| 追加一条消息 | **1.0 μs**（改前 10000 条历史时 168.9 μs） |
| `get_tools_result()` 缓存命中 | **0.18 μs**（与工具调用数无关） |
| `get_raw_messages()`（2000 轮） | 13.3 ms |
| 内存（1000 轮 / 4001 对象） | 2.36 MB |

---

## 六、升级检查清单

照着过一遍，5 分钟能改完。

### 必须改

- [ ] **`m.get("content")` → `m.content`**，`m.get("role")` → `m.role`
      （旧的 `.get()` 仍能用 —— 消息对象提供了 dict 风格兼容入口，但新代码建议用属性）
- [ ] **喂 LLM / 存盘 → 把 `get_messages()` 换成 `get_raw_messages()`**
- [ ] **删掉 `enable_deepseek_reasoning_tools(agent)`**（现在是空操作）
- [ ] **`agent.messages.append({...})` → `agent.add_messages([{...}])`**（否则 `TypeError`）
- [ ] **不传 `system_prompt` 就没有 system 消息**，需要就显式传

### 检查是否受影响

- [ ] 有没有依赖 `len(get_messages())` 等于 wire 条数？（现在不等）
- [ ] 有没有依赖「一轮工具调用产生两条 assistant 消息」？（现在合并成一条）
- [ ] 有没有依赖工具结果被截断到 6000 字符？（现在原样保留）
- [ ] 有没有用 `code_patch`？（改用多个 `code_edit`，一次消息里并行发出）
- [ ] 有没有设过 `TinaTUI.WINDOWED = True`？（已删除，删掉那行即可）
- [ ] 有没有依赖 `AgentWorker` 自动注册 `put` 工具？（改传 `register_put_tool=True`）

### 可以顺便享受的

- [ ] 自定义 `ContextManager` 覆写 `limit_messages()` 时，**删掉 `super().limit_messages()`**
- [ ] 想换运行时，用 `agent.set_runtime(runtime)` 而不是直接赋值
- [ ] 需要统计上下文占用，用 `sum(m.chars() for m in cm.get_messages())`

---

## 七、相关文档

| 文档 | 内容 |
|---|---|
| `docs/agent.md` | Agent 用法、自定义运行时、`RollingWindowCM` 例子 |
| `docs/events.md` | 11 个事件与订阅方式 |
| `docs/research-reasoning-content.md` | 推理内容回传的调研任务书 |
| `docs/reasoning-content-replay.md` | 调研结论 + 实施方案 + 实测数据 |
| `CHANGELOG.md` | 逐条变更记录 |
