# 仓库脚本

[English](README.md)

在仓库根目录运行的运维、测试与文档脚本，大部分由 `make` 目标封装。

## 脚本

| 脚本 | Make 目标 | 用途 |
| --- | --- | --- |
| [`quickstart.sh`](quickstart.sh) | `make quickstart` | 创建或复用 `.env`，构建沙箱镜像，启动 Compose 并等待就绪；`--demo` 追加 `local,patrol,demo` profile 并运行 `python -m app.seed_demo` |
| [`configure-local.sh`](configure-local.sh) | `make configure` | 生成带密钥的 `.env` 但不启动容器；被 `quickstart.sh` source |
| [`backup.sh`](backup.sh) | | 在停写状态下备份本地 Compose 的 PostgreSQL 与内置 MinIO，生成带哈希的 manifest |
| [`verify-backup.sh`](verify-backup.sh) | | 离线校验备份 manifest 与各文件 |
| [`restore.sh`](restore.sh) | | 恢复演练：恢复到全新数据卷和隔离的 PostgreSQL 容器 |
| [`backup_tool.py`](backup_tool.py) | | 上述三个备份脚本的实现（标准库 + Docker CLI） |
| [`verify_evidence_package.py`](verify_evidence_package.py) | | 离线校验证据包 ZIP：基于可信公钥的 Ed25519 签名、可选 HMAC、逐成员 SHA-256、可选 RFC 3161 / 透明日志锚定 |
| [`run-acceptance-e2e.sh`](run-acceptance-e2e.sh) | `make acceptance-e2e` | 本地全栈验收；执行 `python -m scripts.acceptance.runner` |
| [`acceptance/`](acceptance/) | | 验收运行背后的 runner、证据 manifest、容量与故障辅助代码；`compose.loopback.yml` 把宿主端口绑定到回环地址 |
| [`run-patrol-fixtures.sh`](run-patrol-fixtures.sh) | `make test-patrol-fixtures` | 创建一次性 kind 集群，回放 `demo/patrol/fixtures/` 中的 Ops Patrol 夹具并评分 |
| [`score_patrol_fixtures.py`](score_patrol_fixtures.py) | | 写出夹具实测评分，由 runner 调用 |
| [`drive_remediation_fixture.py`](drive_remediation_fixture.py) | | 不依赖 LLM 的 21 号夹具（Actuator 修复）驱动器，在 `PATROL_RUN_REMEDIATION_FIXTURE=true` 时使用 |
| [`seed_execution_visualization.py`](seed_execution_visualization.py) | | 容量工具使用的确定性容量夹具构建 |
| [`execution_capacity/`](execution_capacity/) | `make test-capacity` | 容量来源、实时负载与参考机证据工具，自带测试 |
| [`check-docs.sh`](check-docs.sh) | | CI 使用的文档检查：中英文成对与篇幅比例、索引覆盖、链接可达、图片引用、禁用术语、环境模板一致性 |
| [`tests/`](tests/) | | 备份工具、quickstart、Nginx 渲染与证据校验器的单元测试（CI：`cd api && uv run python -m unittest discover -s ../scripts/tests`），以及在运行中栈上执行的 `egress_allowlist_check.sh`、`mcp_runner_compose_check.sh` |

## Quickstart 与配置

`quickstart.sh` 需要 Docker、Compose v2 和运行中的 daemon。它从不覆盖已存密钥；已有
`.env` 若不含任何安装密钥会被拒绝。`make configure` 不依赖 Docker 即可准备 `.env`。
具体行为、生成的密钥与网关推导规则见 [部署](../docs/operations/deployment.zh-CN.md#快速开始)。

## 备份与恢复

```bash
bash scripts/backup.sh [backups/<name>]
bash scripts/verify-backup.sh backups/<name>
bash scripts/restore.sh backups/<name> restore_<target>
```

只支持内置 MinIO 后端。备份期间会停止应用服务。恢复是一次演练，结束状态为
`payload_verified`，且 `application_smoke_verified: false`。详见
[部署：备份与恢复](../docs/operations/deployment.zh-CN.md#备份与恢复compose)。

## 证据包校验

```bash
python scripts/verify_evidence_package.py package.zip --public-keys keys.json [--tsa-root tsa-root.pem]
```

`keys.json` 是 `GET /api/compliance/signing-keys` 所返回签名公钥的存档副本。设置
`AUDIT_SIGNING_KEY` 可同时校验 HMAC 签名。退出码：`0` 校验通过，`1` 某项检查失败，
`2` 用法错误或可信输入不可用，`3` 未完全可信（只用了包内公钥，或锚定无法离线验证）。

## 验收与 Patrol 夹具

两者都只在本地运行，不在 CI 中执行。

```bash
make acceptance-e2e
./scripts/run-acceptance-e2e.sh --disposable
make test-patrol-fixtures
```

验收 runner 独占一个唯一的 Compose 项目和 run id，只删除带有其精确标签的资源；见
[E2E](../e2e/README.zh-CN.md)。

`run-patrol-fixtures.sh` 需要 `kind`、`kubectl` 和 Docker。它创建
`kind-opencitadel-patrol-<时间戳>` 集群（节点镜像 `PATROL_KIND_NODE_IMAGE`，默认
`kindest/node:v1.35.0`），拒绝任何不以 `kind-opencitadel-patrol-` 开头的 context，用
服务端 dry run 校验夹具，只读回放 01–20 号夹具，结束后删除集群（设置
`PATROL_KEEP_DEMO_CLUSTER=true` 则保留）。`PATROL_RUN_REMEDIATION_FIXTURE=true` 时还会
构建 Actuator 并运行 21 号夹具。不要把夹具清单应用到共享集群。见
[Ops Patrol 故障实验室](../demo/patrol/README.zh-CN.md)。

## 文档检查

```bash
./scripts/check-docs.sh
```

修改文档后运行；CI 的 "Documentation checks" job 也会执行。它要求
`docs/architecture`、`docs/operations`、`docs/tutorials` 下每篇文档和清单内每个模块 README
都有中英文成对版本（`docs/` 下中文行数不少于英文的 60%）、`docs/README.md` /
`docs/README.zh-CN.md` 链接到对应语言的所有文档、相对链接与图片可达、图示只有 PNG 且都被引用、
不出现已移除的术语，并且 `.env.example` / `.env.e2e` / 配置参考保持一致。

## 相关文档

- [部署](../docs/operations/deployment.zh-CN.md)
- [10 分钟自托管](../docs/tutorials/01-self-host-10-minutes.zh-CN.md)
- [E2E 验收](../e2e/README.zh-CN.md)
- [部署脚本](../deploy/scripts/README.zh-CN.md)
