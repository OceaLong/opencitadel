# Ops Patrol：先只读巡检，再审批修复

[English](06-ops-patrol.md)

本教程把 Ops Patrol 跑两遍。第 1 部分用本地 Docker Compose 栈：只读 Collector、预置 Pack、人为制造一个 Finding、下载签名证据 ZIP。第 2 部分换到 Kubernetes 并加上 Ops Actuator：提出重启、审批、观察唯一一次写操作，再看自动复检把 Finding 关掉。第 3 部分介绍如何在一次性 kind 集群上预演这两条路径。

原理见 [Ops Patrol 架构](../architecture/ops-patrol.zh-CN.md)；生产配置见[运维手册](../operations/ops-patrol.zh-CN.md)。

## 第 1 部分：在 Docker Compose 上做只读巡检

### 开始之前

- 已安装 Docker 和 Compose v2，并已检出本仓库。
- 不需要模型端点：巡检结论由服务端计算。

Compose 版 Collector 没有 Kubernetes 凭据，所以这一部分只用针对 Compose 服务的 HTTP 和 TCP 探针。

### 1. 放行 Collector 主机名

平台默认拒绝访问私网地址，除非精确放行该主机名。启动前在 `.env` 中加入下面一行（还没有 `.env` 时先执行 `make configure`）：

```bash
OUTBOUND_PRIVATE_HOST_ALLOWLIST=opencitadel-ops-collector
```

8090 端口已在默认的 `OUTBOUND_ALLOWED_PORTS` 中。

### 2. 带演示数据启动

```bash
bash scripts/quickstart.sh --demo
```

`--demo` 会追加 `local`、`patrol`、`demo` 三个 Compose profile（API、内核、UI、`opencitadel-ops-collector`、示例应用 `ops-console`），缺少 `OPS_COLLECTOR_TOKEN` 时自动生成，等待就绪后在 API 容器内执行 `python -m app.seed_demo`。该种子脚本幂等，会：

- 注册一个 global MCP 服务器 `ops-collector`，地址 `http://opencitadel-ops-collector:8090/mcp`，带 bearer 头和全部 9 条只读工具策略；
- 若设置了 `DEMO_INFERENCE_*` 变量，顺带注册推理端点（本教程不需要）；
- 以初始管理员身份创建草稿 Pack **Demo Governance Patrol**，含三个检查：`dependency-health`（对 `primary-dependencies` 做 `dependency_status`）、`endpoint-health`（对 `primary-endpoint` 做 `http_probe`）、`demo-console-health`（对 `demo-console-tcp` 做 `dependency_status`）。

用 quickstart 打印的地址和账号登录。

### 3. 验证并激活

1. 打开 **巡检**（`/patrols`），选择 **Demo Governance Patrol**。
2. 点 **重新验证**。Pack 进入 `validating`，执行内核跑一次验证 Run：先 `get_capabilities`，再对每个不同的探针做一次只读 dry run。
3. 摘要显示 `ok`、能力哈希和启用工具后，点 **激活**。

验证失败时摘要会列出原因。`Collector unavailable` 通常是第 1 步的白名单没加，或 token 头不匹配。

### 4. 运行与查看

1. 在 Pack 页点 **立即运行**。UI 每次发送新的 `Idempotency-Key`，连点也不会生成第二个 Run。
2. 打开 Run（`/patrol-runs/{id}`）。三个检查都通过时结束为 `completed`。
3. 逐项查看状态、严重度、观测字段、断言结果和证据引用。报告同时以文档产物 `patrol-{run_id}.md` 保存在该 Run 的会话中。
4. 点 **下载证据包**，查看 `manifest.json`、`patrol/check-results.json` 和 `signatures.json`。校验步骤见[运维手册](../operations/ops-patrol.zh-CN.md#证据校验)。

### 5. 制造一个 Finding

```bash
docker compose stop ops-console
```

再点一次 **立即运行**。`demo-console-health` 这次失败：TCP 连接被拒，Collector 仍返回 `status=ok` 且 `data.healthy=false`，服务端断言 `$.healthy eq true` 据此判为 `fail`，严重度取该检查的 `severity_on_fail`（种子中为 `warning`）。Run 结束为 `completed_with_findings`，出现一个 open 的 Finding。

用 **确认**、**已处理** 或 **误报** 处置该 Finding（误报必须填写原因）。问题未修复时再次运行，会刷新同一个 Finding（`occurrence_count` 增加），而不是新开一个。

```bash
docker compose start ops-console
```

对已停止的 HTTP 端点做检查表现不同：探针返回 `unavailable`，断言被跳过，检查记为 `error` 并带 Collector 错误码，严重度固定为 `warning`。两者都会生成 Finding，但只有 `fail` 体现 Pack 自己的阈值和严重度。

### 6. 自建 Pack 并开启定时

**巡检 → 创建巡检** 打开四步向导：选择 Collector 和模板（`compose-services-baseline-v1` 与 Compose Collector 的默认探针对应；`kubernetes-baseline-v1` 需要 Kubernetes 版 Collector），填写 `target_ref`（必须等于 `OPS_COLLECTOR_TARGET_REF`，默认 `opencitadel-local`）、集群、命名空间和环境，查看固定检查项，最后设置每日定时、时区和通知通道。**创建并 dry-run** 会创建 Pack、验证，并在验证通过后激活。

手动 Run 结果确认无误后再开启定时。cron 只能是每日（`minute hour * * *`）。之后任何编辑都会让 Pack 版本加一、回到 `draft` 并暂停定时，直到重新验证并激活。

## 第 2 部分：Kubernetes 与审批修复

修复需要真实集群：Compose 版 Actuator 没有 workload 登记，也没有 Kubernetes 凭据。

### 1. 部署 Collector 和 Actuator

使用 Helm chart（详见[运维手册](../operations/ops-patrol.zh-CN.md#helm)）：

```yaml
opsCollector:
  enabled: true
  targetRef: cluster-a
  allowedNamespaces: [opencitadel]
opsActuator:
  enabled: true
  targetRef: cluster-a
  allowedNamespaces: [opencitadel]
  allowedWorkloads:
    opencitadel:
      opencitadel-ui:
        kind: deployment
        min_replicas: 1
        max_replicas: 3
env:
  OUTBOUND_PRIVATE_HOST_ALLOWLIST: opencitadel-ops-collector,opencitadel-ops-actuator
```

两个服务用同一个 `targetRef`。为模板需要的探针目标完成登记（`pvc-utilization`、`app-5xx-ratio`、`primary-tls`、`primary-database`、`primary-dependencies`、`primary-endpoint`），或者自建一个只用 Kubernetes 探针的 Pack。如果启用了 chart 的 NetworkPolicy，需要补一条内核到 Actuator 8091 的出站规则（见 [RBAC 与网络边界](../operations/ops-patrol.zh-CN.md#rbac-与网络边界)）。

### 2. 注册并打开开关

以管理员身份：

1. 按第 1 部分的方式注册 Collector，URL 为 `http://opencitadel-ops-collector:8090/mcp`，配齐 9 条工具策略。
2. 注册 Actuator，名字必须恰为 `ops-actuator`，可见性 **global**，URL `http://opencitadel-ops-actuator:8091/mcp`，带它自己的 `Authorization: Bearer` 头。不要把它的工具挂到任何 Skill 上。
3. 在 **设置 → 运行时策略 → Operations** 中把 `patrol.remediation` 设为 `enabled`（`propose_only` 可以只演练提案、不执行）。

用 `kubernetes-baseline-v1` 创建、验证并激活 Pack，命名空间 `opencitadel`，`target_ref` 为 `cluster-a`，然后运行，直到某个 Kubernetes 检查（如 `k8s-workload-availability`）报出 Finding。

### 3. 提案

1. 在 Run 详情中，对该 Finding 点 **发起修复**。只有探针以 `k8s_` 开头的检查才会出现该按钮。
2. 选择 **重启工作负载**、**调整副本数**（填写登记范围内的目标副本数）或 **回滚工作负载**（仅 Deployment，总是回滚到上一个修订版）。
3. 填写 workload 名称（`opencitadel-ui`）；基线探针本身不带 workload 名。
4. 查看影响说明和回滚方案，勾选确认后提交。

API 会检查 Actuator 能力清单、用 `get_target` 解析目标 UID、检查 `patrol.remediation`、评估策略等级、让 `plan_operation` 给出只读计划，并准入一个 `remediation` Run。修复状态为 `proposed`。

### 4. 审批

点 **查看审批会话**，或打开审批收件箱（`/approvals`）。T1/T2 审批会显示计划卡片：计划摘要、目标与 UID、影响和补丁。批准即可。（T0 无需审批；T3 直接拒绝；审批被拒或过期时 Run 结束，Actuator 不会被调用，修复变为 `cancelled`。）

发送前，Activity 会再次检查修复模式、kill switch 和策略裁决，并重算计划；如果审批后 workload 已变化，会请你重新审批新计划。随后只发送一次 `restart_workload`，携带 `rem:{id}`、operation id、payload digest 和目标 UID。

### 5. 验证

修复状态从 `executing` 变为 `executed`。系统自动基于原 Pack 快照启动一个复检巡检 Run（**查看复检 Run**）。被修复的检查通过时，修复变为 `verified`，原 Finding 变为 `resolved`；否则修复变为 `failed`（`recheck_failed`），Finding 保持 open。若状态显示 **结果待核验**，不要重新执行动作，按[运维手册](../operations/ops-patrol.zh-CN.md#结果未知的修复)处理。

分别下载原 Run 和复检 Run 的证据 ZIP；修复 Run 及其审批会出现在治理和审计视图中。

### 6. 安全关闭

- `patrol.remediation=disabled` 停止新的提案和执行；只读巡检照常运行。
- `patrol.admission=paused` 停止所有新的巡检 Run（手动和定时）；已有 Run、Finding 和证据仍可读。

## 第 3 部分：在一次性 kind 集群上预演

`scripts/run-patrol-fixtures.sh`（即 `make test-patrol-fixtures`）是仅限本地的检查，不在 CI 中运行。它需要 Docker、kind、kubectl、jq 和 uv，会自建 `kind-opencitadel-patrol-*` 集群（或复用 `PATROL_DEMO_CONTEXT` 指定的集群），先断言 Collector 只读、Actuator 写权限范围，再逐个应用 `demo/patrol/fixtures/` 中的故障，通过真实 Collector 适配器观测 Kubernetes 类用例（01–09、20），每个用例后重置基线，然后跑 Collector 黄金夹具测试和 API 巡检集成测试，并把得分写入 `tmp/patrol-fixture-score.json`。结束时删除集群，除非设置 `PATROL_KEEP_DEMO_CLUSTER=true`。

```bash
make test-patrol-fixtures
PATROL_RUN_REMEDIATION_FIXTURE=true ./scripts/run-patrol-fixtures.sh   # 追加夹具 21：经真实 Actuator 重启
```

夹具 21 构建并把 Kustomize 版 Actuator 部署进 kind 集群，通过带认证的 Actuator 重启一个 CrashLoop 的 Deployment（`scripts/drive_remediation_fixture.py`），检查幂等重放，修好工作负载后确认恢复；之后脚本还会跑 Actuator 的操作恢复集成测试。它验证的是适配器和权限边界，不是平台的审批链。详见 [demo/patrol](../../demo/patrol/README.zh-CN.md)。
