# peteralbus_nonebot

这是一个基于 NoneBot 2 和 OneBot V11 的私人 QQ 机器人项目。`multi_llm_chat` 插件负责群聊上下文、模型路由、工具调用、动态群记忆和回复去重。

## 安装与启动

项目要求 Python 3.9 或更高版本。

macOS 部署使用 Miniconda 的 Python 3.12 环境和 `start-macos.sh`。从安装依赖、迁移资源到配置 NapCat、设置登录自启，按 [macOS 部署文档](docs/deploy-macos.md) 操作。`requirements-macos.lock` 固定了该环境的运行和测试依赖。

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e .
cp .env.example .env
nb run
```

启动前填写 `.env` 中的群白名单、当前模型对应的 API Key、OneBot 连接配置，以及 `PETERALBUS_WIFE_RES`、`PETERALBUS_WIFE_JM_WORK_DIR`、`WHATPIC_RES_PATH` 三个资源/工作目录。模型与提供商映射位于 `my-bot/plugins/multi_llm_chat/model_routes.json`。

使用火山方舟时，填写 `LLM_CHAT_ARK_API_KEY`，并将 `LLM_CHAT_MODEL` 设置为路由文件中已开通的方舟模型，例如 `doubao-seed-2-1-lite-260915`、`doubao-seed-2-1-turbo-260628`、`deepseek-v4-1-flash-261017` 或 `glm-5-3-flash-260828`。豆包和 DeepSeek 默认关闭深度思考；GLM 使用模型默认思考模式。

火山方舟 provider 配置 `"api": "responses"`，使用 `https://ark.cn-beijing.volces.com/api/v3/responses`。provider 将本地消息、图片、函数调用和工具结果转换为 Responses 格式，JSON 输出使用 `text.format`，工具后续请求完整回传上轮输出（包括思考内容和内置工具条目）。请求默认设置 `store: false`，上下文继续由本地管理。原始日志和 Token 用量统计同时兼容 Responses 和 Chat Completions；其他 provider 默认使用 Chat Completions。模型路由在启动时加载，修改后需要重启机器人。上述模型使用普通方舟 API 地址。

火山常规聊天默认提供 `web_search`，由模型按需搜索，每轮搜索最多 2 个关键词；需要在方舟侧开通联网内容插件。网页和文档链接由 `read_urls` 工具通过方舟 `/api/v3/tools/execute` 的 LinkReader 解析，一次最多 3 个公开 HTTP(S) 链接，复用当前路由的 Ark API Key 和代理设置。网页解析也需在方舟侧开通；正文过长时逐页截断并标记，失败页面返回明确错误。两项能力均不需要额外 AK/SK，日报和记忆维护请求不提供这些工具。参考[联网搜索](https://docs.volcengine.com/docs/ark/web-search?lang=zh)和[网页解析](https://docs.volcengine.com/docs/ark/webpage-parsing-plugin-guide?lang=zh)。

模型路由中的 `use_system_proxy` 可控制单个提供商是否使用操作系统代理；MiMo 和火山方舟配置为 `false`，直接连接其 API。其他提供商未设置时保持 HTTP 客户端默认行为。

`peteralbus_wife` 的路径支持绝对路径和 `~`，相对路径以该插件目录为基准。JM 的任务根目录由 `PETERALBUS_WIFE_JM_WORK_DIR` 指定，`config.json` 维护下载规则。图片资源需要事先准备；JM 工作目录会自动创建。

“今日老婆”由 NoneBot 读取资源图片，以 Base64 图片内容经 OneBot 发送，QQ/NapCat 无需访问图片资源目录。首次抽取和当日重复查询使用相同的传输方式。

JM PDF 上传使用 NapCat `upload_file_stream`：NoneBot 以 256 KiB 分块读取并传输 PDF，NapCat 合并至自身缓存，双方校验文件大小和 SHA-256 后，再调用 `upload_group_file` 上传该缓存路径。复用现有 OneBot 连接，无需新增端口或密钥，也无需 QQ 读取 JM 工作目录。要求 NapCat 支持文件流接口（v4.8.115+）。`PETERALBUS_WIFE_JM_UPLOAD_TIMEOUT` 覆盖缓存传输和群文件上传两个阶段；中断时重置当前流，已完成的远端缓存按上传超时加 60 秒自动过期，本地文件仍按原成功/失败策略清理。

`start.sh` 用于已有 Linux 环境；`start-macos.sh` 从 `.env.macos` 读取 Miniconda 路径，在指定 Conda 环境中前台启动，不启用自动重载。`.env.macos` 从 `.env.macos.example` 复制，具体配置与常驻管理见部署文档。

macOS 主机状态、NoneBot/NapCat 状态与重启可通过独立的本地管理 API 操作，接口定义和 SSH 隧道说明见[运维 API 文档](docs/ops-api.md)。

## 对话架构

每条 OneBot 群消息会以连续的 `user` 或 `assistant` 消息进入模型上下文。每条消息自己的事件 ID、发送者、用户 ID、发送时间、来源、提及对象、回复关系、引用能力和图片状态都紧邻该条消息正文，不存在需要按顺序与消息匹配的平行元数据数组。全局运行时上下文只保存当前群、本轮触发事件 ID、参与者、记忆、摘要和小P近期发言状态。

上下文由以下部分组成：

1. 小P稳定的人设、回答原则、自我认知和工具规则。
2. 本轮 `direct` 或 `passive` 参与规则。
3. 当前时间、当前群、本轮模式、触发事件 ID 和小P近期发言状态。
4. OneBot 群成员身份快照。
5. 有证据的群聊长期记忆。
6. 已压缩的短期滚动摘要。
7. 预算内连续的、上下文与正文自包含的近期消息。

近期消息达到数量或字符预算后，旧消息被工程化分成两路：一份生成有限长度的滚动摘要，另一份生成结构化记忆 patch。压缩完成前不会静默丢弃原始消息；压缩期间新到达的消息也会保留。

小P的长期定位、能力边界和开发者身份由 `my-bot/plugins/multi_llm_chat/self_knowledge.md` 统一维护，并在每次普通聊天请求中作为系统提示词加载。文件路径可通过 `LLM_CHAT_SELF_KNOWLEDGE_FILE` 配置；文件缺失或内容为空时插件不会启动。具体到某一轮能够调用什么，仍以该轮实际提供的工具定义为准。

## 图片理解

收到 OneBot 图片消息后，插件立即从消息段的 `url` 下载图片，校验实际格式和大小，并以内容哈希保存到 `LLM_CHAT_STATE_DIR/media`。聊天事件只保存图片资源引用；构造模型请求时才读取文件并生成 Base64，Base64 不会写入对话状态或原始请求日志。
单张图片上限为 10 MB；超限图片不会写入媒体存储。

普通聊天上下文全局只直接传入最近一张图片。更早的近期图片在对应消息的内部上下文中标为可读取，并通过按轮次限定范围的 `read_group_image` 工具按需提供给模型；工具返回的多模态消息明确标记为历史图片数据，不会被当作新群员消息。旧图片不会因为未直接传入而重新下载。

`LLM_CHAT_IMAGE_UNDERSTANDING` 控制是否向模型发送 Base64 图片。未配置时遵循模型路由的 `supports_image_understanding` 设置；显式设置为 `true` 或 `false` 可以覆盖模型默认值。无论开关状态如何，消息存储和图片下载行为都完全相同，关闭时模型继续看到原有的 `[图片]` 文本占位。

旧消息成功压缩并移出近期上下文后，其图片资源随即删除；仍被近期事件引用的同内容图片会继续保留。

## 回复去重

普通消息入口和明确提及入口同时保留，分别负责被动参与和立即回复。明确提及会扫描完整的 OneBot 原始消息，因此 `@bot` 位于图片、文字等消息段之间时也会直接回复。

被动参与和答复构造由同一次 Agent 运行完成：需要发言时按顺序添加消息段，最后调用 `send_reply` 提交，不适合发言时调用 `finish_without_reply` 结束本轮。明确提及模式默认必须形成答复；仅当触发事件之后已经出现新的小P回复时，工程层才提供 `finish_without_reply`，由模型判断插入回复是否已经覆盖触发意图。明确呼叫小P后，如果模型结束作答却没有提交回复、尝试了当前轮次不允许的沉默动作，或到达工具轮次上限仍未完成，机器人会在同一轮保留消息、工具结果和草稿，内部追问一次原因并要求完成回复。对话压缩和长期记忆维护在后台执行，不阻塞回复链路。

插件通过 NoneBot 的 matcher 上下文和 Bot API 调用回调，记录其他插件针对同一 OneBot `message_id` 发出的群消息。其他非阻塞插件已经回复时，正在等待或生成的被动回复会被取消；发送前还会再次检查。外部插件的实际回复也会作为带来源的 `assistant` 消息进入聊天历史。

## 群身份与记忆

OneBot V11 是群身份的基础数据源。插件使用以下 API：

- `get_group_info`
- `get_group_member_list`
- `get_group_member_info`

群成员快照、近期会话和长期记忆都存放在 `LLM_CHAT_STATE_DIR` 下的 JSON 文件中。该目录是运行时状态，已被 Git 忽略。

可提交的人工身份配置位于 `my-bot/plugins/multi_llm_chat/identity_config.json`：

```json
{
  "version": 1,
  "members": {
    "2997592724": {
      "pinned_aliases": ["PeterAlbus"]
    }
  },
  "groups": {
    "708695087": {
      "append_user_id": true
    }
  }
}
```

`append_user_id` 按群决定近期真实消息里的用户名后是否显式附加 `user_id`。`pinned_aliases` 以 `user_id` 为唯一标识，是跨群生效的人工初始称呼，不会被模型 patch 修改。模型在对话中学习到的称呼保存在对应群的记忆中，同一个人可以拥有多个渐进学习到的称呼；每个称呼都必须引用实际包含该称呼的聊天事件。

长期事实按类别设置有效期并受总数限制。记忆更新只接受结构化 patch，不允许模型重写整个状态文件。

## 模型工具

内置工具包括：

- 获取当前群信息。
- 列出当前群成员。
- 刷新并获取指定群成员。
- 搜索当前群记忆。
- 通过 `get_token_usage` 查询小P自身的 Token 用量，可按北京时间日期、供应商、模型和请求类型筛选。
- 通过 `get_balance` 查询当前模型所属供应商的账号余额：支持 DeepSeek 和火山，MiMo 返回不支持。
- 通过 `add_text` 追加一段正文，草稿完成后调用无参数的 `send_reply`。
- 通过 `reply_to_event` 设置最终消息要引用的近期事件。
- 通过 `mention_members` 在当前位置追加一个或多个群员的 @。
- 通过 `read_group_image` 按需读取本轮近期上下文中未直接传入的图片。

所有工具都使用严格 JSON Schema 和 Pydantic 参数校验，并受最大工具轮次限制；执行外部逻辑的工具还具有执行超时和输出上限。群信息、记忆和图片工具限定当前群上下文；`get_token_usage` 返回机器人所有群和后台任务的用量汇总，不包含聊天内容。

Token 用量持久化在 `LLM_CHAT_STATE_DIR/usage.sqlite3`，从启用时开始记录，不随原始日志清理。统计以实际响应 `usage` 为准，缓存和推理 Token 是输入、输出的子项；未知用量请求单独计数。运维查询接口和供应商余额查询配置见 [运维 API 文档](docs/ops-api.md#余额与-token-用量)。

余额工具根据运行中已加载的模型路由选择供应商。DeepSeek 使用该路由指定的 API Key；火山从仓库根目录 `.ops-api.env` 读取 `OPS_VOLC_ACCESS_KEY` 和 `OPS_VOLC_SECRET_KEY`。工具直接调用官方接口，共用运维查询实现，不需要运维服务在线或管理 Token。火山返回整个云账号余额；未配置、失败和不支持状态均不表示零余额。

`add_text` 和 `mention_members` 可以交替调用多次，按调用顺序拼成一条消息。例如可以先写开场，再 @ 一位群员，最后追加问题。每段正文按 OneBot CQ 码语法解析，包括 `[CQ:at,qq=all]`。`send_reply` 提交整条草稿，发送层一次发送。引用目标必须是近期上下文中保存了 OneBot `message_id` 的事件；`mention_members` 的目标必须来自当前群成员快照，且不能是机器人自己。`read_group_image` 只接受本轮上下文明确提供的 `event_id` 与 `image_index`，不能读取其他群、已压缩事件或任意文件。

### Codex 后台任务

小P可以自主把复杂任务交给 Codex CLI，提交后继续回复；阶段进展与最终结果触发小P重新生成群聊消息。支持上下文和图片快照、执行中补充要求与停止、客户端审批经小P处理、任务持久化，以及小P/Codex两层提示词风险判断。功能默认关闭，安装、登录和环境配置见 [Codex 后台任务文档](docs/codex-tasks.md)。

### 自定义 Python 工具

将 `LLM_CHAT_CUSTOM_TOOLS_MODULE` 设置为一个可导入的 Python 模块。该模块必须提供同步注册函数：

```python
from pydantic import Field

from multi_llm_chat.tools import (
    ToolArguments,
    ToolDefinition,
    ToolRegistry,
)


class WeatherArguments(ToolArguments):
    city: str = Field(min_length=1, max_length=40)


async def query_weather(context, arguments):
    return {"city": arguments.city, "result": "模块返回的数据"}


def register_tools(registry: ToolRegistry) -> None:
    registry.register(
        ToolDefinition(
            name="query_weather",
            description="调用项目自定义模块查询天气。",
            arguments_model=WeatherArguments,
            executor=query_weather,
            timeout_seconds=10,
        )
    )
```

`ToolContext` 提供当前 `group_id`、触发用户、OneBot `bot` 和本轮隔离工作目录。自定义 Python 工具运行在机器人进程中，应只注册可信的项目代码。

## 原始请求日志

模型 raw request 不写入普通应用日志，而是按天追加到 `LLM_CHAT_RAW_REQUEST_LOG_DIR` 下的 JSONL 文件。文件权限为 `0600`，目录权限为 `0700`。每天定时删除超过 `LLM_CHAT_RAW_REQUEST_RETENTION_DAYS` 的文件。

多模态请求中的图片 Base64 会在写入 raw request 前替换成 MIME 类型和编码长度元数据，日志不会保存图片正文。

普通日志只记录 request ID、turn ID、请求类型、模型、耗时、消息数、响应长度和工具调用数，不记录完整提示词或完整记忆内容。

群聊正文取自各次 `add_text.text`，保留空格和换行，合计最多 4000 字。带思考标签或内部群聊上下文标记的正文会被拒绝。模型在工具参数之外输出的文字不会进入群消息。原始响应及处理结果仍保留在 raw request JSONL 中用于排查。

## 每日群聊日报

`multi_llm_chat` 每天按 `Asia/Shanghai` 时区在 10:00 生成一次群聊日报，只发送给日报配置中显式启用的群。配置由 `LLM_CHAT_DAILY_DIGEST_CONFIG_FILE` 指定，默认是插件目录中的 `daily_digest_config.json`，也可以指向仓库外的实际运行文件。当前示例启用了 `748245950` 和 `1103699359`。

每个群可以通过 `source_ids` 白名单和 `disabled_source_ids` 排除清单，独立选择每一个新闻、赛果、天气或动画来源。省略 `source_ids` 或设为 `null` 时继承全部来源；排除清单优先。未启用的来源在请求前跳过，其条目也不会进入模型候选。群 `1103699359` 仅关闭英雄联盟国服新闻、英雄联盟赛果、无畏契约赛果和终末地，其余来源保留；群 `748245950` 继续使用全部来源。完整来源 ID 和配置示例见[按群配置日报数据源](docs/daily-digest.md)。

日报标题固定为“今日日报”。日报直接读取公开来源自身提供的 JSON API、RSS/Atom 或新闻列表页，包括 Open-Meteo、AniList、各游戏官网、PC Gamer、Gematsu、新华网、中国政府网、上海市政府，以及 OpenAI、Google AI、Google DeepMind、Hugging Face 和 Anthropic。单个来源请求或解析失败不会阻止已经获取的内容进入日报，失败详情只写入应用日志，不出现在群聊正文中。天气请求遇到连接或响应读取失败、超时、HTTP 408/429/5xx 时，等待 1 秒重试一次；最终失败时省略天气段落，其他 HTTP 错误和数据解析错误不重试。

英雄联盟新闻使用[国服官网](https://lol.qq.com/news/index.shtml)的腾讯 CMC 综合新闻 JSON，读取文章原始发布时间，并优先采用官网提供的详情跳转链接。赛事结果另从[英雄联盟赛事官网](https://lpl.qq.com/)的 `LOL_MATCH2_MATCH_HOMEPAGE_BMATCH_LIST.js` 和[无畏契约赛事官网](https://vct.qq.com/)的 `VAL_Match_day3.json`（昨日、今日、明日的赛程）读取，无需额外密钥。只收录状态为已结束、双方队伍和总比分完整的比赛，排除未开赛、进行中和云顶之弈条目。赛事接口提供开赛时间，因此最近 24 小时窗口按官网开赛时间计算；没有结束时间时不推算。历史赛程不会使用接口更新时间冒充新赛果。赛果作为游戏类候选，和版本、活动新闻共同受游戏条数上限及模型选择约束，不保证每场比赛都出现在日报中；覆盖范围以官网公布的赛事为准。

代码先按固定时间窗口、类别和关键词过滤并去重，再通过一次不带任何工具的模型请求完成候选选择、翻译和摘要。模型只能返回代码提供的候选 `item_id`，发送层根据 `item_id` 拼接真实来源链接。AI 资讯最多一条；日报正文最多七条，并受配置中的字符上限约束。

日报发送成功后以 `source="llm:daily_digest"` 写入群聊历史，和普通模型回复明确区分。

模型生成的日报 JSON 忽略顶层和条目中的额外字段（例如 `type`），仍要求 `items` 数组和有效的 `item_id`、摘要正文，并校验长度、候选来源、重复项和各分类数量。配置文件继续拒绝未知字段。手动预览及补发通过运维 API `POST /api/v1/nonebot/daily-digest` 调用，默认仅预览，显式设置 `send: true` 才发送；当天已发送时默认跳过，详见[手动日报接口](docs/ops-api.md#手动预览与补发日报)。

## 测试

```bash
pip install -e ".[dev]"
python -m pytest -q
```

测试覆盖 JSON 原子状态、自包含群聊事件上下文、单图直传与历史图片读取、压缩并发保留、动态多称呼、记忆过期与上限、OneBot 身份同步、单次被动参与决策、跨插件回复判定、结构化引用与 `@` 回复、模型输出边界、严格工具参数、工具循环、日报来源解析与发送约束，以及 raw request 日志清理。
