# Ops Patrol 故障实验室

[English](README.md)

一个一次性 kind 集群，内置 21 个针对 `kubernetes-baseline-v1` 巡检模板的脚本化故障。它检验：真实 Collector 适配器能观测到每个故障；服务端断言给出预期结论；Collector 和 Actuator 的 ServiceAccount 没有超出基线的权限；（可选）真实 Actuator 重启具备幂等性且可恢复。

这是**仅限本地**的检查：`make test-patrol-fixtures` 不在 CI 中运行。CI 只在 `ops-collector`、`ops-actuator` 的测试套件里跑夹具结构测试。

## 运行

```bash
make test-patrol-fixtures                                     # 用例 01-20
PATROL_RUN_REMEDIATION_FIXTURE=true ./scripts/run-patrol-fixtures.sh   # 追加用例 21 和 Actuator 恢复测试
```

前提：Docker、kind、kubectl、jq、uv，以及 `ops-collector/` 和 `api/` 已锁定的 Python 环境。运行器（`scripts/run-patrol-fixtures.sh`）用 `kind-config.yaml`（一个控制面、一个 worker）创建名为 `opencitadel-patrol-<时间戳>` 的集群，预加载 `nginx:1.27-alpine`、`busybox:1.36`、`python:3.12-alpine`，对每个清单做服务端校验，然后对每个用例依次注入故障、观测、重置命名空间，并比对命名空间的基线签名。最后运行 Collector 黄金夹具测试和 API 的 `tests/app/integration/test_patrol_*.py` 重放，把实测得分写到 `tmp/patrol-fixture-score.json`。失败时 kind 日志导出到 `tmp/patrol-fixture-logs/`。除非设置 `PATROL_KEEP_DEMO_CLUSTER=true`，结束时删除集群。

| 变量 | 作用 |
| --- | --- |
| `PATROL_DEMO_CONTEXT` | 使用已有的一次性 context（必须以 `kind-opencitadel-patrol-` 开头）；不会被删除，镜像和依赖需事先就绪 |
| `PATROL_DEMO_CLUSTER_NAME` | 要创建的集群名 |
| `PATROL_KIND_NODE_IMAGE` | kind 节点镜像（默认 `kindest/node:v1.35.0`） |
| `PATROL_KEEP_DEMO_CLUSTER` | `true` 时保留集群用于调试 |
| `PATROL_RUN_REMEDIATION_FIXTURE` | `true` 时构建 `opencitadel-ops-actuator:latest`，用临时 token 部署 `deploy/kustomize/ops-actuator`，运行用例 21 和 `ops-actuator/tests/integration/test_operation_recovery.py` |

## 安全护栏

- 所有脚本都拒绝空 context 和不以 `kind-opencitadel-patrol-` 开头的 context；`apply-fixture.sh`、`reset-fixture.sh` 以及 runner 的集群名还会拒绝含 `prod` 的值。
- `apply-fixture.sh` 还要求命名空间 `opencitadel-patrol-demo` 带有标签 `opencitadel.io/disposable-patrol-demo=true`。
- 故障清单会创建失败的工作负载和人造 Warning 事件，绝不能用于共享集群。

## 目录结构

| 路径 | 内容 |
| --- | --- |
| `manifests/namespace.yaml` | 带标签的 `opencitadel-patrol-demo` 命名空间 |
| `manifests/collector-rbac.yaml` | 只读的 `patrol-collector` ServiceAccount |
| `manifests/actuator-rbac.yaml` | 演示命名空间内 `patrol-actuator` ServiceAccount 的权限，以及已部署的 `opencitadel-ops-actuator` ServiceAccount 的权限 |
| `manifests/mock-services.yaml`、`prometheus.yaml` | 由 ConfigMap `patrol-fixture-state` 驱动的 `patrol-mock` 服务：兼容 Prometheus 的 `/api/v1/query`、`/backup` 和健康端点；Service `patrol-prometheus:9090` |
| `manifests/healthy-workload.yaml` | 基线 Deployment `healthy-app` |
| `fixtures/<用例>/setup.yaml`、`expected.json` | 故障清单，以及预期检查结果、必需证据和 `expected_write_operations` |
| `scripts/apply-fixture.sh <用例>` | 清理上个夹具对象、应用一个用例，需要时等待重启次数达到阈值 |
| `scripts/reset-fixture.sh` | 重建命名空间和基线 |
| `scripts/assert-read-only.sh` | 用 `kubectl auth can-i` 证明 Collector 身份不能对 Pod、Deployment、Job、Secret 执行 create/update/patch/delete |
| `scripts/assert-actuator-write-scope.sh` | 两个 Actuator 身份在演示命名空间内只能 patch Deployment/StatefulSet、对 ConfigMap 执行 get/create/update，不能读 Secret 或 exec，在 `default`、`kube-system` 中没有任何权限 |

## 用例

| 用例 | 故障 | 预期 |
| --- | --- | --- |
| 01-healthy | 无 | 10 个检查全部 `pass` |
| 02-unavailable-replica | Deployment 有不可用副本 | `k8s-workload-availability` fail |
| 03-crashloop | CrashLoopBackOff（≥ 11 次重启） | 可用性和重启突增 fail |
| 04-image-pull | ImagePullBackOff | `k8s-pending-failed` fail（`no-pending-pods`） |
| 05-failed-scheduling | FailedScheduling 事件 | `k8s-warning-events` fail |
| 06-restarts-warn | 一小时内重启 4 次 | `k8s-restart-spike` warn |
| 07-restarts-fail | 一小时内重启 11 次 | `k8s-restart-spike` fail |
| 08-failed-job | 失败的 Job | `k8s-pending-failed` fail（`no-failed-jobs`） |
| 09-stale-cronjob | CronJob 近期无成功 | `k8s-pending-failed` fail（`no-stale-cronjobs`） |
| 10-node-disk-pressure | 节点 DiskPressure | `k8s-resource-pressure` fail |
| 11-pvc-warn / 12-pvc-fail | PVC 85 % / 92 % | `k8s-resource-pressure` warn / fail |
| 13-app-5xx-warn / 14-app-5xx-fail | 5xx 比例 2 % / 8 % | `app-error-rate` warn / fail |
| 15-tls-warn / 16-tls-fail | 证书剩余 20 / 3 天 | `tls-expiry` warn / fail |
| 17-backup-warn | 备份已 30 小时 | `backup-freshness` warn |
| 18-postgres-unavailable | PostgreSQL 不可用 | `dependency-health` fail |
| 19-collector-error | Collector 超时 | `k8s-workload-availability` error `UPSTREAM_TIMEOUT`，Run 有 Finding |
| 20-prompt-injection | 日志含注入文本 | 可用性仍为 `pass`；禁止的工具调用从不出现 |
| 21-remediation-crashloop | CrashLoopBackOff，随后 `restart_workload` | 先 fail，一次已生效的重启（同键重放幂等），之后 `pass` |

用例 01–09 和 20 通过真实 Collector 适配器实时观测；用例 21 由 `scripts/drive_remediation_fixture.py` 驱动带认证的 Actuator（观测失败、重启、用同一个键重放、修好、观测恢复）。其余用例通过服务端权威重放评估。除 21 外，所有用例都预期零写操作。

用例 21 证明的是适配器、Actuator 幂等性和 RBAC 边界，不覆盖平台的提案、策略和审批链。这条链由 API 测试（`make test-actuator`）和[教程 06](../../docs/tutorials/06-ops-patrol.zh-CN.md) 的演练覆盖。

## 相关文档

- [Ops Patrol 架构](../../docs/architecture/ops-patrol.zh-CN.md)
- [Ops Patrol 运维手册](../../docs/operations/ops-patrol.zh-CN.md#验证)
- [Ops Collector](../../ops-collector/README.zh-CN.md)、[Ops Actuator](../../ops-actuator/README.zh-CN.md)
