# 下游案例：HUTBFight 多 Agent 团队

> 记录时间：2026-10
> 对象：`D:\development\projects\HUTBFight`（独立游戏「HUTBFight / HXTB」的美术策划仓）
> 依据：`AGENT_TEAM.md` + `Agents/agent_team.py`(633 行) + `packages/tina-multi-agent/`
> 说明：这是 **tina 的下游使用案例**，不是 tina 核心的一部分。tina 侧只提供
> `MultiAgentEnvironment` / `MessageBus` / `MultiAgentWeb` 三个东西，其余全是项目自己的代码。

---

## 一、它是什么

给一个独立游戏（校园剧情解谜）配的 **7 人 AI 美术 + 策划团队**。用户当制作人，
通过 Web 控制台或飞书下需求，团队自己拆活、干活、交素材。

| 角色 | 职责 | 特殊装备 |
|---|---|---|
| **策划**（总负责） | 统筹、拆任务、拍板、汇总、验收 | Playwright MCP（能开浏览器真跑游戏页面截图验收） |
| **文案** | 剧情、对白、命名、润色 | — |
| **角色美术1 / 2 / 3** | 角色像素素材（立绘/动作/换装），**三人同岗位并行**，按角色分工 | PixelLab MCP |
| **UI美术** | HUD / 按钮 / 面板 / 图标 / 排版配色 | PixelLab MCP |
| **物品美术** | 武器 / 消耗品 / 装备图标 | PixelLab MCP |

全队共用一套工具底座：

- `v_take_screenshot` / `v_get_image` —— 看图（`return_image=True`，模型真能看见）
- `search_web_search` / `search_fetch_url` —— Tavily 检索
- `code_read` / `code_glob` / `code_grep` / `code_write` / `code_edit` / `code_bash`
  —— `CodingTools(root=仓库根)`

**队内没有「开发」**：Unity 工程那边的开发 Agent 由用户在 `HXTBFight!` 目录自己跑，
但两边是**双向直连**的（7077 / 7079 两个端口，见第四节），不经过用户转述。

---

## 二、怎么实现的：星型拓扑 + 消息总线

核心是 tina 的 `MultiAgentEnvironment`
（`packages/tina-multi-agent/tina_multi_agent/environment.py`，490 行）。

### 2.1 结构

```
用户 / 飞书 / 开发Agent
        │  env.predict(text, main_agent="策划")  或  POST /instruction
        ▼
   MessageBus（一个 asyncio.Queue + history 池 + listener）
        │  _dispatch_loop
        ▼
  ┌─────────────┬─────────────┬──────────┬─────────┐
  │ inbox:策划   │ inbox:文案   │ inbox:角色1│ ...     │   ← 每个 Agent 一个 asyncio.Queue
  │ worker      │ worker      │ worker   │         │   ← 每个 Agent 一个常驻 task
  └─────────────┴─────────────┴──────────┴─────────┘
        │  _inject_message → 写进该 Agent 的 context_manager → 跑一轮 apredict
        ▼
   该 Agent 用 send_message(recipient="策划", content=...) 把结果丢回总线
```

### 2.2 三个关键机制

#### ① `send_message` 工具是自动生成的

`start()` 时给每个 Agent 注册一个 `send_message` 工具，**描述里动态拼上当前所有其它
Agent 的名字**：

```python
description = (
    "向其他 Agent 发送消息；不指定 recipient 时广播给所有其他 Agent。"
    "可用的 Agent: " + "、".join(targets)
)
```

所以模型是「看见名单才知道有谁」，不是靠提示词硬编码。

#### ② 注入成「另一个 assistant 说的话」

同伴发来的消息**不是** `user` 角色，而是：

```python
{"role": "assistant", "name": message.sender, "content": message.content}
```

DeepSeek 这类要求 `reasoning_content` 的模型，会补一个空串兜底（`_reasoning_required`）。
这样模型看到的对话是「我（策划）说 → 角色美术1 说」，而不是「用户在跟我说话」。

#### ③ 忙的时候也能插话

`_register_injection_handler` 给每个 Agent 挂 `before_llm_call` 钩子：每轮 LLM 调用前
把 inbox 里新到的消息全灌进上下文。所以策划正在干活、美术回执到了，**不用等这一轮结束**，
在工具跑完、下一次 LLM 调用前就进了上下文。

worker 里还有一层等待：

```python
while agent.state in {"tool_calling", "on_tool_confirm", "error"}:
    await asyncio.sleep(0.05)
```

—— 不往正在调工具的 Agent 里塞消息。

---

## 三、几个实现上的取舍

### 3.1 ⚠️ 星型拓扑是**提示词约束**，不是代码约束

`send_message` 允许任何 Agent 发给任何 Agent，也能广播。真正限制它的只有
`Agents/prompts/rules.md` 这 8 行：

```
- 除总负责外，成员只与总负责定向通信：send_message(recipient="{LEAD}", content=...)
- 禁止广播（总负责的最终结论除外）；不要发送纯确认、寒暄、复述类消息。
- 收到包含 [DONE] 的消息后必须立即停止，不得再发送任何消息。
```

`[DONE]` 终止信号也是提示词约定，不是代码里判的。模型不听话就能绕过 ——
这是当前设计的固有风险。要在代码层拦住，可以在 `_register_communication_tool` 里
按 `name` 校验目标。

### 3.2 每个 Agent 独立的自动压缩（`CompactingRuntime`）

> ⚠️ **这段是反例，别照抄。**
>
> 这里为了「在一轮推理之前插一脚」而**继承 `ToolCallingMutilemodalAgentRuntime`
> 覆写 `arun_prediction_stream`**，代价是：运行时的实现一改就得跟着改，而且
> `_maybe_compact()` 和推理循环揉在同一个方法里，很难单测。
>
> **推荐做法**：用事件。`before_llm_call` 处理器**支持 async**，在里头判断
> 占用率、该压就压，返回新的上下文即可 —— 见 [events.md](./events.md)。
> 运行时保持原样，不继承、不打补丁。
>
> 另外它把「暂停收件箱注入」写成了 `self._suspend_inbox_injection = True`，
> 这种 `setattr` 私有属性的约定 IDE 和类型检查都发现不了，应该改成
> `env.pause_injection()` 之类有名字的公开方法。

继承 `ToolCallingMutilemodalAgentRuntime`，在 `arun_prediction_stream` 前插一个
`_maybe_compact()`：

- 按**字符数**统计（system + 各条 content），到 `COMPACT_AT` 就压
- **主路径**：把「请你根据过去的历史，总结你接下来需要用的信息」当普通用户输入
  丢给自己（对齐 TUI 的 `#compact`），收集最后一段正文
- **兜底**：Agent 没吐正文，就退回独立构造 transcript 交给 LLM 总结
- 结果写回 system 尾部，标记 `【历史对话摘要（自动压缩）】`，只保留本轮触发的那条消息

阈值换算链：`1M token × 0.75 ÷ 0.9 ≈ 83 万字符`。

用 0.9 这么保守，是因为**这个项目真出过事故** —— 约 100 万字符就打满了 1048576 窗口
（比例接近 1.0），而且字符统计**不含工具参数**（`code_write` 的整份文件内容），
真实占用只会更高。

压缩期间会 `_suspend_inbox_injection = True`，防止「压缩回合」把队列里的消息吸进来
又被清掉。

### 3.3 存档 / 读档

`TeamStore`：每轮 `on_turn_end` + 进程退出（`atexit`）自动保存到
`memory/agent_team_session.json`，内容是**各 Agent 的完整上下文 + 消息总线历史**。
写入用 `tmp.replace()` 原子替换。

下次启动自动读回来，接着聊。改名过的 Agent 靠 `LEGACY_AGENT_NAMES`
（`美术` / `角色美术` → `角色美术1`）迁移，不丢历史。

### 3.4 打断与失败处理

- **打断**：`_turns` 记当前推理 task，`_partials` 记已流出但还没写进上下文的正文。
  取消后 `_finalize_interrupt` 会：
  1. 给已发出但没结果的 `tool_call` 补一条「该次调用被打断」
     （否则上下文留孤儿 `tool_calls`，之后每次请求都 400）
  2. 把部分正文写回
  3. 触发 `on_turn_end` 让状态复位
- **后端致命错误**（402 余额不足 / 401 鉴权）：`classify_api_error` 分类后置
  `_backend_error`，**全队暂停**（压缩也会跳过，不白打必然失败的调用），
  成功一轮后自动恢复。飞书版还会推一条告警给用户。

### 3.5 提示词外置

`Agents/prompts/` 下一个角色一个 `.md`，启动时读、支持 `{LEAD}` / `{ART1}` 这种占位符。
角色美术三人**共用同一份 `role_art.md`**，靠 `{name}` 区分自己是谁。改提示词不用动代码。

`lead.md` 除了职责，还塞了一大段「让模型对上制作人电波」的内容 —— 关于命名
（为什么「口渴可乐」比「露特可乐」好）、UI 设计脑回路（手机 UI 为什么用左侧按钮列
而不是图标）、美术验收流程（A/B 子类横向对比带标号）的个人偏好，全写在里面。

---

## 四、队外协作：和开发 Agent 的**双向**直连

队里没有开发 Agent，但两边有**双向直连**，不经过用户转述。三层端口：

| 端口 | 谁 ↔ 谁 | 协议 |
|---|---|---|
| **7077** | 开发 → 团队 | `POST /instruction`（`MultiAgentWeb` 的 FastAPI） |
| **7078** | 开发 → Unity 编辑器 | TCP，JSON，`Assets/Editor/AgentBridge.cs` |
| **7079** | 团队 → 开发 | `POST /send`（开发侧自建的收件箱 HTTP 服务） |

### 4.1 开发 → 团队：`Ask_Design`

`HXTBFight!\code_agent.py` 里的工具，自动补 `[开发Agent]：` 前缀：

```python
@tools.register()
async def Ask_Design(main_agent: str, content: str) -> str:
    text = content.strip()
    if not text.startswith("[开发Agent]"):
        text = f"[开发Agent]：{text}"
    resp = await client.post(TEAM_CONSOLE_URL,
                             json={"content": text, "main_agent": main_agent or None})
```

`TEAM_CONSOLE_URL` 默认 `http://127.0.0.1:7077/instruction`，可用环境变量覆盖。

服务端只是把它变成一条普通外部指令：

```python
message = self.env.predict(content, main_agent=main_agent)
```

`env.predict` 构造的是 `Message(sender=<环境名>, role="user")` ——
所以**开发发来的消息在团队侧表现为「用户说的话」**，不是「另一个 Agent 说的」。
这是刻意的：策划看到的是「用户/需求方给的汇报」，而不是需要它回信的同事。

失败时会明确告诉模型原因（「连不上团队控制台…团队侧可能没在跑 agent_team.py」），
以及服务端返回 `ok: false` 时的错误体。

### 4.2 团队 → 开发：收件箱（`HXTBFight!\Tools\inbox.py`）

开发侧自己起一个 HTTP 服务（`127.0.0.1:7079`），**文件即队列**：

```
别人 ──POST /send──▶ inbox_server ──写文件──▶ .tina/inbox/*.json
                                                    │
开发 Agent 的 TUI 每 1.5 秒轮询 ────────────────────┘
  · 空闲 → 直接开一轮新对话（等同于用户在输入框打字）
  · 忙   → 塞进 TUI 自己的「排队消息」队列，本轮结束后自动发
```

关键实现：

- **原子写入**：先写 `.tmp` 再 `os.replace()`，读的一方永远看不到半截文件
- **文件序**：`{seq:06d}-{uuid}.json`，`_next_seq()` 扫目录取最大值 +1，所以天然按序
- **取走即删**：`drain()` 读完就 `os.remove`；`peek()` 只看不动
- **消息体**：`{"id", "seq", "from", "content", "ts", "ts_text"}`，多余的键原样保留
- **兼容多种 body**：`content` / `message` / `text` 都认，`from` / `sender` / `main_agent` 都认；
  不是 JSON 就把整个 body 当 content

注入到 TUI 时被包装成「像用户发的」：

```python
f"【收件箱消息】来自 {sender}（{when}）\n{content}"
```

然后走 TUI 原生机制（`_inject_user_message`）：空闲就 `_run_turn(text, [])` 直接开一轮，
忙就 `context.add_user(text, queued=True)` + 塞进 `_queued_turns`。所以**有气泡、
进上下文、能被 Esc 打断**，和真人打字完全一致。

开发侧还注册了 `Check_Inbox` 工具（手动查/取），但平时不用——TUI 会自动轮询注入。

### 4.3 实测证据

开发侧会话文件里有真实注入记录（`role: "user"`）：

```
【收件箱消息】来自 策划（2026-10-19 12:17:30）
第二条：忙的时候应该排队
```

团队侧消息总线里有 7 条 `sender="开发"` 的历史记录（R243~R245 那几轮回执，
`recipient="策划"`），内容是「[开发] R245 只读排查回执：4 问全部有数据（未改任何文件，0 写入）」
这类汇报。总线历史共 2581 条，发送者分布：

```
策划 944 / 用户（飞书）605 / HUTBFight 团队 414 / 角色美术1 235 / UI美术 185
文案 113 / 物品美术 50 / 角色美术2 24 / 开发 7 / 角色美术3 4
```

### 4.4 两边都是「伪装成用户输入」

一个对称的设计：

| 方向 | 落到对方是什么角色 | 为什么 |
|---|---|---|
| 团队 → 开发 | `user`（TUI 排队消息） | 开发 Agent 不需要知道「这是策划在跟我协作」，当成需求方下的一条指令即可 |
| 开发 → 团队 | `user`（`env.predict`） | 策划不需要「回信」，只需要看到汇报然后继续统筹 |

### 4.5 与 Unity 编辑器的第三层（7078）

开发 Agent 还有 `v_unity` 工具，走 TCP 连 `127.0.0.1:7078`（Unity 侧
`Assets/Editor/AgentBridge.cs` 起的服务）。协议是「连上 → 发 UTF-8 JSON →
`write_eof()` 半关 → 读回 JSON」。

所以开发 Agent 能真的**在 Unity 里建物体、改 SerializedProperty、渲一帧出 PNG、读 Console 报错**
—— 这是「美术团队 → 开发 → 引擎」的完整闭环。桥本身的设计（跨线程调度、26 个 op、自愈）
见 **8.4**。

### 4.6 飞书通道（另一条独立链路）

`Agents/agent_team_with_lark.py` 把**用户**和策划连起来，与开发通道并行：

- 用户飞书发消息 → 打 `【飞书】` 标记 → `env.bus.put(Message(sender="用户（飞书）", recipient="策划", role="user"))`
- 策划用 `lark_send_to_user` 发文本/图片/文件回用户
- 后端进入致命错误（余额/鉴权）时，用飞书推一条告警（`bridge.send` 是同步网络调用，
  丢线程里跑，不阻塞事件循环）

> ⚠️ 注意 UTF-8：往 7079 发消息**必须**保证 body 是 UTF-8。用 PowerShell 的
> `Invoke-RestMethod` 直接发会乱码，实际用的是 node `fetch`（`inbox.py` 的文档里也给了
> 三种写法，PowerShell 那种要显式 `[Text.Encoding]::UTF8.GetBytes(...)`）。

---

## 五、Web 控制台（`MultiAgentWeb`）

FastAPI + WebSocket，`http://127.0.0.1:7077`：

| 能力 | 实现 |
|---|---|
| 实时看每个 Agent 的输出/思考/工具调用 | `make_stream_handler` 逐 Agent 转发 chunk |
| 定向发送 / 广播 | 左下角选目标 |
| 工具确认弹窗 | `on_tool_confirmation` → WebSocket 请求 → 等用户点 |
| 权限记忆 | 右上角可把某工具设「始终允许 / 始终拒绝」，`_permission_snapshot` |
| 打断 | `_handle_interrupt` → `env.interrupt(name)` |
| 队列可视化 | `_queue_snapshot` + `_on_queue_change` |

前端就一个 53.7KB 的 `index.html`，没有构建步骤。

---

## 六、tina 侧需要提供什么

下游要跑起这套，tina 只需要三样东西：

| 组件 | 位置 | 作用 |
|---|---|---|
| `MultiAgentEnvironment` | `tina_multi_agent/environment.py` | Agent 注册、收件箱、分发循环、`send_message` 注入 |
| `MessageBus` / `Message` | `tina_multi_agent/message_bus.py` / `message.py` | 队列 + 历史池 |
| `MultiAgentWeb` | `tina_multi_agent/web/server.py` | FastAPI + WebSocket 观测/控制层 |

导入路径兼容层在 `tina/utils/multi_agent/`（转发到 `tina_multi_agent`，
未安装扩展包时给出明确提示）。

其余（角色、提示词、工具集、压缩、存档、飞书）**全是下游自己写的**。

---

## 七、观察到的三点

1. **`send_message` 是软约束**（见 3.1）。如果哪天模型开始乱广播，代码层面没有拦截。
   要加的话在 `_register_communication_tool` 里按 `name` 判一下目标就行。
2. **三个美术共用同一个 PixelLab `MCPClient` 实例**
   （`pixellab = build_pixellab_mcp()` 建一次，传三次）。好处是省连接，
   但如果 PixelLab 那边不支持并发请求，三人同时干活会互相等。
3. **跨进程协作全靠「约定」**：7077 / 7079 两边都是把对方的消息当成 `user` 输入，
   没有任何握手、ack、重试或去重。收件箱发出去就删文件，开发 Agent 那 1.5 秒
   轮询窗口内如果进程没起，消息就永远留在 `.tina/inbox/` 里等下次启动。
   （实际用下来没问题，但要清楚它没有可靠性保证。）

---

## 八、开发 Agent 的实现（队外那一半）

### 8.1 形态

单文件 `HXTBFight!\code_agent.py`（350 行），由 `tinacode.bat` 启动：

```bat
setlocal DisableDelayedExpansion
cd /d "%~dp0"
"D:\development\projects\tina\.venv\Scripts\python.exe" ".\code_agent.py"
```

> 目录名带 `!`，所以**必须 `DisableDelayedExpansion`**，否则 `%~dp0` 里的感叹号会被
> 延迟展开吃掉。`cd /d "%~dp0"` 也是必须的 —— `CodingTools` / `CodingContextManager`
> 都按 cwd 解析路径，从别处启动会读错根目录。

Agent 本体：

```python
magent = MultimodalAgent(
    llm=BaseMultimodalAPI(),                    # 读 tina.env：deepseek-flash
    tools=combined_tools,                       # v_* + code_*
    mcp=mcp,                                    # playwright
    name="吃白饭的大肥鱼",
    context_manager=CodingContextManager(
        root=".",
        tools=combined_tools,
        extra_instructions="【PERSONA_LOAD】CETACEA_LOLI MODE_TAIL_FLUKES",
    ),
    max_tool_loop=2000,
)
enable_deepseek_reasoning_tools(magent)
```

`CodingContextManager(root=".")` 是「把项目结构自动灌进系统提示」的那个 context manager ——
所以它一启动就知道自己在什么仓库里、有哪些文件。

### 8.2 工具集

| 命名空间 | 工具 | 说明 |
|---|---|---|
| `v_` | `take_screenshot` / `get_image` | 看图（`return_image=True`） |
| `v_` | `click` | `require_confirmation=True` |
| `v_` | `Ask_Design` | **→ 团队**（7077） |
| `v_` | `unity` | **→ Unity 编辑器**（7078） |
| `v_` | `Check_Inbox` | 手动查/取收件箱（平时不用，TUI 自动轮询） |
| `code_*` | read / glob / grep / write / edit / patch / bash | `CodingTools()`，root = cwd |
| MCP | `mcp_playwright_*` | stdio，`npx -y @playwright/mcp@latest` |

### 8.3 界面：`InboxTUI`（继承 `TinaTUI`）

唯一的改动是加一个收件箱轮询：

```python
class InboxTUI(TinaTUI):
    @on(Mount)
    def _start_inbox_poller(self) -> None:
        self.set_interval(INBOX_POLL_SECONDS, self._poll_inbox)   # 默认 1.5s
        self.call_after_refresh(self._set_status, f"就绪 · 收件箱 :{_inbox.DEFAULT_PORT}")
```

> ⚠️ **绝对不要在子类里写 `on_mount` 再 `super().on_mount()`**。textual 会沿 MRO
> 收集每一层的 `on_<消息>` 处理器，基类的 `on_mount` 会被派发一次、再手动调一次 = 跑两遍
> ⇒ 欢迎块重复 mount ⇒ `DuplicateIds: 'welcome'`。正确做法是用 `@on(Mount)` 挂一个
> **名字不同**的处理器。

注入走 TUI 原生机制，所以和真人打字完全一致：

```python
def _inject_user_message(self, text: str) -> None:
    if getattr(self, "_busy", False):
        block = self.context.add_user(text, queued=True)
        self._mark_dirty(block)
        self._request_scroll()
        self._queued_turns.append((block.id, text, []))
    else:
        self._stick = True
        self._turn_worker = self._run_turn(text, [])
```

`auto_confirm=True` —— 无人值守，工具确认一律自动放行。
起不来时回退 `run_agent_in_tui(agent=magent, max_tokens=1000000)`，收件箱功能丢失但不崩。

### 8.4 Unity 桥（`Assets/Editor/AgentBridge.cs`，1494 行）

`[InitializeOnLoad]`，Editor-only（不进构建）。核心是**跨线程调度**：

```
后台线程 ListenLoop           主线程 Pump（EditorApplication.update 驱动）
  AcceptTcpClient()  ──┐
  ReadToEnd()          ├─▶ _queue.Enqueue(job)  ──▶  Execute(body)  ← 只有这里能碰 Unity API
  等待 Done.WaitOne()  ──┘                          job.Done.Set()
  写回 UTF-8 JSON
```

- **协议**：客户端连上 → 发 UTF-8 JSON → `Shutdown(Send)` 半关 → 服务端 `ReadToEnd()` 返回
  → 回 JSON → 关闭。半关是协议的一部分，不发就永远读不完。
- **超时**：socket 收发 60 秒，主线程执行 120 秒（超了回「执行超时（主线程没响应）」）。
- **`EnsureListening()` 自愈**：进 Play / 域重载之后，监听线程可能已经死了而 `_listener`
  还非 null —— 原来的 `Start()` 会直接 `return`「已在运行」，桥就**永久失联**（踩过好几次）。
  现在每秒检查一次 `_listener.Server.IsBound`，不在就静默重启。

**支持 26 个 op**（`code_agent.py` 的 docstring 只列了 10 个，Unity 侧实际更多）：

| 组 | op |
|---|---|
| 探活/查找 | `ping` `find` `list` `bounds` `subassets` |
| 建/改/删 | `create` `add` `set` `get` `delete` `rename` `duplicate` `instantiate` `active` |
| 层级 | `reparent` `sibling` |
| 资产 | `save` `prefab` `refresh` `reimport` `importset` `menu` |
| 出图/运行 | `render` `play` `logs` `undo` |
| 专用自检 | `mapcheck` |

几个细节：

- `find` 的 `target` 支持通配（`HUD_*` / `*Dial*` / `UI?HUD`），**精确匹配没命中会自动转
  模糊搜索并列出候选**；`value` 控制范围 `scene`/`asset`/`all`，`component` 可只列含该组件的物体。
- `set` 的 `value` 支持 int / float / bool / string / 枚举 / 对象引用（`Assets/...` 路径或
  32 位 guid）/ Color / Vector2 / Vector3 / 四元数（给欧拉角 `"x,y,z"`）；`field` 是
  `SerializedProperty` 路径，数组要写全（`stats.Array.data[2].key`）。
- `logs` 靠 `Application.logMessageReceived` 缓存最近 **300** 条非 Log 级别消息
  （`value="clear"` 先清再读）。
- `render` 用指定相机渲一帧存 PNG —— 这是「让模型真的看见游戏画面」的出口。

### 8.5 自测

| 脚本 | 验什么 |
|---|---|
| `Tools/inbox_selftest.py` | 收件箱链路：起服务 → 发 3 条（JSON / 纯文本 / 中文+emoji）→ `pending` 不删文件 → `drain` 取走 → 校验顺序/seq/id/空内容拒绝。**用独立端口 7081**，不碰正在跑的 7079，也**不碰 Agent** |
| `Tools/check_*_against_doc.py`（14 个） | 数据表 vs 设计文档的契约校验，全 exit 0 才算过 |
| `Tools/selftest_runner`（dotnet） | 端到端回归，跑完用 `check_selftest_result.py` 判定 |

> `inbox_selftest.py` 的注释说得很清楚：它只验证「HTTP/文件 → 队列」这一段；
> 验证「队列 → Agent 上下文」必须重启 Agent 才能看到。

### 8.6 环境坑（从 `HANDOFF.md` §5 挑跟协作相关的）

| # | 坑 | 对策 |
|---|---|---|
| 1 | **Unity 窗口失焦 ⇒ 编辑器不 tick ⇒ 桥的 `delayCall` 不执行 ⇒ 桥起不来** | `WScript.Shell.AppActivate(<PID>)` 把窗口切前台 |
| 2 | **Unity 进程号会变**（重启过） | 先 `Get-Process Unity` 查当前 PID，别用记下来的 |
| 3 | **Play 模式下 `set` 的值，退出 Play 会全部回滚** | 改场景值：**先退 Play → 再 set → 再 save** |
| 4 | **Play + 窗口在后台 ⇒ 协程/Canvas 不更新 ⇒ `render` 拍到旧帧** | 出图前先 `AppActivate` |
| 5 | **新 `.cs` 要手动加进 `Assembly-CSharp*.csproj`**（Unity 生成的） | 批量插 `<Compile Include>` |
| 6 | **headless（Unity 外）调 `UnityEngine.Debug.Log` 会抛 `SecurityException`** | 自测别走会打日志的代码路径 |
| 7 | **PowerShell 输出中文乱码** | 程序写 UTF-8 文件，再 `code_read` 读 |

第 6 条值得展开：`ECall methods must be packaged into a system module` —— 这是 .NET 10
headless 跑 Unity 程序集的限制。`selftest_runner` 走的是「编译产物 + 状态断言」，
不碰 `Debug.Log` 那条路径。

---

## 附：相关文件

| 路径 | 说明 |
|---|---|
| `HUTBFight/AGENT_TEAM.md` | 项目侧说明（运行方式、环境变量、存档、压缩） |
| `HUTBFight/Agents/agent_team.py` | 团队入口：角色定义、提示词加载、工具装配、压缩 runtime、存档 |
| `HUTBFight/Agents/agent_team_with_lark.py` | 同上 + 飞书通道 |
| `HUTBFight/Agents/prompts/*.md` | 各角色系统提示词 + `rules.md` 协作规则 |
| `HUTBFight/memory/agent_team_session.json` | 存档（各 Agent 上下文 + 总线历史） |
| `HXTBFight!/code_agent.py` | 开发 Agent（队外）：`Ask_Design`、`unity`、`Check_Inbox`、收件箱轮询 TUI |
| `HXTBFight!/Tools/inbox.py` | 开发侧收件箱服务（`127.0.0.1:7079`，文件即队列） |
| `HXTBFight!/Assets/Editor/AgentBridge.cs` | Unity 编辑器桥（`127.0.0.1:7078`） |
| `tina/packages/tina-multi-agent/` | tina 侧实现 |
