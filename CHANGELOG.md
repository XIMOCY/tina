# 更新日志

本项目遵循[语义化版本](https://semver.org/lang/zh-CN/)。0.x 阶段按「功能 → 次版本、修复 → 修订号」发布。

> **0.x 期间任何版本都可能出现破坏性变更**，一律在本文件里用 ⚠️ 明确标注，并给出替代写法。

---

## [0.7.5] - 2026-11-27

### 新增

- **消息对象支持 dict 风格访问**：`msg.get("role")` / `msg.get("content")` 在
  `Message` 和 `ToolCalls` 上都能用 —— 读得到属性就读属性，读不到翻 `extra`，
  最后返回 `default`。

  0.7.4 把上下文改存对象后，下游大量 `msg.get("role")` 写法会抛
  `AttributeError: 'SystemMessage' object has no attribute 'get'`（压缩器就踩过）。
  这个兼容入口让旧代码**零改动**升级。

  ```python
  msg.get("role")               # → "user"
  msg.get("content")            # → "..."
  msg.get("tool_calls")         # ToolCalls 对象返回 .calls
  msg.get("reasoning_content")  # 没有该属性时回退 extra / default
  msg.get("name")               # extra 里的未知 wire 字段也能读到
  ```

  新代码建议直接用属性（`msg.role` / `msg.content`），这个入口只为迁移。

- **`ToolCalls` 继承 `Message`**：上下文里每一项都能用 `isinstance(x, Message)` 判断，
  不用再写 `(Message, ToolCalls)`。`get()` / `copy()` 直接复用基类实现。

  `ToolCalls.to_messages()` 仍然展开成 1 + N 条（基类契约是「至少一条」），
  `chars()` 仍然计入 `tool_calls` 的 JSON 和全部工具结果。

  想筛「纯文本消息」请用具体子类（`AssistantMessage` / `SystemMessage`），
  不要用 `Message` 基类 —— 现在 `ToolCalls` 也是它的实例。

### 修复

- **TUI 加载会话改用 `set_raw_messages`**：`_restore_view` 拿到的是 wire format
  （`list[dict]`），用 `set_raw_messages` 语义更准确；同时去掉那行
  `self.agent.messages = context_manager.get_messages()` —— 0.7.4 起
  `Agent.messages` 是 property，会自动跟随 `context_manager`，手动同步既多余、
  又可能拿到刚被替换掉的旧列表。

### 清理

- 删掉 18 处未使用的导入和无占位 f-string（`agent_response.py` 的 `json`、
  `events.py` 的 5 个 typing、`base_multimodal_api.py` 的 `json`/`os`/`EnvReader`/`logger`、
  `mcp/client.py` 的 `json`/`Tuple`、`output_parser.py` 和 `run_agent_in_cli.py` 的 `sys` 等）。

---

## [0.7.4] - 2026-11-26

### 新增

- **推理内容（`reasoning_content`）默认回传**：思考模型 + 工具调用以前必然 400，
  现在核心自动保存并回传，不再需要 `enable_deepseek_reasoning_tools(agent)`。

  规则与出处见 `docs/research-reasoning-content.md`：

  - DeepSeek / Claude / MiMo 在**带 tools** 的请求里要求历史 assistant 消息携带推理内容
  - DeepSeek 接受空串；OpenAI / vLLM / SGLang / Together / Groq 会忽略这个未知字段
  - 所以「默认带上」是安全的，不需要按厂商特判

  实现：

  - `ContextManager.add_assistant_message(message, name=None, reasoning_content=None)`
  - `ContextManager.add_tool_calls(tool_calls, content="", reasoning_content=None)`
  - `BaseAPI.predict_no_stream` 保留响应里的 `reasoning_content`（以前在这一层就丢掉了）
  - runtime 一旦收到过推理内容，之后每条 assistant 消息都会带该字段（缺失补空串），
    并把历史里缺的一并补上

  **行为变化**：流式路径以前会产生「正文」+「tool_calls」两条连续的 assistant 消息，
  现在合并成一条（`content` 与 `tool_calls` 同时存在）。因此 `len(get_messages())`
  和 `len(get_raw_messages())` 都会比以前少。

  **`enable_deepseek_reasoning_tools` 已废弃**：变成空操作，只打一条 warning，
  调用可以删掉。`tinacode` 里按后端特判的逻辑也一并删除。

  实测（`deepseek-flash`）：不调补丁，流式 + 工具连续两轮成功，上下文里所有
  assistant 消息都带 `reasoning_content`，且没有连续 assistant。

- **上下文层独立成包 `tina.context`**：`ContextManager` 和消息对象从
  `tina.agent.core` 搬出来了 —— 这一层已经有 ~800 行、7 个消息类，再塞在
  `agent.core` 里不合适。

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

  老路径 `tina.agent.core.context_manager` / `tina.agent.core.message_view` 保留为
  **兼容层**（转发到新模块，指向同一批对象），已有代码不用改。消息对象也一并从
  `tina` 顶层导出了。

- **TUI 历史分页**（`TinaTUI.HISTORY_PAGING`，默认开）：切到旧会话时只挂最近
  `HISTORY_INITIAL_ROUNDS`（20）**轮**（一轮 = 一条 user + 后面的 assistant/tool 块），
  顶部提示「↑ 还有 N 轮更早的对话」，滚到顶自动补挂 `HISTORY_BATCH_ROUNDS`（10）轮；
  **看完历史滚回底部静置 2 秒**（`HISTORY_RECLAIM_DELAY`）后回收多挂的块，DOM 回到基线。
  背景是 Textual 没有虚拟化，整屏重排开销随挂载 widget 数线性增长。实测（无头
  `run_test`，120×45）：600 块时切会话 **4.45s → 0.70s**、滚动 21 次 **3.68s → 1.14s**。
  日常流式输出完全不碰 DOM，所以不像旧窗口化那样拖慢流式。

- **上下文编排视图 `messages_view()` / `set_messages_view()`**：内部表示仍然是 OpenAI
  原生的 `list[dict]`（runtime / executor / TUI 都在直接读写它，不改），但**开发阶段**
  可以用对象来读写和编排上下文：

  ```python
  from tina.agent import SystemMessage, UserMessage, AssistantMessage, ToolCalls

  cm.set_messages_view([
      SystemMessage("你是助手"),
      UserMessage("跑两个工具"),
      ToolCalls(calls=[c1, c2], results={c1["id"]: "A", c2["id"]: "B"}),
  ])
  view = cm.messages_view()   # 读回来是对象，可以改、可以换顺序、可以删
  cm.set_messages_view(view)  # 提交
  ```

  核心是 **`ToolCalls` 是原子单位**：一条 `assistant(tool_calls)` 和它的全部 `tool`
  结果绑在同一个对象里，物理上删不掉一半；某个 call 缺结果时序列化自动补
  「该次工具调用被中断」——所以编排出来的上下文永远合法。这从结构上消灭了
  「孤儿 tool_calls → 之后每次请求都 400」那一类问题（见下面的修复）。
  - `msg.chars()`：正确统计 `content`（含多模态块列表）+ `reasoning_content` +
    **`tool_calls` 的 JSON**，最后这项往往占一半以上
  - `msg.extra`：不认识的字段原样保留，往返无损；`msg.meta` 是应用元数据，不序列化
  - `check_pairs(messages)`：检查配对问题

### ⚠️ 破坏性变更

- **`ContextManager.add_user_message()` 的参数名从 `message` 改为 `instruction`**，
  与 `MultimodalContextManager` 统一。

  以前同一个语义有两个名字：

  ```python
  ContextManager.add_user_message(message: str)
  MultimodalContextManager.add_user_message(instruction: str = None, image=..., ...)

  cm.add_user_message(message="...")      # 普通管理器能用
  mcm.add_user_message(message="...")     # TypeError: unexpected keyword argument
  ```

  位置传参完全不受影响（项目内所有调用都是位置传参）；用关键字的地方改成
  `instruction=`。选 `instruction` 是因为多模态那边还有 `image` / `audio` / `url` /
  `file_id`，用 `message` 会有歧义。

- **不再默认注入 tina 的提示词**：`Agent(llm=..., tools=...)` 不传 `system_prompt`
  时，以前会自动塞一段 `Prompt("tina").prompt`（「你是缇娜…」），现在**什么都不塞** ——
  要么沿用 `context_manager` 自带的系统提示，要么上下文里就没有 system 消息。

  理由：角色设定是产品决策，框架不该替使用者选。同一份提示词对客服 agent、
  编码 agent、桌宠都不合适，硬塞一个只会让人以为「模型就是这个风格」。

  迁移：
  ```python
  # 想要原来的效果
  from tina.agent.core.prompt import Prompt
  agent = Agent(llm=llm, tools=tools, system_prompt=Prompt("tina").prompt)
  ```

  顺带修掉一个连带问题：`_inject_keyword_actions_prompt()` 以前无条件
  `set_system_message(prompt)`，没有 system prompt 时会凭空造出一条
  `{"role": "system", "content": ""}`。现在没变化就不动。

- **上下文内部改存消息对象**：`ContextManager.messages` 里不再是原生 `dict`，而是
  `Message` / `ToolCalls` 对象。这是本次最大的改动。

  | 方法 | 返回 |
  |---|---|
  | `get_messages()` | `list[Message \| ToolCalls]`（活引用，改了立刻生效） |
  | `get_raw_messages()` | `list[dict]`（OpenAI wire format） |
  | `set_raw_messages(x)` | 用 wire format 的 `list[dict]` 替换整个上下文 |
  | `copy_messages()` | 消息对象的**深拷贝**（想安全编辑时用） |
  | `set_messages(x)` | 对象列表和 dict 列表**都收**（自动识别） |
  | `get_conversation()` | 同 `get_messages()`，但去掉 `system` |
  | `get_raw_conversation()` | 同 `get_raw_messages()`，但去掉 `system`（存盘用这个） |
  | `copy_conversation()` | 同 `copy_messages()`，但去掉 `system` |

  `Agent` 上同样有 `agent.get_messages()` / `agent.get_raw_messages()`。

  **一条 `ToolCalls` 展开是 1 + N 条 wire 消息**（`assistant(tool_calls)` + 全部 `tool`
  结果），所以 `len(get_messages())` 不再等于 `len(get_raw_messages())`。换来的是：
  工具调用和它的结果绑在同一个对象里，**删不散** —— 孤儿 `tool_calls`（之后每次请求
  都 400）从结构上不可能产生，`_ensure_tool_results()` 之类的兜底补丁已经删掉。

  迁移方式：
  - 喂 LLM / 存盘 / 交给不认 tina 对象的代码 → 把 `get_messages()` 换成 `get_raw_messages()`
  - 自定义裁剪（覆写 `limit_messages()`）→ `m.get("content")` 改成 `m.content`
  - 遍历消息判 role → `m.get("role")` 改成 `m.role`
  - `MultimodalContextManager.add_assistant_message` 不再单独覆写（继承父类）

  另外两条行为变化：
  - `add_tool_calls_result()` 收到**找不到对应 `ToolCalls` 回合**的结果时，会丢掉并打
    WARNING。以前会塞一条游离 `tool` 消息 —— 那同样是非法上下文（`tool` 消息没有前置
    `assistant(tool_calls)`），服务端一样 400。
  - `ToolCalls` 现在也带 `reasoning_content`（DeepSeek 思考模式要求带 `tool_calls`
    的那条 assistant 消息也回传它）。

- **`Agent` / `MultimodalAgent` 移除 `max_context_length` / `max_tool_result_length` 参数**，
  `ContextManager` / `MultimodalContextManager` 也移除了对应的 `max_length` /
  `max_tool_result_length`。**框架不再管理上下文长度**：
  - `limit_messages()` 保留为**空钩子**（只补齐缺失的 `content` 字段），想裁剪就覆写它
  - 工具结果**原样写入 messages**，不再按 6000 字符截断
  迁移方式：需要原来的滚动窗口行为，就自己写一个覆写 `limit_messages()` 的子类
  （`docs/agent.md` 里有现成的 `RollingWindowCM` 例子）。
  这样改是因为「多长算长」没有通用答案 —— 1M 窗口的模型和 8k 本地模型差两个数量级，
  框架预设一个数字只会两头不讨好。

- **删掉 `code_patch` 工具**（`CodingTools.patch()` 及其解析/定位辅助函数一并移除）。
  理由：实测 104 个会话里它只被调用 8 次、成功 3 次（38%），失败**全部**集中在
  「hunk 行数声明写错」上；而 tina 本来就并发执行同一条消息里的多个工具调用，
  同一文件多处改动直接并行发几个 `code_edit` 即可 —— 而且一个失败不影响其它、
  错误信息精确到具体那一处、失败也不会让已成功的改动一起回滚。
  替代写法：把原来的多 hunk 补丁拆成若干个 `code_edit`，一次消息里并行发出。

- **删掉 TUI 窗口化渲染**：`TinaTUI.WINDOWED` / `WIN_BUFFER` / `WIN_MIN` / `WIN_MAX`
  以及配套的 `_window_update()` 等私有方法全部移除。
  原因：它靠按视口动态挂/卸 widget 换少排几个块，而 agent 会话的常态是持续流式追加，
  每次追加都可能触发窗口移动 → 挂载/卸载 churn；实测在真实终端里比不开更卡。
  替代方案是上面的历史分页（只增不减，不碰流式路径）。
  如果你之前显式设过 `TinaTUI.WINDOWED = True`，删掉那行即可。

- **`AgentWorker` 不再自动把 `put` 注册成 Agent 工具**：改成 opt-in，
  需要时传 `register_put_tool=True`。
  原因：`AgentWorker` 只是「队列 + 串行处理」的示例实现，它一构造就
  `agent.tools.register_tool(tool=self.put)`，**直接改了传入的 `Tools` 包** ——
  多个 Agent 共用同一个 `Tools` 时 `put` 会串到别人身上，而且每次请求的 schema
  都白多一个工具。`run()` 里的错误输出也从 `print` 改成 `logger.error`
  （`pythonw` 之类没有 stdout 的环境里 `print` 会直接抛）。

### 修复

- **`limit_messages()` 让每次追加消息都遍历全部历史（O(n²)）**。
  0.7.4 删掉上下文裁剪时，把「算长度前先把 `content` 补成 `""`」那一步留下了，
  于是它变成「每次 `add_*` 都全量遍历，只为了检查一个字段」：

  | 已有消息数 | 单条追加耗时 |
  |---|---|
  | 10 | 2.0 μs |
  | 1000 | 17.6 μs |
  | 10000 | 168.9 μs |

  修法：把「`content` 不为 None」做成**构造时的不变式**
  （`Message.__init__` / `ToolCalls.__init__` 里 `"" if content is None else content`），
  `limit_messages()` 回归纯钩子（基类 `pass`）。追加变成常数时间 **1.0 μs**。

  连带好处：覆写 `limit_messages()` 时**不需要**再调 `super()` 了。

  行为变化：`content: null` 的 wire 消息解析后归一成 `""`，`dump_messages()`
  往返输出 `""` 而不是 `null`（OpenAI / DeepSeek 都接受两者）。

  回归测试：`test/test_context_operations.py` 的 `TestContentInvariant`（6 例，
  含一条性能守卫：5000 条历史后单条追加必须 < 50 μs）。

- **`Agent.messages` 会和上下文脱钩，往里塞 dict 会让后续请求崩**（严重）。
  `Agent.__init__` 里 `self.messages = self.context_manager.get_messages()` 缓存了裸列表，
  而 `set_messages()` 内部会换一个新列表 —— 于是：

  ```python
  agent.context_manager.set_messages([...])   # 合法用法
  agent.get_messages()                        # 还是旧列表
  ```

  同一根因下，`agent.messages.append({"role": "user", ...})`（0.7.3 里完全合法的写法）
  能塞进去，然后在下一次 `get_raw_messages()` 抛
  `AttributeError: 'dict' object has no attribute 'to_messages'` —— 报错位置离出错代码很远。

  修法：

  - `Agent.messages` / `MultimodalAgent.messages` 改成 **property**：读时实时取
    `context_manager.get_messages()`，赋值转发 `set_messages()`（所以
    `agent.messages = [...]` 仍然可用）。删掉四处缓存赋值。
  - `ContextManager.messages` 换成 `MessageList`（`list` 子类）：`append` / `insert` /
    `extend` / `__setitem__`（含切片）只接受 `Message` / `ToolCalls`，塞 dict **当场**
    抛 `TypeError` 并提示改用 `add_messages([...])` / `set_raw_messages([...])`。
  - `isinstance(cm.messages, list)` 仍然成立，切片、排序、迭代都不受影响。

  注意：下游自定义 `ContextManager` 若在 `limit_messages()` 里写
  `self.messages = system + rest`，列表会退化成普通 `list`、类型校验失效 ——
  想保留校验就写 `MessageList(system + rest)`。

  回归测试：`test/test_context_operations.py` 的 `TestMessageList` /
  `TestAgentMessagesProperty`（13 例）。

- **`tool_calls` / `tool_calls_result` 和 `messages` 是两份数据，会脱节**。
  `ContextManager` 除了 `messages` 之外还维护两个独立列表，只在 `add_*` 时 append，
  `set_messages()` 和删除消息时**都不清理**：

  ```python
  cm.set_messages([SystemMessage("新上下文")])
  cm.get_tool_calls()      # → 还有 1 条，上下文里其实已经没有了
  cm.get_tools_result()    # → ['结果1']
  ```

  于是 `agent.get_tools_call_result()` 会报**已经从上下文删掉**的内容。

  修法：删掉这两个列表，`get_tool_calls()` / `get_tools_result()` /
  `get_tool_result_contents()` 全部从 `messages` 里的 `ToolCalls` 派生 ——
  单一数据源，删掉一个 `ToolCalls` 时调用和结果一起消失。
  `tool_calls` / `tool_calls_result` 保留为**只读属性**，返回不可变 `tuple`
  （`cm.tool_calls.append(...)` 会立刻 `AttributeError`，不会悄悄污染派生缓存；
  旧代码读、`len()`、索引、迭代都照常）。

  连带的行为变化：

  - 找不到对应回合的工具结果不再出现在统计里（以前会留一条幽灵记录）
  - `add_tool_calls_result()` 不再原地给传入的 item 塞 `result` / `tool_name`
  - 结果顺序改为按**对话顺序**（以前是执行完成顺序）

  下游要改的：`tina-tui` 的 `make_unlimited_context_manager()` 删掉了两行
  `manager.tool_calls = list(...)`（`set_messages()` 已经带上了全部历史）。

  派生结果带缓存：`messages` 或工具结果的任何改动都会 bump 一个 `Revision` 计数器
  （`MessageList` 和 `ToolCalls.results` 都是受控容器，写入即通知），缓存条目按版本号
  失效，所以既不会脱节，也不用每次遍历。命中时是 O(1)：

  | 工具调用数 | 每次遍历 | 缓存命中 |
  |---|---|---|
  | 200 | 0.063 ms | 0.18 μs |
  | 1000 | 0.363 ms | 0.26 μs |
  | 4000 | 3.666 ms | 0.20 μs |

  只有真正发生改动时才重算一次（4000 个调用约 3.8 ms）。

  回归测试：`test/test_context_operations.py` 的 `TestToolCallsSingleSource`（16 例）。

- **打断一轮推理会在上下文里留下孤儿 `tool_calls` → 之后每次请求都 400**（严重）。
  OpenAI 格式是硬性要求：带 `tool_calls` 的 assistant 消息后面必须紧跟**全部**对应的
  tool 消息。少一条，整份上下文就永久非法，服务端原文：

  ```
  An assistant message with 'tool_calls' must be followed by tool messages
  responding to each 'tool_call_id'. (insufficient tool messages following tool_calls message)
  ```

  以前有三条路径会破这个不变量，现在都补上了：

  | 路径 | 现象 |
  |---|---|
  | 工具执行到一半被 cancel（Esc / Ctrl+C / `task.cancel()`） | 已写入 `assistant(tool_calls)`，但 `add_tool_calls_result` 永远执行不到 |
  | 消费者在流式 `yield` 处 `break`（生成器迟迟不被关闭） | `add_tool_calls` 写在 `yield` 之前，工具连跑都没跑 |
  | 工具抛 `BaseException`（`SystemExit` 等） | worker 死掉，结果被 `if res is not None` 静默过滤 |

  修法：
  - `BaseAgentRuntime._ensure_tool_results()` —— 幂等地把「上下文里**声明过**、
    但没有对应 tool 消息」的 `tool_call_id` 补一条「该次工具调用被中断，未产生结果」。
    只补声明过的，避免造出另一种非法上下文（tool 消息没有对应的 assistant(tool_calls)）。
  - `_execute_tool` / `_aexecute_tool` 用 `except BaseException` 兜底后**原样抛出**，
    不吞打断信号。
  - 流式路径把 `add_tool_calls()` 挪到 `yield` **之后**、执行之前 —— 消费者 break 时
    上下文里干干净净，而不是留半截。
  - `ToolsExecutor.execute()` 不再过滤 `None` 结果；`_execute_sync_logic()` 不再把
    「线程被 BaseException 打死」误报成「工具执行超时」。

  复现脚本 `little_toy/repro_orphan_tool_calls.py`，回归测试 `test/test_orphan_tool_calls.py`。

- **`MultimodalContextManager.add_assistant_message` 漏了 `name` 参数**：
  它覆写了父类 `ContextManager.add_assistant_message(self, message, name=None)`，
  但签名只有 `(self, message)`，而方法体与父类逐行等价。于是
  `Agent.add_message(role="assistant", content=..., name=...)`（按父类签名传位置参数）
  在多模态链路上必然抛 `TypeError: takes 2 positional arguments but 3 were given`。
  修法是**删掉这层无意义的覆写**，直接继承父类。

---

## [0.7.3] - 2026-10-10

### 修复

- **`MultimodalAgent` 用不了 `file_id`（Files API）**：这是「下游全支持、上游没贯通」的遗漏 ——
  `build_multimodal_message` 和 `MultimodalContextManager.add_user_message` 一直都有
  `input_file_id` / `file_id` 参数，但 `MultimodalAgent` 与
  `ToolCallingMutilemodalAgentRuntime` 只暴露了 `image` / `audio` / `url`，
  参数传到中间层就断了，用户无法通过 `agent.apredict(file_id=...)` 使用 Files API 引用。
  - 现在 `predict` / `apredict` / `apredict_no_stream` 以及 runtime 的四个 prediction
    方法都接受 `file_id`。
  - 新参数**追加在参数表末尾**（`min_p` 之后），老的按位置传参不受影响。
  - 用法：`agent.apredict(instruction="看看这张图", file_id=[fid])`，
    其中 `fid = FilesAPI().upload_cached("a.png")`。
  - 相比内联 base64，`file_id` 在多轮长会话里不必每轮重传图片数据。
- **`FilesAPI.exists()` 对已删除的文件会抛异常**：OpenAI 对不存在的 `file_id` 返回 404，
  但 **DeepSeek 返回 400**（`invalid_request_error: file_id does not exist or is not
  created under your account`，实测）。原实现只认 404，其余一律
  `raise APIRequestFailed` —— 于是「查一下这个文件还在不在」这种最正常的用法会直接炸，
  `delete()` 之后紧跟 `exists()` 就复现。
  - 现在 404、以及「400 + 不存在类文案」都返回 `False`；其他状态码（含**无关的 400**）
    仍然抛异常，不会被吞掉。
- **`BaseMultimodalAPI` 同样没暴露 `file_id`**：这是上一条的另一半 —— 直接调 LLM
  （不走 agent）的入口 `predict` / `predict_no_stream` / `predict_stream` /
  `apredict` / `apredict_no_stream` / `apredict_stream` /
  `_prepare_multimodal_messages` 都只认 `input_image` / `input_audio` / `input_url`，
  而 `build_multimodal_message` 一直支持 `input_file_id`。
  - 现在 7 个方法统一加上 `input_file_id`。
  - `_prepare_multimodal_messages` 的新参数追加在末尾，**老的 8 个位置参数调用不受影响**。

### 测试

- 新增 `test/test_multimodal_file_id.py`（18 例）：签名防回归、端到端贯通、多图顺序、
  与 `image` 混用、`_content_length` 对 `file` 块的开销、超长上下文裁剪不崩，
  以及 `BaseMultimodalAPI` 的 `input_file_id`（含老位置传参兼容）。
- `test/conftest.py` 的 `MockLLM.apredict` 补上非流式分支（对齐 `BaseAPI.apredict`
  的 `stream=False` 默认值），此前它总是返回 AsyncGenerator。
- `test/test_files_api.py` 新增 3 例：DeepSeek 式 400 not-found 返回 `False`、
  无关 400 仍然抛异常、`_is_missing` 的状态码矩阵。

---

## [0.7.2] - 2026-10-09

### ⚠️ 破坏性变更

- **删除 `tina.utils.system_tools`**（547 行）。这个模块名说的是「系统工具」，内容却几乎全是文件读写与命令执行，语义不准。
  - 替代：`tina.utils.coding_tools.CodingTools`，工具前缀从 `tina_sys_tools_*` 改为 `code_*`
    （`read_code`→`code_read`、`write_code`→`code_write`、`terminal`→`code_bash` 等）
  - 迁移：`from tina.utils.system_tools import system_tools` → `from tina.utils.coding_tools import CodingTools`
- **`tina.llm` 不再导出 `is_file_id`**，`files_api.py` 里的函数本体也一并删除。
  - 迁移：不再需要判断前缀，直接把值传给 `FilesAPI` / 多模态消息的 `file_id` 字段即可。
- **`Agent` / `MultimodalAgent` 的 `system_prompt` 行为变化**：未显式传 `system_prompt` 时，现在会**保留**传入的 `context_manager` 自带的系统提示（以前会被默认提示覆盖）。
  - 影响：`Agent(llm=..., tools=..., context_manager=YourCM())` 这类写法，以前 `YourCM` 的系统提示会静默失效，现在会保留。要显式覆盖仍然传 `system_prompt=`。
- **`TuiMessageStore.snapshot()` 语义修正**：供会话持久化用的「扁平字段快照」改名为 **`dump_snapshot()`**，`snapshot()` 恢复成 0.7.1 的「深拷贝快照（供界面安全遍历）」。
  - 迁移：持久化场景把 `.snapshot()` 改成 `.dump_snapshot()`；`load_snapshot()` 不变。

### 新增

- **`CodingTools`（`tina.utils.coding_tools`）**：主包内置的编码工具包（命名空间 `code`）——
  `code_read` / `code_glob` / `code_grep` / `code_write` / `code_edit` / `code_patch` / `code_bash`。
  重点在可靠的局部编辑（精确匹配 + 唯一性校验 + 原子写）与 unified diff 批量应用。纯标准库实现。
- **`CodingContextManager`（`tina.utils.coding_context`）**：项目感知的上下文管理器，
  自动把 `AGENTS.md` / `.tinacode.md` / `.tina.md`、工作目录与目录结构摘要注入系统提示，
  可用 `refresh_project_context()` 刷新。
- **`tina.utils.session_store`** 从 `tina.utils` 正式导出：`SessionMeta` / `SessionStore` / `ensure_session_dir`。
- **`Agent.refresh_mcp_tools()`**：按当前 MCP 连接重新合并工具；
  `add_mcp_server` / `remove_mcp_server` 会自动调用，动态增删的 MCP 服务其工具立刻可用。
- **`tinacode` 命令**（随 `tina-tui` 安装）：在任意目录直接起一个编码 agent，不用写 Python。
  工作目录 = 你敲命令时所在目录，会话存到 `<cwd>/.tina/chat_sessions/`，
  配置读 `<cwd>/tina.env` 或回退全局 `~/.tina/tina.env`。
- **TUI**：
  - `#export` / `#save` 导出会话为 Markdown；会话快照恢复（保留耗时/timing 等实时状态）
  - `#paste` / `Alt+V` 附加图片（终端吃掉 `Ctrl+V` 时的可靠入口），`#paste 路径.png` 按路径指定
  - `#balance` 显示账户余额与本轮花费（用余额差值估算，无需维护单价表）
  - 状态栏显示 prompt 缓存命中率
  - 忙碌时提交的消息**入队**（显示「排队中」），当前轮次结束后自动发送

### 修复

- **TUI 滚动**：贴底时直写 `scroll_y` 会留下陈旧的 `scroll_target_y`，导致滚轮一档就把视口拽回旧位置
  （长会话下表现为「从上次输入消息的位置跳过去」）。改用 `scroll_to(animate=False)` 同步两者。
- **TUI 窗口化渲染**默认关闭（`TinaTUI.WINDOWED = False`）：真实终端里代价大头是重绘而非布局，
  实测 Windows Terminal 下开启反而更卡；保留为长历史频繁滚动场景的可选项。
- **`Tools(tools_executor=...)` 的可变默认参数**：`ToolsExecutor()` 作为默认值会在所有 `Tools` 实例间共享，
  改为 `None` 再按需构造。
- **`tinacode` 的 DeepSeek 思考模式**：补上 `enable_deepseek_reasoning_tools`，
  否则「思考 + 工具调用」多轮后会报 `The reasoning_content in the thinking mode must be passed back to the API`。
- `from tina.llm import *` 不再因 `__all__` 里残留 `is_file_id` 而抛 `AttributeError`。

---

## [0.7.1] - 2026-10-05

- 同步 README 描述，无代码变更。

## [0.7.0] - 2026-10-0x

- `BASE_URL` 不再需要自带 `/chat/completions`，会自动补全。
- TUI 与多 Agent 环境拆成独立发行包（`tina-tui` / `tina-multi-agent`），主包内仅保留 `tina.utils.*` 兼容转发壳。
