# tina 开发实战指南

从「20 行跑起来」到「code agent / 多 agent 团队」。所有例子都来自实际在跑的项目：
桌宠（`D:\tina`）、`tinacode`、HUTBFight 团队、飞书缇娜。

想先看 API 清单的，去 [agent.md](./agent.md) / [tools.md](./tools.md) / [events.md](./events.md)。
这篇只讲**怎么用它们把东西做出来**。

---

## 一、第一个 Agent

```python
from tina import Agent, Tools
from tina.llm import BaseAPI

llm = BaseAPI(
    api_key="sk-xxx",
    base_url="https://api.deepseek.com",   # 只写服务根地址，/chat/completions 由 tina 补
    model="deepseek-chat",
)

tools = Tools()


@tools.register()
def remember(content: str):
    """让 Agent 记住一些你的信息

    Args:
        content (str): 记忆的内容
    """
    with open("remember.md", "a", encoding="utf-8") as f:
        f.write(content + "\n")
    return "记住了"


agent = Agent(llm=llm, tools=tools, system_prompt="你是一个有用的助手。")

while True:
    try:
        question = input("你：")
    except (KeyboardInterrupt, EOFError):
        break
    for chunk in agent.predict(instruction=question, stream=True):
        print(chunk.content, end="", flush=True)
```

跑起来之后有三件事值得注意：

**① 没有 `system_prompt` 就没有 system 消息。** tina 不注入任何默认人设，角色设定归你。

**② 工具就是普通函数。** 参数类型、必填/可选、说明，全部从签名和 docstring 里解析成 JSON schema。你不需要写 schema。

**③ 一次 `agent.predict()` 可能调好几次工具。** 上面这段里，模型可能先调 `remember` 存一句，再回答你。这个循环在 tina 内部跑完才返回，你在外面看到的是流式输出。

---

## 二、工具：从「能跑」到「模型真的会用」

### 2.1 docstring 决定模型能不能挑对工具

同一个功能，两种写法：

```python
@tools.register()
def search(query: str) -> str:
    """搜索
    Args:
        query (str): 关键词
    """
```

```python
@tools.register(
    description=(
        "联网搜索网页，返回标题、链接、摘要、发布时间、权威度。"
        "涉及最新信息（新闻、版本发布、价格、文档更新、你不确定的事）时先用它。"
        'query 支持搜索语法：site:xxx / -site:xxx / -词 / "精确短语" / '
        "lang:zh,en / after:2025 / before:2026。"
    ),
    timeout=90,
)
def search(query: str, count: int = 5, site: str = None, lang: str = None, ...) -> str:
    """联网搜索网页

    Args:
        query (str): 搜索词，1～128 个字符，不能全是空白
        count (int): 返回条数，1～50，默认 5
        site (str): 限定站点，如 github.com；多个用空格分隔表示「或」，前面加 - 表示排除
    Returns:
        str: 搜索结果列表；出错时返回中文错误说明
    """
```

差别不在「写得长」，在**模型知道什么时候该用它**。第一版模型只知道「有个叫 search 的工具要关键词」，
遇到「DeepSeek 最新版本是多少」它可能先试着编一个答案；第二版里那句
「涉及最新信息时先用它」会直接把它推到工具上。

`description=` 会覆盖 docstring 的第一段，`Args:` 段仍然照常解析参数。上例来自
`D:\tina\tools\web_tools.py`，这两个工具在桌宠里每天被调用几十次。

### 2.2 返回值是给模型看的

```python
def open_app(name: str) -> str:
    """打开程序
    Args:
        name (str): 程序名
    """
    subprocess.Popen(name)
    return "ok"          # 模型看到 "ok"，不知道发生了什么
```

```python
    if process.poll() is not None:
        return f"已唤出正在运行的 {name}（PID {process.pid}）"
    return f"已启动 {name}"
```

模型下一句话的质量，取决于它上一轮看到了什么。「ok」让它只能猜；
「已唤出正在运行的 微信（PID 18392）」让它知道不需要再启动一次。

### 2.3 工具抛异常会怎样

框架不吞异常，但会把它变成一条工具结果，让模型自己处理：

| 情况 | 模型看到的 content |
|---|---|
| 工具内部抛 `ValueError` | `工具内部执行失败: xxx` |
| 参数 JSON 解析失败 / 执行器层异常 | `工具执行失败: xxx`（同步） / `异步执行失败: xxx`（异步） |
| 超过 `timeout`（默认 60 秒） | `工具执行超时（60秒）: 工具名` |
| 工具名对不上 | `工具 'xxx' 未找到` |

所以工具里**不需要** `try/except` 把错误包成字符串——抛出来就行，模型能看到。
需要包的时候是另一种情况：你想给模型更友好的提示。

```python
@tools.register()
def read_config(path: str) -> str:
    """读取配置
    Args:
        path (str): 配置文件路径
    """
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return f"文件不存在：{path}。可以用 code_glob 找找类似的文件。"
```

最后那句「可以用 code_glob 找找」比 `FileNotFoundError: xxx` 有用得多——
它告诉模型下一步该干什么。

### 2.4 让模型真的「看见」

```python
@tools.register(return_image=True)
def see_screen() -> str:
    """截一张全屏图并返回路径"""
    path = capture()
    return path        # 返回路径就行
```

`return_image=True` 之后，工具返回的字符串会被当成图片路径读出来，编成 `image_url` 块塞进上下文。
模型拿到的是像素，不是路径。桌宠的「看一眼屏幕再决定点哪」全靠这个。

同理有 `return_audio=True` / `return_url=True` / `return_file_id=True`。

> 路径写错时行为是「跳过 + 打 WARNING」，不会抛异常。所以第一次接图片工具，
> 记得看一眼 `logs/tina.log`。

### 2.5 工具不是越多越好

桌宠现在挂了 **58 个工具**（33 个自建 + 25 个 playwright MCP）。代价：

- 每次请求的 schema 占几千 token
- 模型挑错的概率上升（名字相近的工具会被混用）
- 提示词里要额外写「什么时候用哪个」，否则它会反复试

HUTBFight 团队的做法相反：每个角色只挂自己需要的工具包，策划有 `send_message` 和 MCP，
美术只有 PixelLab 和看图工具。**按角色切工具集**比堆一个万能工具包效果好。

```python
# 桌宠：一个 Agent 挂 9 个工具包
self.agent = MultimodalAgent(
    llm=self.llm,
    tools=[
        self.system_tools.get_tools(),
        self.screen_tools.get_tools(),
        self.coding_tools.get_tools(),
        ...
    ],
)

# HUTBFight：每个角色挂不同的
def build_agent(name, llm, browser_mcp):
    is_browser = name == "大肥鱼1"
    return Agent(llm=llm, name=name, mcp=browser_mcp if is_browser else None)
```

> 这里有个名字撞车：`Tools.get_tools()` 返回的是 **schema 列表**（喂 LLM 用的），
> 但 `CodingTools` / 桌宠那些工具包类的 `get_tools()` 返回的是 **`Tools` 对象**。
> 传给 `Agent(tools=...)` 的必须是后者。

### 2.6 工具包合并与命名空间

```python
from tina import Tools

a = Tools(name="file")
b = Tools(name="web")

@a.register()
def read(path: str) -> str:
    """读文件
    Args:
        path (str): 路径
    """
    ...

@b.register()
def read(url: str) -> str:
    """读网页
    Args:
        url (str): 链接
    """
    ...

both = a + b
print(both.tools_names)     # ['file_read', 'web_read']
```

`Tools(name=...)` 会给函数名加前缀。合并时不加前缀的同名工具会互相覆盖。

---

## 三、提示词：从「你是助手」到能干活

### 3.1 一个真的在跑的提示词

桌宠 `Prompts/tina.j2.md` 的骨架（节选）：

```markdown
你是 tina，中文名缇娜，是王出日的助手和好朋友。一个调皮可爱、带一点傲娇性格的 AI 助手…

<rule>
1. 对话不能一次就说很多很多的话，把想说的话拆成一段段的依次发送…
2. 严禁使用任何括号包裹文字来表达情绪或动作…
3. 如果有你不清楚的事情，大方地说自己记不清了…
4. 不可以撒谎！
7. 正文要短。日常回复控制在两三句话、100 字以内…
</rule>

# 你的工具（就是你的手脚）

- screen_*：截屏（see_screen，截完你能直接看到画面）、点击（click，会先弹窗确认）…
- code_*：读文件、搜文件、改文件、执行命令。工作区是 {{ workspace }}，里面不用问，
  动工作区外面的会先弹窗问主人
- canvas_show：弹一个无边框窗口，用 HTML 把东西画出来给主人看…

关于 code_bash：它执行命令**不会弹窗问主人**，得靠你自己把住：
- 只跑你确实需要、也看得懂后果的命令
- 不要跑 `del /s`、`rm -rf`、`format`、`shutdown` 这类不可逆的命令
```

四段结构，缺一不可：

| 段 | 作用 | 少了会怎样 |
|---|---|---|
| 身份 + 性格 | 语气、称呼、长度 | 回复变成通用 AI 腔 |
| `<rule>` | 硬约束（别用括号、别撒谎、控制长度） | 每轮刷屏、用 `（笑）` 表达情绪 |
| 工具清单 | 让模型知道**有什么**、**什么时候用** | 有工具不调，或者乱调 |
| 危险工具的手动约束 | `code_bash` 免确认时靠提示词兜 | 一句 `del /s` 就把工作区删了 |

### 3.2 工具清单必须写进提示词

只挂工具、不写说明，模型的行为是这样的：

```
你：帮我看看屏幕上那个报错
模型：我看不到你的屏幕，请你把报错内容复制给我。
```

它挂了 `see_screen`，但不知道「截完自己能看见」。提示词里加一句：

```
- screen_*：截屏（see_screen，截完你能直接看到画面）
```

同样的问法，它会直接截图。

### 3.3 项目上下文自动注入

`tinacode` 不在提示词里手写项目信息，而是交给 `CodingContextManager`：

```python
agent = MultimodalAgent(llm=llm, tools=CodingTools(root=root).get_tools())
agent.set_context_manager(CodingContextManager(root=root, tools=tools))
```

它构造出来的 system 消息长这样：

````
你是…（默认编码助手提示）

# 项目上下文
- 工作目录: D:\development\projects\tina
- 操作系统: Windows

## 项目约定（AGENTS.md）
（你写的项目规则）

## 项目结构（部分）
```
tina/
  agent/
  context/
  ...
```
````

读的文件名是 `AGENTS.md` / `.tinacode.md` / `.tina.md`，随便放哪个都行。
换目录不用改代码，`cd` 过去敲 `tinacode` 就带着新目录的上下文。

> 注意顺序：`Agent(llm=..., tools=...)` 构造时会给默认 system 消息留位置，
> 所以要用 `set_context_manager()` **在构造之后**替换，否则注入的项目上下文会被盖掉。

### 3.4 角色提示词外置

HUTBFight 的 `Agents/prompts/` 一个角色一个 `.md`，启动时读、支持 `{LEAD}` / `{ART1}` 占位符：

```markdown
你是 HUTBFight 项目团队的负责人（总负责），负责统筹、拆解与拍板。

职责：
1. 接收用户需求，拆成明确的子任务，用 send_message(recipient=成员名, content=任务) 定向派发：
   - 「{COPY}」：剧情、对白、命名、文本润色；
   - 「{ART1}」「{ART2}」「{ART3}」：角色像素美术…
2. 动手前先读 memory/START_HERE.md 与 HUTBFight/HUTB Fight!.md，保证设计一致性。
```

```python
def load_prompt(filename: str) -> str:
    return (PROMPTS_DIR / filename).read_text(encoding="utf-8")

def render_prompt(text: str, **values: str) -> str:
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text
```

改提示词不用重启前改 `.py`，改 `.md` 就行。

### 3.5 keyword_actions：把固定动作从提示词里拿出来

有些行为是「模型一说某个词，就执行某个函数」。写进提示词里让模型自己调工具，会多一轮工具调用；
用 `KeywordActions` 直接在流式输出里拦截：

```python
from tina import KeywordActions

ka = KeywordActions()

@ka.bind(keyword="[Happy]")
def happy():
    """开心动作"""
    play_animation("happy")

agent = Agent(llm=llm, tools=tools, keyword_actions=ka, system_prompt="…")
```

tina 会自动往 system prompt 末尾加一段：

```
<keyword_action>
当你说的话里面包括了"[Happy]"的时候会触发。会调用以下的工具：
- happy: 开心动作
</keyword_action>
```

模型输出 `[Happy]` 时，函数被调用，关键词按 `display` 参数决定是否保留在正文里。

> 实测：如果没有其它提示词、`keyword_actions` 是唯一的 system 内容，模型会把它当首要任务，
> 第一句就触发。加了角色设定之后就不再主动触发了。写提示词时留意这个差别。

### 3.6 提示词稳定性 = 缓存命中率

DeepSeek / OpenAI 都按**前缀**缓存 KV。前缀逐字节相同，这部分 token 按约 1/10 计费，首字延迟也低得多。

真实数据（这个仓库的开发会话，5974 次请求）：

```
缓存命中 token  1,312,704,508
未命中 token       12,796,764
整体命中率      99.03%

最近一次：prompt 431,673 → 命中 431,488 / 未命中 185
```

每次 43 万 token 的 prompt，只有 185 个是新的。做到这一点靠三件事：

| 做法 | 在哪 |
|---|---|
| 时间戳塞在**用户消息末尾**，不动前缀 | 桌宠 `_stamp()` |
| 工具 schema 顺序固定（注册顺序，不用 set 遍历） | `Tools` |
| 别往历史中间插消息 | — |

反过来，下面这些会直接把命中率打到 0：每轮改 system prompt、工具顺序随机、
往历史中间插消息、每次压缩都重建前缀。

---

## 四、上下文：什么时候撑爆，怎么管

### 4.1 先看数据

一份 537 条消息的真实会话（1,050,104 字符 ≈ 366,714 tokens）拆开：

```
content              418,508   39%
reasoning_content    355,041   33%   ← 历史思考内容
tool_calls           276,555   26%
```

**1/3 是历史里的 `reasoning_content`。** 模型不会去读自己上一轮的思考，清掉它几乎无损，
而且零成本、零延迟。这比任何摘要策略都划算，应该第一个做。

### 4.2 三个挂载点

| 想在哪干预 | 挂在哪 | 适合 |
|---|---|---|
| 每次请求 LLM 之前 | `add_before_llm_call_handler()`（支持 async） | 压缩、裁剪、注入消息 |
| 每次添加消息之后 | 覆写 `limit_messages()` | 滚动窗口，硬兜底 |
| 整体替换 | `agent.set_context_manager(cm)` | 换一套完全不同的策略 |

### 4.3 滚动窗口（最省事的兜底）

```python
from tina import ContextManager

class RollingWindowCM(ContextManager):
    MAX = 100_000

    def limit_messages(self) -> None:
        super().limit_messages()
        total = sum(m.chars() for m in self.messages)
        i = 1                                   # 0 是 system，不动
        while total > self.MAX and i < len(self.messages):
            total -= self.messages[i].chars()
            self.messages.pop(i)                # 整个 ToolCalls 一起走
```

`m.chars()` 已经把 `content`（含多模态块列表）、`reasoning_content`、`tool_calls` 的 JSON
都算进去了。手写 `len(str(m.get("content")))` 在两个方向上都会错：

| 场景 | 手写的结果 |
|---|---|
| `content` 是块列表（带图） | 把 base64 算进去，膨胀几十倍 |
| 有 `tool_calls` 的历史 | 漏掉参数 JSON，少算 1/3 |

### 4.4 到阈值就压缩

桌宠的做法（`app/core/tina_agent.py`）：

```python
async def _maybe_compress(self) -> None:
    window = 1_048_576
    threshold = 0.7
    used = self._last_prompt_tokens          # 来自 on_usage，真实 token
    if used < window * threshold:
        return

    archived = self._archive_session(used)   # 1. 旧上下文先存 JSON，别丢
    summary = await self._ask_for_summary()  # 2. 让她自己写摘要（这一轮她还看得到完整历史）
    if not summary:
        return                               # 3. 没产出摘要就保留原样，别硬清
    self._reset_context(summary)             # 4. 清空历史，摘要注入 system
```

三个关键点：

- **用真实 `prompt_tokens`，不用字符数估算**。挂在 `add_on_usage_handler` 上拿。
- **压缩指令本身走一次正常的 `predict`**，所以她能看到完整历史。
- **摘要失败就放弃**，不要清空——清空又没摘要等于把记忆删了。

### 4.5 编排历史

调试或做 few-shot 时，直接拿对象编：

```python
from tina.context import SystemMessage, UserMessage, AssistantMessage, ToolCalls

cm.set_messages([
    SystemMessage("你是助手"),
    UserMessage("读这两个文件"),
    ToolCalls(
        calls=[call_a, call_b],
        results={call_a["id"]: "A 的内容"},
    ),
])
```

`call_b` 没有结果，序列化时自动补一条「该次工具调用被中断」——上下文永远合法。

---

## 五、事件：在推理过程中插一脚

11 个钩子，常用的就 4 个：

| 钩子 | 什么时候触发 | 典型用途 |
|---|---|---|
| `before_llm_call` | 每次请求 LLM 前（**支持 async**） | 压缩、注入排队消息 |
| `on_stream_chunk` | 每收到一个流式块 | 转发到 UI / 飞书、统计 |
| `before_tool_call` | 每个工具执行前 | 参数校验、改参数、拦截 |
| `on_tool_confirmation` | 需要用户确认的工具 | 弹窗 |
| `on_turn_end` | 一轮结束 | 存盘、记账、状态复位 |

桌宠实际挂的：

```python
self.agent.events.add_handler("on_usage", self._on_usage)
self.agent.add_on_stream_chunk_handler(self._on_stream_chunk)
self.agent.add_on_turn_end_handler(self._on_turn_end)
self.agent.add_before_tool_call_handler(self._on_before_tool_call)
self.agent.add_before_tool_calls_handler(self._on_before_tool_calls)
self.agent.add_before_user_instruction_handler(self._on_before_user_instruction)
self.agent.add_before_llm_call_handler(self._on_before_llm_call)
self.agent.add_on_tool_confirmation_handler(self._on_tool_confirmation)
```

压缩就挂在 `before_llm_call` 上，不用碰 runtime：

```python
async def _on_before_llm_call(self) -> None:
    await self._maybe_compress()
    self._drain_pending_messages()
```

> 反例：HUTBFight 曾经继承 `ToolCallingMutilemodalAgentRuntime` 覆写 `arun_prediction_stream`
> 来插压缩。代价是运行时的实现一改就得跟着改，而且压缩和推理循环揉在一个方法里没法单测。
> 后来改成事件 + 外层包一层，见 `docs/HUTBFight多Agent团队.md`。

---

## 六、Code Agent：完整组装

`tinacode` 的 `build_agent()`，全部代码就这几行：

```python
from tina import MultimodalAgent
from tina.llm import BaseMultimodalAPI
from tina.utils.coding_context import CodingContextManager
from tina.utils.coding_tools import CodingTools
from tina.utils.deepseek import enable_deepseek_reasoning_tools

def build_agent(root: str, env_path: str) -> MultimodalAgent:
    tools = CodingTools(root=root).get_tools()
    llm = BaseMultimodalAPI(env_path=env_path)
    agent = MultimodalAgent(llm=llm, tools=tools, name="tinacode")

    agent.set_context_manager(CodingContextManager(root=root, tools=tools))

    if is_deepseek(llm):
        enable_deepseek_reasoning_tools(agent)
    return agent
```

### 六个关键决策

**① 工作区固定在 `cwd`**

```python
CodingTools(root=os.getcwd())
```

所有 `code_*` 工具的相对路径都以它为准，越界操作会走确认回调。

**② `code_bash` 免确认，靠提示词兜**

```python
_bash = self.coding_tools.tools.get_tool_by_original("bash")
_bash.require_confirmation = False
_bash.timeout = 30
```

免确认是因为「每条命令都弹窗」会让人放弃用它。代价是提示词里必须写清楚
「不许跑 `del /s` / `rm -rf` / `shutdown`」。

**③ 超时 120 秒**

常驻进程里一条 `ping -t` 或等待输入的命令就能把 agent 卡死。executor 层和工具内部都是 120 秒，
超时后子进程被杀，agent 立刻恢复。

（原来是 30 秒，跑训练、装包、批量评测这类命令频繁被切断，调到 120 秒；
需要更长的命令仍然显式传 `timeout=`。）

**④ `CodingContextManager` 必须在构造之后设置**

```python
agent = MultimodalAgent(...)                    # 这一步已经处理过 system 消息
agent.set_context_manager(CodingContextManager(...))   # 再换，项目上下文才生效
```

**⑤ DeepSeek 要回传 `reasoning_content`**

```python
if is_deepseek(llm):
    enable_deepseek_reasoning_tools(agent)
```

不回传的话，多轮之后请求会 400：

```
The `reasoning_content` in the thinking mode must be passed back to the API.
```

这是 DeepSeek 专有的，别给别的后端加这个字段。

**⑥ 会话按目录隔离**

```
<cwd>/.tina/chat_sessions/
```

换个目录就是另一份历史。配置查找顺序：`<cwd>/tina.env` → `<cwd>/.env` → `~/.tina/tina.env`。

### 踩过的坑

| 现象 | 原因 | 修法 |
|---|---|---|
| 之后每次请求都 400 | 打断时留下孤儿 `tool_calls` | 已由 `ToolCalls` 结构解决（缺结果自动补占位） |
| `pythonw` 下整个对话崩 | `logger.error` 写 `sys.stdout`（是 `None`） | 已修：executor 的流代理会跳过 `None` |
| 工具报「超时 60 秒」但其实立刻失败 | 线程被 `BaseException` 打死，误报超时 | 已修：区分「线程还活着=真超时」和「线程死了=被中断」 |
| `top_k` 传了不生效 | 非流式路径漏传 | 已修 |

---

## 七、业界复杂 agent 的「脚手架」层

真正难写的东西不在 `Agent` 里，在这几层：项目规则文件、skill 发现、工具热更新。
Claude Code / Cursor / Cline / Aider 都在做这些，但**做法各不相同**。

tina 一层都不内建。下面先看业界怎么做、在 tina 里怎么自己搭，最后说为什么不做。

### 7.1 项目规则文件（AGENTS.md）

业界同一样东西有四五种约定：

| 产品 | 文件名 | 读取范围 |
|---|---|---|
| OpenAI Codex | `AGENTS.md` | 当前目录 + 递归子目录 |
| Claude Code | `CLAUDE.md` | 当前目录 + 向上到 git root |
| Cursor | `.cursorrules` | 单文件 |
| Cline | `.clinerules` | 单文件或目录 |
| Aider | `CONVENTIONS.md` | 单文件 |

tina 里已经有一个实现，在 `tina/utils/coding_context.py`：

```python
from tina.utils.coding_context import CodingContextManager

cm = CodingContextManager(root=os.getcwd())
# 依次读 AGENTS.md / .tinacode.md / .tina.md（只读 root，不向上递归）
```

它注入的 system 消息长这样：

````
你是…（默认编码助手提示）

# 项目上下文
- 工作目录: D:\development\projects\tina
- 操作系统: Windows

## 项目约定（AGENTS.md）
（你写的项目规则）

## 项目结构（部分）
```
tina/
  agent/
  context/
  ...
```
````

可调参数：

```python
CodingContextManager(
    root=".",
    convention_files=("AGENTS.md", ".tinacode.md", ".tina.md"),
    include_tree=True,
    tree_max_depth=2,      # 目录树深度
    tree_max_lines=200,    # 目录树行数上限
)
```

这份实现放在 `tina.utils` 而不是核心——它解决的是「tinacode 这个产品怎么读项目规则」，
换个产品可能想要完全不同的约定。

### 7.2 Skill 发现与渐进式加载

Claude Code 的 skills 是这么组织的：

```
.claude/skills/
  pdf/
    SKILL.md          # frontmatter: name / description
    scripts/
    reference.md
```

关键是**渐进式加载**：system prompt 里只放 `name + description`（几十字），
模型判断需要时再读 `SKILL.md` 全文和附属文件。几百个 skill 也只占几百 token。

tina 没有内建。用现成的三样东西能搭出来，约 30 行：

```python
from pathlib import Path
from tina import Tools

SKILLS_DIR = Path("skills")


def parse_frontmatter(text: str) -> tuple[str, str]:
    """从 SKILL.md 头部的 --- ... --- 里取 name / description"""
    if not text.startswith("---"):
        return "", ""
    head = text.split("---", 2)[1]
    data = dict(
        line.split(":", 1) for line in head.strip().splitlines() if ":" in line
    )
    return data.get("name", "").strip(), data.get("description", "").strip()


def build_skill_index() -> str:
    """只读 frontmatter，拼成索引放进 system prompt"""
    lines = ["# 可用技能", "需要时用 read_skill 读完整说明："]
    for md in sorted(SKILLS_DIR.glob("*/SKILL.md")):
        name, desc = parse_frontmatter(md.read_text(encoding="utf-8"))
        if name:
            lines.append(f"- {name}: {desc}")
    return "\n".join(lines)


skills_tools = Tools(name="skill")


@skills_tools.register()
def read_skill(name: str) -> str:
    """读取技能的完整说明和用法

    Args:
        name (str): 技能名，见系统提示里的「可用技能」
    Returns:
        str: 技能全文；不存在时返回错误说明
    """
    path = SKILLS_DIR / name / "SKILL.md"
    if not path.exists():
        return f"没有这个技能：{name}"
    return path.read_text(encoding="utf-8")


agent = Agent(llm=llm, tools=[base_tools, skills_tools])
agent.context_manager.set_system_message(
    build_skill_index() + "\n\n" + my_prompt
)
```

一次对话里的实际开销：索引 20 个技能 ≈ 400 token，只读了 1 个技能 ≈ 800 token。
全量塞进去是 20 × 800 = 16,000 token。

> 这套模式的前提是**模型愿意先读再干**。提示词里要写一句「遇到不熟悉的领域先 read_skill」，
> 否则它会凭自己猜。

> `Agent(tools=...)` 收的是 **`Tools` 对象或它们的列表**。
> `Tools.get_tools()` 返回的是 schema（`list[dict]`），那是喂给 LLM 的，
> 传给 Agent 会报 `ToolsAddError`。

### 7.3 工具热更新

改一个工具文件，不用重启 agent，下次调用就生效。桌宠的实现（`app/tools_loader.py`，209 行）：

约定是每个 `tools/xxx.py` 提供一个 `build_tools()`：

```python
# tools/weather.py
from tina import Tools

def build_tools():
    tools = Tools(name="weather")

    @tools.register()
    def get_weather(city: str) -> str:
        """查天气

        Args:
            city (str): 城市名
        """
        return f"{city} 晴"

    return tools
```

加载器每 2 秒扫一次 mtime：

```python
class UserToolsLoader:
    def scan_once(self) -> None:
        current = {p.name: p.stat().st_mtime
                   for p in self.tools_dir.glob("*.py")
                   if not p.name.startswith("_")}

        added   = set(current) - set(self._mtimes)
        removed = set(self._mtimes) - set(current)
        changed = {n for n in set(current) & set(self._mtimes)
                   if current[n] != self._mtimes[n]}

        if not (added or removed or changed):
            return

        for name in removed:
            self._unload(name)                     # 删文件 → 工具消失
        for name in sorted(added | changed):
            self._unload(name)                     # 改了就先摘掉旧的
            self._load(name, self.tools_dir / name)
```

`_load()` 里四道防线，坏文件不会拖垮主程序：

```python
try:
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
except Exception as e:
    logger.error("导入失败: %s", e)          # 1. 用户代码写错
    return

builder = getattr(module, "build_tools", None)
if not callable(builder):
    logger.warning("没有 build_tools()")     # 2. 约定没遵守
    return

try:
    result = builder()
except Exception as e:
    logger.error("build_tools() 抛错: %s", e) # 3. 构造时抛错
    return

try:
    self.agent.tools.add_tools(bundles)
except Exception as e:
    logger.error("挂载失败: %s", e)          # 4. 工具名冲突
    return
```

卸载的时候踩过一个坑：

```python
# 这样写没用：
#   agent.tools = agent.tools - bundle
# tina 的 Tools.__sub__ 会先把整个 self 当成一个子包塞进新对象里，
# 于是 bundle 不在 _sub_bundles 里，减法找不到它，移除静默失效。
# 直接操作子包列表才行：
self.agent.tools._sub_bundles.remove(bundle)
```

还有一个前置条件：**`add_tools()` 的目标包必须已命名**。

```python
Agent(llm=llm, tools=[])          # tina 会建一个 Tools(name="_self")，能用 add_tools
Agent(llm=llm, tools=Tools())     # 未命名 → 之后 add_tools 报 ToolsNotNamed
```

报错原文：

```
ToolsNotNamed: Tools not named. Please name your Tools instance.
工具包没有命名，这会导致无法识别工具归属，删除失效，请在分发你的工具包时指定name参数。
```

### 7.4 为什么 tina 一层都不做

判据只有一条：**这件事有唯一正确答案吗？**

| 事情 | 业界有共识吗 | 归谁 |
|---|---|---|
| `tool_calls` 后面必须跟齐 `tool` 消息 | 有，协议规定 | 核心（tina 做了） |
| 项目规则文件叫什么、读几层 | 没有，五家五种 | 应用层 |
| skill 存哪、怎么发现、加载时机 | 没有，Claude Code / MCP / plugins 各不相同 | 应用层 |
| 工具热更新怎么触发、正在跑的调用怎么办 | 没有，轮询 / 监听 / 手动命令都有 | 应用层 |
| 上下文裁多长 | 没有，1M 窗口和 8k 本地模型差两个数量级 | 应用层 |

拿 AGENTS.md 具体说：只读当前目录，还是向上递归到 git root？多个文件冲突时谁优先？
超长要不要截断、截多少？这三个问题没有标准答案，写进框架就是替所有人做决定。
Claude Code 选择「向上递归」，Cursor 选择「单文件」，都对。

所以 tina 提供的是三样**零件**：

```python
agent.context_manager.set_system_message(...)   # 能改 system 消息
agent.add_before_llm_call_handler(...)          # 每轮请求前能插一脚
agent.tools.add_tools(...)                      # 能往工具集里加东西
```

规则文件怎么读、skill 怎么找、工具怎么热更，用这三样自己拼。桌宠的 `tools_loader.py`
就是拿 `add_tools` 拼出来的；`CodingContextManager` 就是拿 `set_system_message` 拼出来的。

**tina 自己也在用这套零件**：`CodingContextManager` 放在 `tina/utils/`（上游辅助），
不在 `tina/context/`（核心）。它读三个文件名的选择，是 tinacode 这个产品的选择。

---

## 八、多 Agent

最小可跑版本，64 行：

```python
from tina import Agent
from tina.llm import BaseAPI
from tina.mcp import MCPClient
from tina.utils.multi_agent import MultiAgentEnvironment, MultiAgentWeb

def build_playwright_mcp() -> MCPClient:
    mcp = MCPClient()
    mcp.add_server(server_id="playwright", type="stdio", command="npx",
                   args=["-y", "@playwright/mcp@latest"])
    return mcp

def build_agent(name, llm, browser_mcp):
    return Agent(
        llm=llm, name=name,
        mcp=browser_mcp if name == "大肥鱼1" else None,
        system_prompt=f"你是{name}。你可以用 send_message 工具与其他 Agent 交流"
                      "（不指定 recipient 就是广播）。",
    )

def main():
    llm = BaseAPI()
    browser_mcp = build_playwright_mcp()
    env = MultiAgentEnvironment(name="大肥鱼池塘")
    for name in ["大肥鱼1", "大肥鱼2", "大肥鱼3"]:
        env.add_agent(build_agent(name, llm, browser_mcp))
    MultiAgentWeb(env, port=7077).run()      # 浏览器打开 127.0.0.1:7077
```

`MultiAgentEnvironment` 提供的东西：

- 每个 Agent 一个收信队列（`AgentWorker` 那个模式的完整版）
- 消息总线 + 历史
- `before_llm_call` 里自动把排队的消息注入上下文（工具跑完、下一轮 LLM 之前）
- `on_turn_end` 触发的失败分类、后端致命错误全队暂停

HUTBFight 在这之上加了：星型拓扑（策划总负责）、提示词外置、`TeamStore` 存档、
滚动窗口兜底、双向 HTTP 直连 Unity 编辑器。这些都在应用层，核心没动。

---

## 九、上线前检查清单

- [ ] **提示词**：身份、规则、工具清单、危险工具约束，四段齐了吗
- [ ] **工具**：每个工具的 `description` 写了「什么时候该用它」吗
- [ ] **工具数量**：超过 20 个了吗？能不能按角色拆开
- [ ] **上下文**：有没有兜底（`limit_messages` 或 `before_llm_call` 压缩）
- [ ] **缓存**：system prompt 和工具顺序每轮都稳定吗
- [ ] **打断**：用户按 Esc / Ctrl+C 之后，上下文还合法吗（跑一次 `check_pairs()`）
- [ ] **异常**：工具抛异常时模型能看到原因吗
- [ ] **落盘**：会话存哪、重启怎么恢复
- [ ] **危险操作**：免确认的工具，提示词里写清红线了吗
- [ ] **成本**：看一眼 `on_usage` 的 `prompt_tokens` 和缓存命中率

---

## 附：三个项目的对照

| | 桌宠 | tinacode | HUTBFight |
|---|---|---|---|
| 规模 | 9,161 行 | 113 行（入口） | 1,402 行 |
| 形态 | PyQt 常驻 GUI | 终端 TUI | Web 控制台 + Unity 桥 |
| Agent 数 | 1 | 1 | 7 |
| 工具数 | 58（33 自建 + 25 MCP） | 8（`CodingTools`） | 每角色不同 |
| 上下文 | 到 70% 自我压缩 + 归档 + 向量召回 | 不裁剪 | 滚动窗口 + 到阈值压缩 |
| 提示词 | 外置 `.j2.md` | `CodingContextManager` 自动注入 | 外置 `.md` + 占位符 |
| 循环 | 自建 `asyncio.Queue` | TUI 驱动 | `MultiAgentEnvironment` |

三个项目共用的骨架：

```
Agent 内核（不继承、不打补丁）
  + 外层包一个类管队列 / 状态 / 落盘 / 打断
  + 业务逻辑全挂在事件上
  + 工具写成独立 Tools 包
```
