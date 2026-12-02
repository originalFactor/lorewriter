# lorewriter

一个按章节顺序调用 LLM 的小说设定整理工具。模型从两个空的 JSON 文件开始，通过 function tools 读取、创建、更新、删除世界书和角色卡条目；每章结束后状态已经落盘，进程中断可以直接保留已完成章节。

## 选择的技术

- Python 3.11+
- Poetry：环境和依赖管理
- OpenAI Python SDK：使用 Chat Completions 的流式输出和 tool calling；`OPENAI_BASE_URL` 可接入兼容 OpenAI API 的服务
- JSON：人类可读、无额外数据库服务，适合世界书/角色卡的增量审阅

## 安装

```bash
poetry env use python
poetry install --extras tui
```

运行时按职责拆为 `core`、`tui`、`web`、`acp`：基础安装提供 SDK 和核心逻辑；`core` extra 额外安装 OpenAI 客户端。按需安装对应界面或协议适配器：

```bash
pip install "lorewriter[core]"
pip install "lorewriter[tui]"
pip install "lorewriter[web]"
pip install "lorewriter[acp]"
```

提供自定义 `ChatClient` 时，只使用 SDK 无需安装 extra。

Windows PowerShell 示例：

```powershell
$env:OPENAI_API_KEY = "your-key"
poetry run lorewriter .\novel.txt --output-dir .\lore-output --model gpt-4o-mini
```

默认监控器使用 Textual TUI：同一章节的连续请求只显示新增上下文，不重复打印整段小说 prompt；面板显示章节进度、模型流式输出、工具调用和重试等待。按 `q` 或 `Esc` 退出，处理进度会自动保存。


### Python SDK

LoreWriter 也可以作为 Python SDK 嵌入其他程序。整理接口是异步的，会复用 `output_dir/progress.json` 自动续跑；可传入自定义异步 `ChatClient`，因此不必依赖 OpenAI 客户端：

```python
from lorewriter import LoreWriter

writer = LoreWriter("lore-output", api_key="your-key", model="gpt-4o-mini")
state = await writer.process_file("novel.txt")
print(len(state.worldbook), len(state.characters))

# 聊天会将每个成功回合保存到 lore-output/chat-history/<session_id>.json
chat = writer.open_chat()
answer = await chat.reply("从雾港开始续写", mode="continuation", load_mode="lazy")
print(chat.id, answer)
await writer.close()
```

`process_novel(text)` 接受内存中的全文，`process_file(path)` 接受文件；`roleplay_character` 与 `rewrite` 不能同时设置。`open_chat(session_id)` 恢复已有会话，`writer.chat(...)` 可直接发送单个回合并返回 `ChatResult(response, session_id)`。`LoreWriter` 也接受实现 `complete(messages, tools, on_text)` 的异步自定义客户端，便于接入其他模型网关或测试。

### Web UI

安装 `lorewriter[web]` 使用浏览器界面。整理命令和聊天命令均支持 `--web`；服务地址会显示在终端中（默认 `http://127.0.0.1:8765`）。不加 `--web` 时，整理命令使用 TUI。

```bash
# 在浏览器中上传 TXT、预览章节并启动整理
poetry run lorewriter --web

# 预填小说路径和输出目录；也可在网页中更改
poetry run lorewriter novel.txt --web --output-dir lore-output

# 默认打开世界书聊天页
poetry run lorewriter-chat --web --lore-dir lore-output --load-mode lazy

# 端口被占用时
poetry run lorewriter --web --port 8766
```

- **整理小说**：上传本地 TXT 或填写服务端小说路径，选择编码并预览章节；支持续写、同人全局设定、指定人物角色扮演三种整理目标，以及自定义指令、工具轮数和重试配置。运行时查看章节进度、模型流式输出、工具调用与重试；可停止任务，已保存的设定和 checkpoint 保留在输出目录。
- **继续整理**：重新选择同一文件并使用相同输出目录与配置，复用既有 `progress.json`。原文件字节与 checkpoint 配置沿用 CLI 规则，可与命令行继续处理；配置不匹配会报错，不会清空原有资料。网页刷新或关闭不会停止后台整理，服务进程退出则需重新启动任务。
- **资料库 `/library`**：独立页面，只读浏览、搜索世界书与角色卡，下载 JSON；不再附在整理或聊天页面下方。整理结果可通过资料库直接用于聊天。路径均指运行服务的电脑，相对路径基于启动命令时的工作目录。
- **聊天室 `/chat`**：左侧会话列表可新建或恢复对话，中间显示消息气泡，底部输入并发送；移动端会话列表通过顶部菜单打开。载入资料后，在“对话设置”中选择续写、同人或 Cosplay、昵称与 full/lazy 载入方式，也可配置模型连接。支持流式回复、停止生成；Cosplay 仅允许选择可扮演角色，聊天不会修改源世界书或角色卡。成功回合另存于资料目录的 `chat-history/`，刷新或重启服务后可点击历史会话恢复；也可用 `lorewriter-chat --web --resume [ID]` 恢复指定或最近一次对话。保存失败会单独提示，不丢弃已收到的回复。
- **模型配置**：网页可填写模型、Base URL 和 API key，也可沿用命令行参数／环境变量。聊天中修改模型连接会在下一条消息生效，无需重新载入资料或新建对话，已有上下文和历史会保留；生成期间不可修改。启动页面、预览章节和浏览资料不需要 API key，调用模型时才需要。网页不会将 API key 写入浏览器持久存储，也不会返回服务端预设 key。

服务仅监听本机回环地址，不提供远程访问或用户认证；请勿通过反向代理将其公开。它可按你填写的本地路径读写文件。终端按 `Ctrl+C` 关闭服务；不要同时用 CLI、其他服务进程或编辑器修改正在整理的同一输出目录。

### 世界书聊天

独立的 `lorewriter-chat` TUI 可加载 `worldbook.json` 和 `characters.json`，并在界面中切换续写、同人或 Cosplay。Cosplay 模式仅可选择 `isRoleplayable=true` 的角色卡；描写不足的角色仍作为续写、同人和互动背景资料保留。聊天使用当前会话上下文，不会修改源世界书或角色卡。

```bash
poetry run lorewriter-chat --lore-dir lore-output
```

也可像生成工具一样通过 `--model`、`--base-url`、`--api-key` 配置模型服务；API key 默认读取 `OPENAI_API_KEY`。

聊天历史按资料目录保存在 `lore-output/chat-history/<会话ID>.json`，每轮回复成功后自动原子保存。保存内容包括对话消息、Lazy 的只读工具调用与结果，以及最近成功回合使用的模式、角色卡、昵称和载入方式；不会保存 API key。历史包含聊天正文和查询到的设定，请按本地私人文件保管。

```bash
# 列出会话 ID、更新时间、模式和首条消息摘要；无需 API key
poetry run lorewriter-chat --lore-dir lore-output --list-chats

# 恢复最近更新的会话
poetry run lorewriter-chat --lore-dir lore-output --resume

# 恢复指定会话，继续使用同一个会话 ID 保存
poetry run lorewriter-chat --lore-dir lore-output --resume <会话ID>
```

不加 `--resume` 时新建独立会话；TUI 中 `Ctrl+L` 也会新建会话，不删除旧记录。恢复时重新读取该资料目录的世界书和角色卡，并显示历史对话；若保存的 Cosplay 角色已删除或不再可扮演，会明确报错而不会换成其他角色。`--load-mode` 显式指定时可覆盖恢复的载入方式，其余设置可进入界面后调整。

只有成功完成的模型回合会进入历史；请求失败或 `Ctrl+C` 中断生成不会保存半截回复或未完成的工具链，未发送消息和空会话不落盘。保存失败会提示错误并保留内存中的完整对话；修复目录写权限后继续聊天或按 `Ctrl+L` 可重新保存，在成功保存前不要退出。

TUI 和 Web UI 中的昵称会作为用户身份传入模型。昵称与已加载角色卡名称去除首尾空白后精确匹配；匹配后以该卡作为用户身份与关系背景，不要求用户角色卡的 `isRoleplayable` 为 `true`。未匹配时仅作为用户称呼，不会假定用户是某个原作角色；空昵称按“读者”处理。

载入方式可用 `--load-mode full|lazy` 设置，也可在 TUI 或 Web UI 中切换：

```bash
poetry run lorewriter-chat --lore-dir lore-output --load-mode lazy
```

聊天上下文默认在 API 最近一次返回的 `total_tokens` 达到 32,000 后，于下一条消息前累计摘要，并保留最近 8 个完整用户回合（相关工具请求与结果一并保留）。没有 usage 时不会估算；阈值为 `0` 可禁用自动摘要，保留轮数为 `0` 可不保留未摘要尾部。摘要会额外调用一次模型；如果该请求失败，已有完整聊天历史不会被删除。完整消息始终保存在本机记录中，旧版本仍可从原始完整对话记录恢复。

```bash
# 覆盖默认摘要阈值和保留轮数；不传时新会话使用默认值，恢复会话沿用已保存配置
poetry run lorewriter-chat --lore-dir lore-output --summary-token-threshold 32000 --summary-keep-turns 8
```

Web UI 在“对话设置”中提供相同选项。CLI 可用 `--summary-token-threshold 0` 关闭自动摘要；`--summary-keep-turns 0` 允许摘要涵盖所有完整对话轮次。

- `full`（默认）：每次请求提供全部世界书和角色卡正文。
- `lazy`：初始上下文只提供世界观总览，以及世界书和角色卡的 `id`、名称、`summary` 简介、`isRoleplayable` 和 tags；额外预加载匹配用户身份的完整角色卡，Cosplay 还提供当前 AI 扮演角色的完整角色卡，同一卡片只提供一次，其余角色仍只有目录。名称或 tag 为 `世界观总览` 的世界书条目会作为总览提供；没有此类条目时明确标记缺失，不会自动编造总览。
- Lazy 的系统提示词要求回答前先查询相关条目；模型通过只读 `read_lore(kind, entry_id)` 获取完整内容，可连续或并行查询，结果保留在当前会话供后续复用。每条用户消息最多进行 8 轮查询，随后仅允许文本回复；不会向聊天模型暴露创建、修改或删除工具。模型服务需支持 tool calling。
- 两种方式都将资料格式化为分节文本：条目分别显示名称、ID、简介、可扮演标记、标签和正文，附加信息按层级列出；Lazy 查询返回相同格式，不直接向模型塞入 JSON。源 JSON 仍在启动时从本地读取，聊天不会改写文件；tool call 的参数协议保持 JSON。

默认目标是为忠实续写整理全书连续性资料。指定角色可切换到 role-play 导向；该模式仍处理小说的每一章完整原文，不做抽样或相关段落筛选，只把角色卡和相关世界书的取舍重点放在指定人物及其互动上：

```bash
poetry run lorewriter novel.txt --roleplay "林默" --output-dir lore-roleplay
```

`--roleplay` 的人物名会计入 checkpoint 配置；不同目标请使用各自的输出目录，或重新开始对应运行。

同人写作可使用 `--rewrite`：这是全局版的续写 + role-play 模式，世界书按百科全书方式整理原作设定和剧情脉络，角色卡覆盖所有重要角色，归纳各自的性格、动机、言行风格、阶段变化及彼此关系演变；仍会顺序完整阅读每一章，并只记录原文有依据的信息。它与面向单一人物的 `--roleplay` 互斥。

```bash
poetry run lorewriter novel.txt --rewrite --output-dir lore-rewrite
```

`--rewrite` 会计入 checkpoint 配置；请为不同模式使用不同输出目录，或重新开始对应运行。

进度保存在 `lore-output/progress.json`，其中包括累计剧情摘要和逐章摘要。再次使用相同小说、模型、指令和目标（续写、相同的 role-play 人物或 rewrite）启动时，会跳过已完成章节，并从未完成章节最近一次工具调用后的对话状态继续；如果章节提取已完成但摘要尚未保存，恢复时只重试摘要，不会重新执行该章提取。

```bash
poetry run lorewriter novel.txt --retries 5 --retry-base-delay 1 --retry-max-delay 30
```

重试仅覆盖限流、连接、超时和服务端错误；延迟按指数增长并受上限约束。checkpoint 校验小说内容、编码、模型、API base URL、指令、章节轮数及目标模式（若指定 role-play 人物或 `--rewrite`）。若校验不匹配，请使用新的 `--output-dir`，避免将不同运行混在一起；既有世界书和角色卡不会因不匹配而清除。

不调用模型、只检查章节识别结果：

```bash
poetry run lorewriter novel.txt --dry-run
```

## 工作方式

1. `splitter.py` 识别中文 `第 N 章`、英文 `Chapter N` 和常见数字标题；没有标题时整本 TXT 作为一章。
2. 全书每章原文都会按顺序完整处理，不按人物相关度筛选或抽样。每章的设定整理请求包含本章原文、用户指令、本章开始时的完整状态快照，以及截至上一章的累计剧情摘要。默认提示词面向续写，强调全书因果、时间线、人物经历与当前状态、未解冲突；`--roleplay <character>` 聚焦中心人物及互动；`--rewrite` 则兼顾续写和角色扮演，整理百科式全局设定以及所有重要角色的性格、言行和关系网络。
3. 模型可以调用 `read_lore`、`create_lore_entry`、`update_lore_entry`、`delete_lore_entry`。工具调用完成后，模型继续请求并给出简短处理结果；随后额外调用一次模型，结合本章原文和旧摘要生成新的累计摘要，供下一章使用。此步骤每章增加一次模型请求。
4. `worldbook.json`、`characters.json` 和进度 checkpoint 使用临时文件 + 原子替换写入，避免中断留下半个 JSON。

输出目录结构：

```text
lore-output/
├── characters.json
├── worldbook.json
└── progress.json
```

条目字段为 `id`、`name`、`summary`、`content`、`isRoleplayable`、`tags`、`metadata`、`updated_at`。`summary` 是用于目录浏览和检索的一两句简介，`content` 保留详细资料。角色卡按一人一卡维护，关系写入各自的 `content`，不建立关系卡或多人合集，名称不附章节、状态等括注。只有原文描写足以支持稳定扮演时 `isRoleplayable` 才为 `true`；仅被提及或描写不足的角色及世界书条目为 `false`，后续可按新证据更新。`metadata` 预留给后续人工或其他导入器；当前模型工具不直接修改它。

创建条目的工具要求提供 `summary` 和布尔值 `isRoleplayable`，更新工具支持单独修改这两个字段。旧 JSON 缺少这些字段时按 `summary=""`、`isRoleplayable=false` 读取，不会自动改写源文件、补造简介或判定为可扮演；需要补充简介并依据原文评估可扮演性。已有关系卡、多人合集和带括注名称也不会自动迁移，新规则约束后续生成与维护。

## 自定义指令

```bash
poetry run lorewriter novel.txt \
  --instruction "重点记录魔法体系、组织关系和角色动机；只记录原文明确事实。"
```

命令行整理没有用户交互循环：命令启动后自动处理所有章节；监控输出只是观察面板，不会暂停等待输入。Web UI 的整理任务同样自动顺序执行，可通过页面停止。

## Messenger ACP 集成

按需安装 `poetry install --extras tui`、`poetry install --extras web` 或 `poetry install --extras acp`；也可使用上方对应的 pip extras。运行 `poetry run lorewriter-acp`，或在该环境执行 `python -m lorewriter.acp`。这是 ACP v1 stdio 进程，不是 HTTP 服务；stdout 仅输出 JSON-RPC。模型通过 `OPENAI_API_KEY`、可选的 `OPENAI_BASE_URL` 和 `LOREWRITER_MODEL` 配置。Messenger 小说板块负责 ZIP/TXT 导入、阅读和资料保存，模型调用由外部 LoreWriter SDK 执行。

每个项目下的 `.lorewriter-messenger/<session-id>/` 保留独立设定、SDK 聊天历史和 ACP 状态。支持 `initialize`、`session/new`、`session/load`、`session/prompt`、`session/cancel`；重载不重发模型请求。首次请求通过 `LOREWRITER_UPLOAD_V1` 分块传输（单块最多 48 KiB，索引必须按序且不重复），`LOREWRITER_COMMIT_V1` 才启动整理或聊天；完整初始化上限 64 MiB。单条 ACP 输入上限 192,000 字节，单次输出上限 1 MiB。导入的 progress 仅保留为资料，不能授权跳过 SDK 的章节检查。

整理支持 continuation、fanfic 和 cosplay（必须选择 `isRoleplayable=true` 的角色）；聊天同样支持这些模式及 full/lazy 上下文、昵称、补充指令和导入的 SDK 历史。整理结果以 `lorewriter-output` 数据块输出，由 Messenger 的“保存设定”写回书架。失败和中断不自动重试；状态不明的会话保持阻断，需检查旧工作区并显式新建会话。文件锁避免两个进程同时操作同一会话，但不能替代操作系统对执行环境和同用户进程的隔离。
