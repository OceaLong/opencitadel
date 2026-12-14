# Agent 能力

[English](agent-capabilities.md)

本文覆盖 Agent Run 能调用的一切：工具目录及其如何暴露给模型、技能（Skill）、
MCP 与 A2A 集成、`code_execute`、沙箱，以及受治理的 Web Operator。工具从不在
[执行内核](execution-kernel.zh-CN.md)之外运行：每次调用都是一个 `tool.call`
（或 `child_run.start`）Activity，带冻结的契约、Run 的策略判定，需要时还有人工
审批（见[治理](governance.zh-CN.md)）。

代码位置：

| 关注点 | 代码 |
|--------|------|
| 目录装配、invoke、preview、retrieve | `api/app/application/execution/agent_tool_catalog.py` |
| 目录契约（`ToolDefinition`、`CatalogSnapshot`） | `api/app/application/execution/tool_catalog.py` |
| 暴露分层、`tool_search` | `api/app/application/execution/tool_exposure.py` |
| 工具策略、默认分层、能力过滤 | `api/app/domain/models/tool_policy.py`、`api/app/domain/services/tools/capability_policy.py` |
| 工具包 | `api/app/domain/services/tools/` |
| `code_execute` 回调桥 | `api/app/application/execution/code_callbacks.py` |
| 技能 | `api/app/domain/models/skill.py`、`api/app/domain/services/skills/`、`api/app/application/services/skill_service.py`、`api/app/application/execution/loaded_skills.py` |
| MCP / A2A | `api/app/infrastructure/external/tools/mcp_client.py`、`mcp_runner_launcher.py`、`a2a_client.py`、`api/app/application/services/integration_server_service.py` |
| 沙箱驱动 | `api/app/infrastructure/external/sandbox/` |

## 工具目录

`AgentToolCatalog` 针对每个 Activity，根据 Run 的不可变输入和归属范围重新构建
目录，跨 Run 不做缓存。装配是表驱动的（`_TOOL_ASSEMBLY`）：每一项把领域层
`ToolSpec`（名称、适用会话模式、可选的检索入口）和一个构建函数配对。

| 工具包 | 工具 | 模式 | 默认策略 |
|--------|------|------|----------|
| `context` | `context_read_source` | agent | 只读 |
| `mcp` | 每个启用的服务器生成 `mcp_<server>_<tool>` | agent、ask | 按集成记录，否则保守策略 |
| `a2a` | `get_remote_agent_cards`、`call_remote_agent` | agent、ask | 按集成记录，否则保守策略 |
| `search` | `search_web` | agent | Web 读取 |
| `file` | `read_file`、`find_files`、`search_in_file` / `write_file`、`replace_in_file` | agent | 代码读取 / 工作区写入（`filesystem` 组） |
| `shell` | `shell_execute`、`shell_read_output`、`shell_wait_process`、`shell_write_input`、`shell_kill_process` | agent | 交互（`shell` 组） |
| `browser` | `browser_view`、`browser_screenshot`、`browser_console_view` / `browser_navigate`、`browser_click`、`browser_input`、`browser_move_mouse`、`browser_press_key`、`browser_select_option`、`browser_scroll_up`、`browser_scroll_down`、`browser_console_exec`、`browser_restart` | agent | Web 读取 / 交互（`browser` 组） |
| `image_generation` | `generate_image` | agent | 生成，外部写入 |
| `vision` | `analyze_image`、`inspect_image_region` | agent | Web 读取 |
| `memory` | `memory_save` | agent | 外部写入，总是审批 |
| `ask_user` | `ask_user` | agent | 澄清卡片 |
| `artifact` | `artifact_write`、`artifact_finalize` | agent | 工作区写入 |
| `knowledge_base` | `kb_search`、`graph_search`、`get_document` | agent、ask | 只读；`kb_search` 是检索入口 |
| `tool_search` | `tool_search` | agent | 只读 |
| `delegate` | `agent_delegate` | agent | 交互，Activity 为 `child_run.start` |
| `plan` | `plan_write`、`plan_update` | agent | 内核状态（`plan` 组） |
| `code_execute` | `code_execute` | agent | 交互（`shell` 组） |
| `skill_load` | `skill_load` | agent | 只读 |

部分工具包除模式外还取决于 Run 本身：

- `context_read_source`：仅当 Run 的定义含 `context.prepare` 处理器。
- `search_web`：`SEARCH_PROVIDER=none` 时不存在。
- `analyze_image`、`inspect_image_region`：仅当 Run 的对话模型声明
  `capabilities.vision`。`generate_image` 在 `agent` 模式下总会列出，但模型未声明
  `capabilities.image_generation` 时调用返回失败。
- `knowledge_base`：会话绑定的每个知识库版本各一个工具包。
- `agent_delegate`：仅当 pin 的定义路由 `child_run.start`，且 Run 的委派深度低于
  `agent.delegation.max_depth`。
- `plan_write` / `plan_update`、`code_execute`、`skill_load`：仅对 pin 到
  `agent.v3`、`agent.v4` 或 `agent.v5` 的 Run；`code_execute` 还要求
  `activity.tool_timeout_seconds` > 30，`skill_load` 还要求至少有一个被列出的技能。

每个工具都声明 `ToolExecutionPolicy`：`capability`、`effect`（`read_only`、
`workspace_write`、`external_write`、`interactive`、`irreversible`、
`kernel_state`）、`idempotency`、`approval`（`never`、`policy`、`always`）、
`concurrency_group`、审批卡片元数据（`approval_kind`、提示/选项/反馈参数）、
`exposure_tier`、`activity_type` 和 `preview_capability`。没有声明策略的工具
（集成记录未描述的 MCP 或 A2A 工具）使用 `CONSERVATIVE_TOOL_POLICY`：交互、
幂等性未知、总是审批。`workspace_write` 工具若声明的并发组不是串行组，会被固定
到 `filesystem`，保证同一轮的写操作不会并行。

`definitions()` 返回 `CatalogSnapshot`：暴露的 `ToolDefinition`、覆盖工具清单、
策略与技能授权的指纹，以及绑定到 Run 的策略评估器。指纹只用于诊断；发送时的
授权以记录下来的单工具契约为准（见下文）。

### 能力过滤

`CapabilityPolicy` 依次取交集：

1. 会话模式。`ask` Run 只能看到 `read_only` 且能力为 `knowledge_read`、
   `code_read` 或 `integration_read` 的工具；`ask` 模式下集成工具必须声明
   `integration_read`。
2. 准入时签发的 Run 授权：主技能的 `allowed_tools`（`None` 不限制，`[]` 不允许
   任何工具；支持精确名、`*` 通配和 `a2a` 组标识）以及其 `mcp_server_refs` /
   `a2a_server_refs`。
3. 只收窄：每个已加载技能的允许列表，以及委派子 Run 的 `tool_allowlist`。

内核工具不会被任何允许列表移除：`plan_write`、`plan_update`、
`context_read_source`、`tool_search`、`skill_load`（`NARROWING_EXEMPT_TOOLS`），
且仅当它们来自各自的工具包时才豁免。技能只能收窄 Run 可调用的范围，不能加入
平台、请求者范围或策略本来就不允许的工具。

## 暴露分层与 `tool_search`

![工具流水线](../assets/diagrams/capabilities-tool-pipeline.png)

大目录不会整体发给模型（`tool_exposure.py`）：

- `core` 工具每轮都暴露；`deferred` 工具只有在 Run 上记录了 `tool_search` 命中
  之后才暴露。MCP 和 A2A 工具默认 `deferred`；`graph_search`、`get_document`、
  `generate_image`、`analyze_image`、`inspect_image_region`、`memory_save` 也是。
  集成记录（或 `@tool` 声明）可以显式指定分层。
- 只有当目录包含 `tool_search`、Run 的规划器是 `agent.v3`、`agent.v4` 或
  `agent.v5`，并且延迟工具数达到 `tool_search_threshold`（默认 12）或 schema
  估算（`ceil(规范化 JSON 字节数 / 4)`）超过 `tool_schema_budget_tokens`（默认
  8,192）时才启用分层。否则全部工具都暴露，`tool_search` 本身隐藏（原因 `full`）。
- `tool_search(query, limit)` 是对延迟工具名称、描述和参数名的确定性词法检索
  （与上下文查找相同的分词：NFKC casefold 单词加 CJK 双字），不涉及模型或向量。
  按命中词数排序，最多返回 8 个完整 schema（`limit` 1-8）。
- 规划器把命中记录为 `RecordToolExposure` -> `ToolExposureChanged`，并投影到
  `execution_tool_exposure`，后续轮次即可暴露。系统提示列出尚未暴露的延迟工具
  名称和一行描述（`deferred_catalog`）；超过 40 个时只按工具包计数。
- 调用一个本 Run 尚未暴露的延迟工具会确定性失败（`not_exposed_message`），不会
  被冻结或发送。
- 计划闸门：`agent.plan_required` 开启、Run 的轮数上限超过
  `agent.plan_threshold_rounds`（默认 6）且尚未记录计划时，本轮只看到 `plan_write`
  和只读工具（原因 `plan_required`），`tool_search` 也只返回只读工具。工具清单里
  没有 `plan_write` 时，该轮闸门关闭。

`GET /api/execution-runs/{run_id}/tools` 返回已暴露的工具和最新的暴露计划。

## 调用路径

一轮模型输出的调用由规划器冻结（契约、参数、策略判定），再由轮次调度器调度
（见[执行内核](execution-kernel.zh-CN.md#并行工具调用与审批集)）。随后
`tool.call` 执行 `AgentToolCatalog.invoke()`：

1. 拒绝参数里出现的凭据或 `secret://` 引用（`_refuse_credential_arguments`）；
   凭据只在发送时由内核凭据代理注入。
2. 重建目录；授权导致的构建失败变为 `ToolContractChanged("authorization_changed")`，
   I/O 失败变为 `ToolPreparationFailed`。
3. 找到唯一拥有该工具名的工具包；重新描述工具，要求契约摘要与冻结的调用一致。
   按契约 schema 校验参数，并执行工具包自身的参数检查。
4. 在发送事务里做前置检查：校验调用的权限与知识库版本，绑定并持有 Run 授权
   （最后一次检查到发送之间不会有撤销提交），复核 kill switch 和冻结的策略结论，
   授权用量；若审批绑定了预览，则重新计算预览（摘要不同即 `preview_changed`）。
5. 契约要求操作日志时经副作用日志发送（`EffectService.invoke`），否则直接发送。
   结果是 JSON 对象；保留字段（`_kernel_state`、`_effect_outcome`、
   `_context_resource_evidence`、MCP Task 回执）只能由可信工具包设置。
6. 不可信输出（网页、MCP 与 A2A 结果、脚本输出）在交给模型前被围栏包裹。

`tool.preview` 调用 `AgentToolCatalog.preview()`：对一个已绑定意图做只读演练，
从不发送。原生工具声明 `preview_capability`；MCP 工具可以提供伴随工具（同一
服务器上的 `<tool>.x-preview`，或其 `_meta["x-preview"]` 中的名称），要求服务器
标注 `readOnlyHint=true` 且非破坏性，并且集成记录把它归类为 `read_only`。A2A
工具从不预览。只有幂等性为 `safe` 的原生工具包会记录 `native_safe` 副作用能力；
MCP 与 A2A 契约均为 `manual_only`。

## 技能

技能是用户显式选择的、按归属范围管理的执行配置（`api/app/domain/models/skill.py`）：

| 字段 | 含义 |
|------|------|
| `system_prompt`、`body` | 渲染进模型上下文的指令 |
| `resources` | 内联的 `template` / `script` / `reference` 文件；内联内容投递到沙箱 `/home/ubuntu/.skills` 下，`path` 资源渲染为不可用 |
| `allowed_tools` | `None` 不限制，`[]` 无工具；精确名、`*` 通配、`a2a` 组 |
| `mcp_server_refs`、`a2a_server_refs` | 可以贡献工具的集成；显式的 MCP/A2A 模式需要对应引用；全局技能只能引用全局集成 |
| `recommended_model_id` | 仅在调用方未选模型时使用 |
| `agent_params` | `temperature_override` 冻结进 Run 输入；`max_iterations` / `max_retries` 会保存但执行路径不读取（以 Execution Policy 为准） |
| `override_base_rules` | 会保存；只被评测读取，执行路径不读取 |
| `metadata`、`license`、`source_format` | SKILL.md 互操作字段；执行路径不读取 |
| `visibility`、归属用户、团队、`enabled`、`is_builtin` | 授权与生命周期 |

### 绑定与 `skill_load`

一个会话最多绑定 16 个技能（`sessions.skill_bindings`，每项
`{skill_id, primary}`，最多一个 primary；`skill_id` 仍是 primary 的兼容字段）。

- primary 技能的全文在准入时冻结，并内联到平台指令中。
- 其他绑定只按元数据列出（名称、描述、允许工具摘要、示例），且只对 pin 到
  `agent.v3`、`agent.v4` 或 `agent.v5` 并使用预备上下文的 Run 生效；其他 pin 只保留
  primary。已禁用或不可见的技能不会被列出。
- 模型调用 `skill_load(name)`（core、只读、无需审批）。结果是简短确认（名称、
  `content_digest`、`allowed_tools`）；可信适配器附加内核状态 `skill_loaded`，
  v3 规划器把已加载技能传给本 Run 之后的每个 `context.prepare`、`model.call` 和
  `tool.call`。从下一轮起，该技能成为受保护的上下文来源（句柄 `skill:<n>`），
  其允许列表收窄工具目录。
- 限制：每个 Run 最多加载 16 个技能；primary 与已加载技能渲染后的指令共享
  262,144 字符预算
  （`SKILL_TOO_LARGE`、`SKILL_BUDGET_EXCEEDED`）；允许工具模式最多 256 个
  （`SKILL_ALLOWED_TOOLS_TOO_LARGE`）；名称不存在或有歧义返回
  `SKILL_NOT_LISTED` / `SKILL_NAME_AMBIGUOUS`。
- 已加载技能内容变化、被禁用或被撤销权限时，上下文准备失败，错误码
  `CONTEXT_RESOURCE_VERSION_CHANGED` / `CONTEXT_RESOURCE_AUTHORIZATION_REVOKED`。
  已列出但未加载的技能发生变化，只是不再可加载。
- 委派子 Run 继承父 Run 的绑定，并在自身准入时重新冻结。

### SKILL.md 导入与导出

`POST /api/skills/import` 与 `GET /api/skills/{skill_id}/export`（`text/markdown`）
遵循 agentskills.io frontmatter：`name`、`description`、`allowed-tools`、
`metadata`（另含 `category`、`icon`、`examples`）、可选 `license`；正文成为
`body`。导入限制：文档 524,288 字符、frontmatter 16,384 字符、`metadata` 8 KiB（深度 4）、
`allowed-tools` 128 项，YAML 用禁止锚点、别名和隐式时间戳的安全加载器解析。导出
用 `yaml.safe_dump` 写 frontmatter，并校验能原样解析回来。其他接口：
`GET /api/skills`、`GET /api/skills/{skill_id}`、`POST /api/skills`、
`PUT /api/skills/{skill_id}`、`DELETE /api/skills/{skill_id}`。内置技能由
`SkillService.seed_builtin_skills()` 写入。

## MCP 集成

MCP 服务器是集成记录（`mcp_servers` 表，`MCPServerRecord`）：`transport`
（`stdio`、`sse`、`streamable_http`）、`command` / `args` 或 `url`、`headers`、
`env`、`transport_options`、`tool_policies`、归属范围与可见性。`headers`、`env`
以及整个 `url` 都可以是指向 `integration_secrets` 的 `secret://` 引用；响应中会
脱敏。接口：`GET|POST /api/integrations/mcp-servers`、
`PUT|DELETE /api/integrations/mcp-servers/{server_id}`，以及启停用的
`PATCH /api/integrations/mcp-servers/{server_id}/enabled`。
教程：[MCP 集成](../tutorials/03-mcp-integrations.zh-CN.md)。

运行时行为（`mcp_client.py`、`domain/services/tools/mcp.py`）：

- 内核的 MCP 连接池按归属范围和已启用服务器配置各持有一个 manager；工具命名为
  `mcp_<server>_<tool>`（名称过长时使用哈希前缀）。每个工具的策略来自记录的
  `tool_policies`，否则为 `CONSERVATIVE_TOOL_POLICY`。
- 远程服务器（`sse`、`streamable_http`）由内核在部署出站策略下直接访问。
- `stdio` 服务器运行在独立的 [mcp-runner](../../mcp-runner/README.zh-CN.md) 容器中，
  每个集成记录、归属范围和内核 manager 一个，通过沙箱 broker（Docker）或
  Kubernetes Pod 启动。集成解析后的 `env` 只存在于该容器中。未配置
  `MCP_RUNNER_IMAGE` 时 stdio 集成以 `MCP_RUNNER_NOT_CONFIGURED` 失败；
  `MCP_STDIO_IN_PROCESS=true` 会在内核进程内启动，仅供开发。
  `MCP_RUNNER_MAX_RUNNERS`（32）限制每个内核进程的 runner 数
  （`MCP_RUNNER_LIMIT_REACHED`）。
- Elicitation：调用过程中服务器发出的 `elicitation/create` 变为
  `execution_mcp_input_requests` 中的待处理行，并产生一个不进事件流的公开 `ask`
  事件。请求者（团队中也可以是团队 owner/admin）通过
  `POST /api/execution-runs/{run_id}/input-requests/{request_id}/commands/answer`
  回答（列表：`GET /api/execution-runs/{run_id}/input-requests`）；无人回答则过期。
  系统从不代替用户回答。内核在创建任何 MCP manager 之前绑定输入请求端口；绑定
  失败时该内核禁用 elicitation。
- 实验性 MCP Task：调用返回运行中的 Task 时记为 `pending` 副作用；`tool.call`
  Activity 推迟，之后继续轮询同一个 Task，不会重新发送。Task 不会在其 runner
  退出后存活。
- 每个服务器最近一次 `initialize` 协商结果和工具列表摘要保存在
  `integration_mcp_negotiation`（仅作运维记录）。

## A2A 出站工具

A2A 服务器是集成记录（`a2a_servers`：`base_url`、`tool_policies`、归属范围、
可见性；`GET|POST /api/integrations/a2a-servers`、`PUT|DELETE .../{server_id}`、
`PATCH .../{server_id}/enabled`）。`a2a` 工具包暴露两个工具：`get_remote_agent_cards`（已启用远程 Agent 的
卡片；远端可控的文本视为不可信）和 `call_remote_agent(id, query)`。其策略取所有
已启用服务器在 `tool_policies` 中一致的那一份；任何不一致或缺失都回退到
`CONSERVATIVE_TOOL_POLICY`。调用经部署出站策略下的 SSRF 安全 HTTP 客户端发出
（`a2a_client.py`）。入站 A2A（其他 Agent 调用 OpenCitadel）是另一套 API。

## `code_execute`

`code_execute`（`domain/services/tools/code_execute_tool.py`）在会话沙箱中运行一段
Python 脚本。脚本可以通过预装的 `opencitadel_tools` 客户端调用 native-safe 的只读
工具；沙箱从不主动连接内核。

- 限制：源码不超过 256 KiB；超时默认 60 秒、最大 120 秒，且脚本必须比 `tool.call`
  超时提前 30 秒结束；stdout 摘录 16 KiB，经围栏包裹并附回读路径；仅支持 Python
  （`/venv/bin/python`，工作目录 `/home/ubuntu`）。
- 回调：脚本把请求写入按执行划分的 spool；`CodeCallbackBridge` 经数据面长轮询
  `/api/callbacks/pending`，并把每一条都视为不可信输入。只有当工具能在当前目录中
  解析、其冻结契约为 `effect=read_only` 且 `capability=native_safe`，并且未超过
  `code_tool_callbacks_max`（默认 50）时才执行。每个回调都是完整的调用
  （`uuid5(code_invocation_id, "callback:<ordinal>")`），经过
  `AgentToolCatalog.invoke()`，因此会复核范围、授权、kill switch 和策略。回调结果
  只返回给脚本；模型看到的是脚本输出和 `sub_invocations` 摘要。
- 审批：脚本文本属于参数，审批绑定的就是这段精确的脚本
  （`CODE_EXECUTE_INTERACTIVE`，与 `shell` 一样按策略审批）。

沙箱侧协议细节见 [sandbox/README.zh-CN.md](../../sandbox/README.zh-CN.md)。

## 沙箱

使用文件、shell、浏览器、`code_execute` 或技能资源的 Agent 会话，会得到一个按需
创建的沙箱容器（`sandbox/`），由 `PooledSandboxFactory` 管理（预热池、配额与内存
准入、回收选主）。驱动：Docker（直连，或经持有 Docker socket 的沙箱 broker）或
Kubernetes Pod（`SANDBOX_DRIVER` 为 `auto` / `docker` / `kubernetes`）。TTL 和资源
限制来自当前 Operations Policy；镜像、网络、代理和命名空间来自部署配置。

![部署位置](../assets/diagrams/capabilities-placement.png)

- 数据面：只有 8080 端口的 HTTP，每个请求带
  `Authorization: Bearer HMAC(SANDBOX_TOKEN_SEED, sandbox_id)`；种子从不进入沙箱。
- Chromium（DevTools 127.0.0.1:8222）和 x11vnc（127.0.0.1:5900）只监听回环地址；
  内核的 Playwright 客户端经 `/cdp` 访问 CDP，UI 的 VNC 接管经 API WebSocket
  `/api/sessions/{session_id}/vnc` 转到沙箱 `/vnc` 代理。
- 出站流量经沙箱出口代理（`SANDBOX_HTTP(S)_PROXY`，Compose 默认
  `opencitadel-sandbox-egress:3128`）。
- Kubernetes：`runtime_class_name` 来自 Operations Policy；RuntimeClass 不存在时，
  调用在创建任何 Pod 之前以 `RUNTIME_CLASS_MISSING` 失败。`chromium_sandbox` 决定
  Chromium 是否保留自身沙箱。

进程布局、接口与隔离细节见 [sandbox/README.zh-CN.md](../../sandbox/README.zh-CN.md)。

## Web Operator

Web Operator 是带归属声明和精确主机白名单的 Agent 会话（或定时任务）；它使用
普通的浏览器工具、审批和证据，没有单独的流程（`api/app/domain/models/operator.py`）。

- 会话声明 `operator_scope`（`owned` 或 `third_party_saas`）以及一个或多个
  `operator_domains`。`normalize_operator_domains()` 保留去重、小写、IDNA 编码、
  去掉末尾点的主机名，接受裸主机名和路径为空或 `/` 的 URL，拒绝凭据、路径、查询、
  片段和通配符。端口不进入白名单。Operator 会话和任务至少需要一个域名；每个准入
  的 Run 把列表冻结在自己的输入里。
- `PlaywrightBrowser` 让每个请求经过 `_guard_route()`：除 `about:`、`blob:`、
  `data:` 外，每个请求（导航、重定向、子资源）都必须是绝对 HTTP(S) URL，且主机
  精确匹配允许的主机（`assert_operator_url_allowed`），否则被中止。这里不做 DNS/IP 或端口校验，网络
  隔离由沙箱出口边界负责。
- 返回给模型的页面内容按不可信文本包裹。`browser_view`、`browser_screenshot` 和
  `browser_console_view` 是读操作；其余浏览器工具都是 `interactive`，按策略需要
  审批，且审批绑定冻结的调用。VNC 接管允许人观察或操作隔离的 Chromium，但不能
  伪造 Activity 结果。
- `third_party_saas` 只记录用户的声明，不授予额外能力。教程：
  [受治理的 Web Operator](../tutorials/04-governed-web-operator.zh-CN.md)。

## 配置

| 配置 | 默认值 | 含义 |
|------|--------|------|
| Execution Policy `agent.tool_search_threshold` | 12 | 启用分层的延迟工具数 |
| Execution Policy `agent.tool_schema_budget_tokens` | 8192 | 启用分层的 schema 估算值 |
| Execution Policy `agent.code_tool_callbacks_max` | 50 | 每次 `code_execute` 的回调上限 |
| Execution Policy `agent.parallel_tool_calls` / `max_tool_calls_per_round` | 4 / 16 | 轮次调度 |
| Execution Policy `agent.plan_required` / `plan_threshold_rounds` | `false` / 6 | 计划闸门 |
| Execution Policy `activity.tool_timeout_seconds` | 120 | `tool.call` 超时 |
| Execution Policy `activity.mcp_connect_timeout_seconds` | 30 | MCP 连接超时 |
| `SEARCH_PROVIDER` | `bing_html` | `searxng`、`tavily`、`bing_api`、`bing_html`、`none`（不注册 `search_web`） |
| `SEARCH_ENDPOINT`、`SEARCH_API_KEY` | - | `searxng` 需要 endpoint，`tavily` / `bing_api` 需要 key；启动时校验 |
| `SANDBOX_DRIVER`、`SANDBOX_IMAGE`、`SANDBOX_NETWORK`、`SANDBOX_ADDRESS` | `auto`、-、-、- | 沙箱驱动与位置；配置固定地址会关闭预热池 |
| `SANDBOX_BROKER_URL`、`SANDBOX_BROKER_TOKEN` | - | 经 broker 访问 Docker |
| `SANDBOX_TOKEN_SEED` | - | 数据面 token 种子（生产环境至少 32 字符） |
| `SANDBOX_HTTP_PROXY`、`SANDBOX_HTTPS_PROXY`、`SANDBOX_NO_PROXY`、`SANDBOX_CHROME_ARGS` | - | 沙箱出口与 Chromium 参数 |
| `SANDBOX_RUNTIME`、`SANDBOX_K8S_NAMESPACE` | -、`default` | Docker runtime、Kubernetes 命名空间 |
| `MCP_RUNNER_IMAGE` | - | 启用 stdio MCP runner |
| `MCP_RUNNER_*` | 见 [mcp-runner](../../mcp-runner/README.zh-CN.md) | runner 限额与部署 |
| `MCP_STDIO_IN_PROCESS` | `false` | 仅供开发 |

其他 `agent.*` 字段（轮数、重试、token 上限、委派、计划闸门）见
[执行内核](execution-kernel.zh-CN.md)。

## 运维说明

- `tool_policies` 中没有条目的 MCP 或 A2A 工具总是需要审批；要让只读工具免审批
  可用，需显式描述（`ask` 模式还需 `integration_read`）。
- 修改集成记录会使连接池中的 manager 失效；已冻结工具契约的 Run 在发送时发现契约
  不同，会以 `TOOL_CONTRACT_CHANGED` 失败（规划器可续期重试），而不会发送。
- `code_execute` 回调只接受冻结契约为 `read_only` 且 `native_safe` 的工具，因此
  脚本无法调用 MCP 工具。
