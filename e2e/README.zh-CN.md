# 全栈验收（E2E）

[English](README.md)

`e2e/` 是 Playwright 产品测试集，通过公开 UI 与 API 驱动真实的 OpenCitadel 栈：身份、
推理控制面、Runtime Policy、知识库、带 SSE 的 Agent/Ask 执行、审批、动态沙箱、评估、
分析、导出、Ops Patrol 与清理。它不需要外部模型 key：推理由确定性夹具服务提供，并通过
正常的控制面注册。

该测试集**只在本地运行**，不在 CI 中执行；请在发版前或改动执行、沙箱、部署行为时运行。

## 运行

在仓库根目录：

```bash
make acceptance-e2e                                   # 即 ./scripts/run-acceptance-e2e.sh
./scripts/run-acceptance-e2e.sh --disposable          # 同时删除本次运行的数据卷
./scripts/run-acceptance-e2e.sh --playwright-project patrol-admin --disposable
./scripts/run-acceptance-e2e.sh --phase1-browser --disposable
./scripts/run-acceptance-e2e.sh --phase2-context --disposable
```

`scripts/run-acceptance-e2e.sh` 用 API 虚拟环境（或 `uv run --project api`）执行
`python -m scripts.acceptance.runner`。runner（`scripts/acceptance/runner.py`）：

1. 分配唯一的 Compose 项目、run id、产品命名空间和沙箱名前缀（可用
   `--compose-project-name` / `--run-id` 覆盖）。
2. 以 `.env.e2e` 和 profile `local`、`demo`、`patrol`、`acceptance` 启动
   `docker-compose.yml` 加 `scripts/acceptance/compose.loopback.yml`（宿主端口只绑定
   `127.0.0.1`），等待就绪（`--readiness-timeout-seconds`，默认 300）。
3. 按依赖顺序运行 `playwright.config.ts` 中的 Playwright 项目。
4. 把证据写到 `tmp/acceptance/<run-id>/`（`--evidence-root` 必须位于
   `tmp/acceptance` 之下）。
5. 只清理带本次运行归属标签的资源（`--shutdown-timeout-seconds`，默认 45）。

`--playwright-project`（可重复）用于调试时选择项目；这类运行标记为 partial，不算发版
结论。`--phase1-browser` 与 `--phase2-context` 运行聚焦的执行证据集
（`phase1-manifest.json`、`phase2-context-manifest.json`），不能与其他选择组合。
`--fault playwright|readiness` 只用于测试 runner 自身的失败处理。

SIGINT/SIGTERM 会中断 runner 拥有的命令进程组，5 秒宽限后强制 kill。本次运行记为
interrupted，绝不算通过，清理仍会执行。

## 项目

| 项目 | 依赖 | Spec |
| --- | --- | --- |
| `bootstrap` | 无 | `bootstrap.setup.ts`：管理员登录、夹具推理 Endpoint、模型与绑定 |
| `identity` | bootstrap | `identity.spec.ts`：登录/登出、团队、邀请、工作区隔离、匿名拒绝 |
| `control-plane` | bootstrap | `control-plane.spec.ts`：推理 Endpoint/模型/探测/绑定/能力，Runtime Policy 编辑/历史/恢复 |
| `resources` | control-plane | `resources.spec.ts`：仅关键词检索的知识库构建、发布、置顶、部分失败文档 |
| `patrol-admin` | control-plane | `patrol-admin.spec.ts`、`web-operator.spec.ts` |
| `execution` | bootstrap、control-plane、resources、patrol-admin | `execution.spec.ts`、`execution-workbench.spec.ts`、`evaluations.spec.ts`、`execution-analysis.spec.ts`、`evaluation-governance.spec.ts`、`long-running-context.spec.ts`（单 worker） |
| `cleanup` | bootstrap 的 teardown | `cleanup.setup.ts` |

各项目必需的验收 id 列在 `scripts/acceptance/manifest.py`，并按
`contracts/acceptance-evidence.schema.json` 校验。零跳过 reporter（`reporters/`）在
必需 id 缺失、重复、跳过、中断或失败时判定失败。

另有几个配置覆盖更窄的检查：`artifact-preview.config.ts`、`analysis-native.config.ts`、
`phase1.config.ts`、`phase2-context.config.ts`，以及 `meta/playwright.config.ts`
（测试集自身辅助代码的测试，用 `npm run test:meta` 运行）。

## 严格消费者与容量

对未被取消的完整运行和 `execution` 运行，runner 会校验本次运行产生的原生严格报告与恢复
回执，然后运行 `api/tests/app/integration/test_execution_visualization_closed_loop.py`
中的 6 个测试，保留 `strict-pytest.xml`，要求 6 个全部通过且零跳过。该文件依赖这个
生产者，因此 `make test-api` 与 CI 的 API job 都排除它。

完整运行和 `execution` 运行还会检查 AC21 参考容量证据，需要
`ACCEPTANCE_CAPACITY_REPORT` 与 `ACCEPTANCE_CAPACITY_FIXTURE_MANIFEST`。CLI 目前不会
构造校验器所需的私有离线证明上下文，所以即使所有产品项目都通过，AC21 仍会失败并使命令
以非零状态退出。请依据各项目结果和严格消费者判断产品覆盖，不要用更小的报告替代。容量
工具位于 `scripts/execution_capacity/`（`make test-capacity`）。

## 确定性推理

`fixtures/inference-provider/` 是一个小型 OpenAI 兼容服务，响应是请求的确定性函数。
它只以 `acceptance-inference` 运行在 Compose `acceptance` profile 中：仅内部网络、
非 root、只读文件系统、去掉全部 capability，不持有数据库、存储、OAuth 或 Docker 凭据。
它从不进入 Helm、quickstart 或发布镜像。

## 证据与清理

每次运行写出 `manifest.json`，以及日志（`logs/stack.log`）、JUnit、Playwright JSON、
失败时的 trace 与截图、镜像 digest、迁移 head、服务健康与重启、沙箱生命周期和残留计数。
失败时先看 manifest 中的 `failure_reason`。

归属判断要求所有适用标签一致：`com.docker.compose.project=<project>`、
`com.opencitadel.acceptance.project=<project>`、`com.opencitadel.acceptance.run=<run-id>`；
动态沙箱还需带 `opencitadel.io/sandbox=true` 和本次运行的名称前缀。容器、网络和沙箱总会
被清理。不带 `--disposable` 时保留数据卷与产品历史供排查并写入报告；带上时本次运行的
数据卷必须清零。产品按设计保留的已发布历史（例如固定到团队的已发布评估录制）记为保留
而不是删除。runner 从不使用宽泛的 Docker prune，也不要用它替代 runner。

## 直接使用 Playwright

仅用于针对 runner 已准备好的栈调试；它不提供隔离、bootstrap、证据校验或清理：

```bash
cd e2e
npm ci
npx playwright install chromium
npm test                # 或：npm run test:headed、test:list、test:meta、
                        #     test:artifact-preview、test:analysis-native
```

## 相关文档

- [仓库脚本](../scripts/README.zh-CN.md)
- [部署](../docs/operations/deployment.zh-CN.md)
- [Ops Patrol 运维](../docs/operations/ops-patrol.zh-CN.md)
