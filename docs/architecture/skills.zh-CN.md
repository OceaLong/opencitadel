# Skill

[English](skills.md)

Skill 是由用户显式选择、受 OwnerScope 约束的 Agent 执行 Profile。它不是自治路由器，
系统不会通过隐藏推荐逻辑自动选择 Skill。

## 契约

| 字段                     | 含义                                                                                                             |
| ------------------------ | ---------------------------------------------------------------------------------------------------------------- |
| `system_prompt`、`body`  | 渲染进模型 Context 的指令                                                                                        |
| `resources`              | 为 Run 挂载的内联 Template、Script、Reference                                                                    |
| `allowed_tools`          | `null` 不追加工具名限制；`[]` 禁用全部工具；条目支持精确名、`*` Pattern 与 `a2a` Group                           |
| `mcp_server_refs`        | 可贡献允许工具的 MCP Server                                                                                      |
| `a2a_server_refs`        | 可贡献允许工具的 A2A Server                                                                                      |
| `recommended_model_id`   | 仅当调用方/Session 未选模型时采用                                                                                |
| `agent_params`           | Admission 冻结 `temperature_override`；存储的 `max_iterations`/`max_retries` 不覆盖 Run 的 Execution Policy 限制 |
| `override_base_rules`    | 保留字段：仅存储，执行路径不消费（只有评测侧读取）；Skill 指令始终追加到 Platform Prompt                         |
| `metadata`、`license`    | agentskills.io `SKILL.md` 互操作字段，仅随导入/导出保存，执行不读取                                              |
| `visibility`、Owner/Team | 资源授权边界                                                                                                     |

UI 或 API 可选提交 `skill_id`；Agent 可不选 Skill。Admission 在当前 OwnerScope 中解析
已选 Skill、验证 Enabled，并把其 Identity 与 Temperature Override 冻结进 Run Input。
Skill CRUD 校验推荐模型可见性与 Integration Reference；运行时再次授权所选资源。
不存在自动推荐 Endpoint 或 Feature Flag。

## 多技能绑定与渐进披露

会话最多绑定 16 个技能（`skill_bindings`，每项 `{skill_id, primary}`）。至多一个
`primary`；`skill_id` 是它的兼容投影，只发 `skill_id` 的旧客户端照常工作（改指 primary，
保留其余绑定）。发送 `skill_bindings` 即替换整个绑定集合；两者同时出现时 primary 必须一致。

- primary 技能与原来一致：准入时冻结全文，内联进 Platform 指令。
- 其余绑定技能只以元数据列出（名称、描述、允许工具摘要、示例）。该目录在准入时冻结进
  Run Input，且只对 Agent v3/v4 Prepared-context Pin 生效；其他 Pin 只保留 primary。
  准入时已禁用或不可见的绑定技能不列出。
- 模型用 core、只读、免审批的工具 `skill_load(name)`（规格名 `skill.load`）加载目录中的技能。
  结果是简短确认（名称、`content_digest`、允许工具），全文只以下面的受保护来源在之后各轮出现一次；
  超过 262144 字符（primary 的上限）的指令以模型可纠正的工具错误拒绝。可信 Catalog Adapter 附加 Kernel State（`skill_loaded`：
  技能 id、digest、加载时的 allowed tools）。v3 Planner 把已加载技能带到之后每一轮的
  `context.prepare`、`model.call`、`tool.call` 请求。
- 从下一轮起，每个已加载技能都是 kind `skill` 的受保护 Context 来源。内部 source id 为
  `skill:<目录位置>:<skill id>:<digest>:<run id>`，模型只看到与 Run 无关的 handle `skill:<n>`。
  它的 `allowed_tools` 与 Catalog 取交集，加载只会收窄，不能加入 Run Grant、Mode 或暴露规则
  不允许的工具。Kernel 工具（`plan_write`、`plan_update`、`context_read_source`、`tool_search`、
  `skill_load`）不会被已加载技能移除；受限 primary Allowlist 不会隐藏 `skill_load`（绑定机制），
  委派子 Run 只能经委派 Allowlist 获得它。`plan_required` 下，只做准备调用（`skill_load`、
  `context_read_source`、`tool_search`）的受限轮不算跳过计划：下一轮仍受限，以 `max_iterations` 为界。
- 已加载技能内容变更（content digest）时，Context 准备与来源校验以
  `CONTEXT_RESOURCE_VERSION_CHANGED` 失败；禁用或失去访问权以
  `CONTEXT_RESOURCE_AUTHORIZATION_REVOKED` 失败。这与 primary 技能的既有规则一致：Run
  以该错误码失败且不重试。目录中未加载的技能变更、禁用或删除后只是本 Run 不再可加载（冻结目录不变），
  不会让本轮或后续轮失败；后续轮只复查 primary 与早先 Run 实际加载过的技能。
- 加载期间产生的复制内容依赖这些技能（随之撤销）。委派子 Run 继承父 Run 的绑定，并在自身
  准入时重新冻结。Legacy（非 Context）Model-call 路径仍只支持单技能。

## SKILL.md 互操作

`POST /api/skills/import` 与 `GET /api/skills/{id}/export`（`text/markdown`）遵循
agentskills.io：frontmatter `name`、`description`、`allowed-tools`（列表；不受限时省略）、
`metadata`（技能自身 metadata 加 `category`、`icon`、`examples`）与可选 `license`；正文为
技能 `body`。导入做防御式解析：文档上限 512 KiB、frontmatter 16 KiB、`metadata` 8 KiB；
YAML 用拒绝 Anchor/Alias 的安全 Loader 读取，只接受 JSON 值，时间戳保持字符串；格式错误的
YAML 仍降级为仅正文导入。导出用 `yaml.safe_dump` 写 frontmatter，校验能原样解析回来，
正文原样追加（只读取第一个 frontmatter 块）。

## 工具收窄

工具可用性取平台注册、Run Mode、Operator Scope、Skill Allowlist、Integration Reference 与
执行 Policy 的交集。Skill 只能收窄能力，不能授予调用方或平台原本没有的工具。

显式 MCP/A2A 工具 Pattern 必须有对应 Server Ref。已选 Skill 的空 Server Ref 不贡献
Server，`allowed_tools=null` 不取消该 Server 选择。Global Skill 只能引用 Global Integration。
重复、缺失、跨 Scope Reference 在 Mutation 时拒绝；Disabled Integration 从 Runtime Catalog
过滤。未声明 Policy 的工具采用最保守的 Effect、
Idempotency 与 Approval 分类。

## 执行

在 Legacy（非 Context）路径上，Model-call Activity 在冻结 OwnerScope 下重新加载所选 Skill，追加当前指令并应用冻结
Temperature。Catalog 同样重新加载当前工具限制。Skill 在准入后禁用时，执行继续，
不应用该 Skill 指令/限制，同时记录 Warning 与 Model-call Diagnostic Flag；Skill Content
并非不可变 Run Snapshot。Run 的 Execution Policy 与 Owner/Platform 检查仍生效。
Agent Tool Catalog 挂载 Skill Resource，只暴露当前获准工具。外部调用仍走正式持久 Activity 与
审批协议，Skill 文本不能绕过。

内置 Skill 作为产品 Template Seed。个人/团队 Skill 是通过同一验证的 CRUD 资源。Markdown
Import 先转换成 Native Skill；运行时只有一个 Native Model。
