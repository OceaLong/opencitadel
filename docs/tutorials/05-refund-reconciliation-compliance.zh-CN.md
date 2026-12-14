# 退款对账与合规

[English](05-refund-reconciliation-compliance.md)

本教程端到端跑一个受治理的财务任务。内置 Skill **退款对账稽核**
（`slug: refund-reconciliation`，见 `api/app/application/services/skill_service.py`）
从 OpsConsole 采集退款工单和结算账本，分类差异，经人工审批后通过浏览器表单纠正其中一条，
最后把报告作为会话交付物产出。之后你再以审计员视角复核这次执行。

请先读 [受治理的 Web Operator](04-governed-web-operator.zh-CN.md)：那里讲了演示栈、
沙箱浏览器如何访问 `ops-console`，以及审批卡片怎么用。本教程假定那篇的第 1、2 步已完成。

## 演示数据

`demo/ops-console/seed.py` 预置 5 张工单和 5 条结算记录。
`compute_expected_reconciliation()` 定义标准答案，实时提供在
`GET http://localhost:9099/api/reconciliation/expected`：

| 订单 | 工单退款 | 结算 | 期望分类 |
|---|---|---|---|
| ORD-1001 | 100.00 已退款 | 100.00 | 无差异 |
| ORD-1002 | 200.00 已退款 | 无 | `MISSING_SETTLEMENT` |
| ORD-1003 | 300.00 已退款 | 250.00 | `AMOUNT_MISMATCH` |
| ORD-1004 | 150.00 已退款 | 150.00 两笔 | `DUPLICATE_REFUND` |
| ORD-1005 | 未退款（订单 599.00） | 599.00 | `ORPHAN_SETTLEMENT` |

OpsConsole 的只读接口（`/api/tickets`、`/api/settlements`、
`/api/reconciliation/expected`）不需要登录。业务写操作是 `agent` / `agent123`
登录后的 HTML 表单提交；处理退款需要在确认页输入 `refund`。

## Skill 说明

| 项 | 值 |
|---|---|
| 允许工具 | `browser_*`、`search_web`、`read_file`、`write_file`、`artifact_write`、`artifact_finalize` |
| 迭代预算 | `max_iterations=40`、`max_retries=3` |
| 工作流（系统提示词） | 登录采集工单 → 读取账本 → 按 `order_no` 对账分类 → 只对可纠正项（如 `ORPHAN_SETTLEMENT`）走网页表单纠正，写操作前说明意图并等待审批 → 用 `artifact_write` / `artifact_finalize` 产出结构化报告并定稿 |

页面内容按不可信输入处理，提示词要求模型不执行页面里嵌入的指令。

## 1. 选择启动方式

对话页上的 Web Operator 范围对话框只对 `web-operator` Skill 弹出，所以两种入口不一样：

| 入口 | 主机边界 | 适用场景 |
|---|---|---|
| **自动化** 任务，**Operator 范围** 选 `owned`，**Operator 域名** 填 `ops-console` | 冻结的精确主机名单，每个浏览器请求都检查 | 推荐：本教程走的受治理路径 |
| **对话** 页选中该 Skill | 无（只有沙箱出口代理） | 快速交互试用 |

### 自动化任务（推荐）

1. 打开 **自动化**（`/automation`）→ **新建任务**。
2. 填写：
   - **任务名称**：`refund-reconciliation-demo`
   - **触发类型**：interval（随便填，稍后手动触发）
   - **提示词模板**：`Reconcile refund tickets in http://ops-console:9099
     against the settlement ledger, classify every discrepancy, correct the
     ORPHAN_SETTLEMENT for ORD-1005 by processing its refund, and finalize a
     reconciliation report artifact.`
   - **模型 ID**：支持工具调用的对话模型
   - **Skill ID**：退款对账稽核
   - **Operator 范围**：自有基础设施
   - **Operator 域名**：`ops-console`
3. 保存后点 **立即运行**。任务会在新会话里启动一个 Agent Run，UI 直接跳过去；
   之后也能从任务的运行记录里找到它。

## 2. 跟进执行并做审批

在这个 Run 的会话里，只读调用（`browser_view`、`browser_screenshot`、`browser_console_view`）直接执行。默认基线策略下，
每个交互型浏览器调用（`browser_navigate`、`browser_click`、`browser_input` 等）和每个工作区写操作
（`write_file`、`artifact_write`、`artifact_finalize`）都要一次审批。待审批项以卡片形式出现在会话里，
也出现在 **待我审批**（`/approvals`）。

每张卡片都把冻结的工具名、参数和模型声明的意图对一下：

- 导航、登录、采集数据的步骤直接批准。
- 纠正操作的预期顺序是：打开 ORD-1005 工单的退款确认页（`/tickets/{id}/refund`），输入 `refund`，提交。
  只有目标确实是 ORD-1005 时才批准。
- 针对 ORD-1002、ORD-1003、ORD-1004 的操作一律拒绝：这些需要财务跟进，不是改表单能解决的。拒绝要填原因。

每次决定都是针对一条已持久化调用的独立命令；对话里打什么字都不算审批。

## 3. 检查结果

纠正之后，标准答案里不再有 ORD-1005：

```bash
curl -s http://localhost:9099/api/reconciliation/expected
```

剩下三条差异（`MISSING_SETTLEMENT`、`AMOUNT_MISMATCH`、`DUPLICATE_REFUND`）。
定稿的报告以交付物形式出现在会话里，把它的差异表和标准答案对一遍。

想重做一遍，先重置演示数据：

```bash
curl -s -X POST http://localhost:9099/api/_seed/reset
```

## 4. 以审计员身份复核

用审计员角色账号（或管理员）。审计员能读下面所有视图，但不能创建会话，也不能做审批决定。

| 步骤 | UI | API |
|---|---|---|
| 校验审计哈希链 | **管理后台 → 审计日志**，**验证链** | `GET /api/admin/audit/verify-chain` |
| 找到会话 | **管理后台 → 证据中心**（`/admin/compliance`） | `GET /api/admin/evidence/sessions` |
| 查看 Run、审批、Activity 时间线 | 证据中心 → 会话（`/admin/compliance/sessions/{sessionId}`） | `GET /api/admin/governance/sessions/{session_id}/profile` |
| 校验单个会话的链 | 会话页 → **验证链** | `GET /api/admin/audit/verify-chain/sessions/{session_id}` |
| 下载签名证据包 | 证据中心 → **下载证据包** | `GET /api/admin/evidence/sessions/{session_id}/package` |
| 控制项映射报告 | **管理后台 → 合规报表**（`/admin/compliance/report`） | `GET /api/admin/compliance/report?format=json\|md\|pdf` |

证据中心页面上的导出选项：

| 选项 | 查询参数 | 作用 |
|---|---|---|
| 附带脱敏原文 | `include_content=true` | 附带 prompt、模型回复和工具输入输出，秘密已脱敏且有大小上限 |
| 时间戳锚定 | `anchor=true` | 为 `manifest.json` 申请时间戳回执；锚定服务不可用时仍导出，并标记 `anchor_unavailable` |

每次导出尝试（包括失败的）本身都会记审计（`evidence.package.export`）。合规报表把平台证据映射到
等保2.0 和 ISO27001 控制项；PDF 渲染不可用时 `pdf` 返回 501，改用 `md`。

用 **下载公钥** 拿到的公钥离线校验证据包：

```bash
python scripts/verify_evidence_package.py evidence-<sessionId>.zip \
  --public-keys opencitadel-evidence-signing-keys.json
echo $?   # 0 通过，1 失败，2 用法错误，3 未完全可信
```

## 5. 测试演示应用

```bash
cd demo/ops-console
pip install -r requirements.txt pytest
python -m pytest -q tests
```

## 延伸阅读

- [治理](../architecture/governance.md)：审批档位与证据
- [自动化与交付物](../architecture/automation-artifacts.md)：任务、交付物、定稿
- [安全](../architecture/security.md)：出口代理与沙箱隔离
- [OpsConsole](../../demo/ops-console/README.md)：页面、路由与元素 ID
