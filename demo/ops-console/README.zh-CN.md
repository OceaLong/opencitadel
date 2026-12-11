# OpsConsole 演示工单后台

[English](README.md)

OpsConsole 是一个基于 FastAPI + Jinja2 + SQLite 的小应用，扮演内部工单与结算后台。它是被操作的目标，不属于平台本身：受治理的 Web Operator 操作它的表单（[教程 04](../../docs/tutorials/04-governed-web-operator.zh-CN.md)），退款对账场景读取它的 JSON 接口（[教程 05](../../docs/tutorials/05-refund-reconciliation-compliance.zh-CN.md)），Compose 版 Ops Collector 以 `demo-console` / `demo-console-tcp` 探测它（[教程 06](../../docs/tutorials/06-ops-patrol.zh-CN.md)）。

它没有真正的安全措施，只能在可信本地网络中配合演示数据使用。

## 数据与账号

`seed.py` 生成 `data/ops_console.db`，包含演示工单和结算台账，预期对账结果有四处差异：`MISSING_SETTLEMENT`、`AMOUNT_MISMATCH`、`DUPLICATE_REFUND`、`ORPHAN_SETTLEMENT`（`compute_expected_reconciliation`）。预置用户：

| 用户名 | 密码 |
| --- | --- |
| `agent` | `agent123` |
| `supervisor` | `super123` |

登录后设置内存会话 cookie `ops_console_session`；服务重启后会话丢失。

## 页面（需登录）

| 路径 | 用途 |
| --- | --- |
| `/login`、`/logout` | 表单登录 |
| `/tickets` | 列表，支持 `status`、`assignee`、`refund_status` 过滤 |
| `/tickets/{id}` | 详情；`POST /tickets/{id}/update` 修改状态、负责人、备注 |
| `/tickets/{id}/close` | 高风险确认页；`POST` 时必须输入 `close` |
| `/tickets/{id}/refund` | 高风险确认页；`POST` 时必须输入 `refund` |
| `/settlements` | 结算台账 |

页面带有稳定的元素 id 供浏览器自动化使用，例如 `#login-form`、`#username`、`#password`、`#btn-login`、`#btn-close-ticket`、`#btn-refund-ticket`、`#btn-confirm-close`、`#btn-confirm-refund`、`#settlement-table`。

## JSON 接口（无需登录）

| 方法 | 路径 | 返回 |
| --- | --- | --- |
| GET | `/api/tickets` | 全部工单 |
| GET | `/api/settlements` | 结算记录 |
| GET | `/api/reconciliation/expected` | 预期差异（供测试断言） |
| GET | `/health` | `{"status": "ok", "service": "ops-console"}` |
| POST | `/api/_seed/reset` | 按种子数据重建数据库 |

`/api/_seed/reset` 是不需认证、也没有环境开关的写接口。

## 运行

随主栈运行（Compose profile `demo`，`bash scripts/quickstart.sh --demo` 也会启用）：

```bash
docker compose --profile local --profile demo up -d --build ops-console
```

在 Compose 内服务名为 `ops-console:9099`，加入应用网络和沙箱网络；宿主端口为 `${OPS_CONSOLE_PORT:-9099}`。镜像在构建时预置数据库，以 UID 10001 运行；没有持久卷。

单独运行：

```bash
cd demo/ops-console
pip install -r requirements.txt
python seed.py
uvicorn app:app --host 0.0.0.0 --port 9099
```

## 测试

`tests/test_reconciliation.py` 断言预置的差异：

```bash
cd demo/ops-console
pip install -r requirements.txt pytest
python -m pytest -q tests
```
