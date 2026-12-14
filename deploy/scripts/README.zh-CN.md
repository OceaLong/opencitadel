# 部署脚本

[English](README.md)

用于运行 OpenCitadel Compose 栈的单台 Ubuntu 服务器的主机准备脚本。它们只修改或
检查宿主机，不改动 Compose 服务、容器资源限制或 Runtime Policy。

## 脚本

| 脚本 | 用途 |
| --- | --- |
| [`host-tune.sh`](host-tune.sh) | 设置 sysctl、swap 与 Docker 日志轮转（需 root） |
| [`verify-host-health.sh`](verify-host-health.sh) | 生成内存、swap、`vmstat` 与容器占用的文本快照 |

## `host-tune.sh`

面向 16 GB 单节点主机编写，可重复执行，内容如下：

| 范围 | 变更 |
| --- | --- |
| `/etc/sysctl.conf` | `net.core.somaxconn = 65535`、`net.ipv4.tcp_max_syn_backlog = 65535`、`vm.swappiness = 10`，随后 `sysctl -p` |
| Swap | 创建并启用大小为 `SWAP_SIZE_GB`（默认 `4`）GiB 的 `SWAP_FILE`（默认 `/swapfile`），写入 `/etc/fstab`；已启用则跳过。文件已存在但未启用时会重新 mkswap 并启用，但不写入 `/etc/fstab` |
| `/etc/docker/daemon.json` | 合并 `log-driver: json-file`（未设置时）与 `log-opts` 的 `max-size: 100m`、`max-file: 3`；文件不存在则创建 |
| Docker | daemon 处于运行状态时重启它，运行中的容器也会随之重启 |

请在维护窗口内执行。

## `verify-host-health.sh`

```bash
bash deploy/scripts/verify-host-health.sh [phase]   # phase 默认为 "snapshot"
```

输出到 `${OUT_DIR:-/tmp/opencitadel-health}/health-<phase>-<UTC 时间戳>.txt`，内容包括
`free -h`、`swapon --show`、`vmstat 1 5`、`docker stats --no-stream`、
`opencitadel-sandbox-*` 容器列表和 `vm.swappiness`。只记录数据，不做容量判断。

## 常见顺序

```bash
bash deploy/scripts/verify-host-health.sh before
sudo bash deploy/scripts/host-tune.sh
bash deploy/scripts/verify-host-health.sh after
```

对比两份文件：调优后正常负载下 `vmstat` 的 `si`/`so` 应保持为 0。

## 相关文档

- [部署](../../docs/operations/deployment.zh-CN.md)
