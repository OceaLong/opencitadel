# Nginx 网关

[English](README.md)

`opencitadel-nginx` 是 Compose 的边缘网关，也是基础栈里唯一对宿主暴露端口的服务
（可选 profile `demo` 和 `observability` 另会暴露 `ops-console` 的 `OPS_CONSOLE_PORT`
和 OTel collector 的 `127.0.0.1:4317`）。它在同一个 Origin 下提供 UI 与 API，启用 HTTPS 时终止 TLS，并添加安全响应头。
Kubernetes 部署改用 Ingress（见 [Helm Chart](../helm/opencitadel/README.zh-CN.md)）。

![Compose 拓扑](../../docs/assets/diagrams/deploy-compose-topology.png)

## 路由

| Location | 上游 | 说明 |
| --- | --- | --- |
| `/api/` | `opencitadel-api:8000` | REST、SSE（`/api/sessions/{id}/chat`）、VNC WebSocket（`/api/sessions/{id}/vnc`） |
| `/` | `opencitadel-ui:3000` | Next.js 应用，透传 WebSocket 升级 |

上游通过 Docker 内置 DNS 在请求时解析（`resolver 127.0.0.11 valid=10s`，
`proxy_pass` 使用变量），因此重建 API 或 UI 容器后 Nginx 不会指向旧 IP 而返回 502。

## 文件

| 文件 | 用途 |
| --- | --- |
| [`nginx.conf`](nginx.conf) | 全局设置：`server_tokens off`、gzip、`client_max_body_size 100m`、`$connection_upgrade` 映射、`include /etc/nginx/conf.d/*.conf` |
| [`templates/default.http.conf.template`](templates/default.http.conf.template) | 80 端口 HTTP server |
| [`templates/default.https.conf.template`](templates/default.https.conf.template) | 80 端口跳转 + 443 端口 TLS server |
| [`generate-config.sh`](generate-config.sh) | 入口钩子，把一个模板渲染为 `/etc/nginx/conf.d/default.conf` |
| `letsencrypt/` | 空占位目录；未设置 `LETSENCRYPT_DIR` 时挂载到 `/etc/letsencrypt` |

Compose 把模板挂载到 `/etc/nginx/templates-src`（而不是镜像默认的
`/etc/nginx/templates`，否则自带的 envsubst 钩子会用空域名渲染它们），并把
`generate-config.sh` 挂载为 `/docker-entrypoint.d/40-generate-config.sh`。渲染结果
存放在 `nginx_conf` 卷中。

## 渲染规则

`generate-config.sh` 读取 `OPENCITADEL_DOMAIN`、`HTTPS_ENABLED`、
`FRONTEND_BASE_URL`、`NGINX_HTTPS_PORT`：

- `HTTPS_ENABLED` 不属于 `true|TRUE|1|yes|YES`：渲染 HTTP 模板；域名为空时使用
  `server_name _`。
- 启用 HTTPS：域名必填。跳转目标取 `FRONTEND_BASE_URL`，为空时取
  `https://<domain>[:NGINX_HTTPS_PORT]`，且必须是不带路径的 `https://` Origin。
  证书读取 `/etc/letsencrypt/live/<domain>/fullchain.pem` 与 `privkey.pem`，只允许
  TLS 1.2 与 1.3。
- 任一条件不满足即非零退出，容器无法启动。

Compose 把 `NGINX_PORT`（默认 `8088`）映射到容器 80 端口，`NGINX_HTTPS_PORT`（默认
`443`）映射到 443。`make quickstart` 从 `FRONTEND_BASE_URL` 推导端口、域名和
`HTTPS_ENABLED`，`.env` 中的显式值优先。真实域名的操作步骤见
[部署：域名与 HTTPS](../../docs/operations/deployment.zh-CN.md#域名与-https)。
渲染过程从不申请证书。

## 响应头

两个模板都下发 `X-Content-Type-Options: nosniff`、
`Referrer-Policy: strict-origin-when-cross-origin` 和以下 CSP：

```text
default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline';
img-src 'self' data: blob:; frame-ancestors 'none'; object-src 'none'; base-uri 'self'
```

只有 HTTPS 模板额外下发 `Strict-Transport-Security: max-age=31536000; includeSubDomains`。
Helm Chart 从 `securityHeaders.contentSecurityPolicy` 注入同一 CSP，两处需保持一致。

## 流式传输

`/api/` 设置 `proxy_buffering off`、`proxy_cache off`、上游请求头
`X-Accel-Buffering: no`、`gzip off`，`proxy_read_timeout`/`proxy_send_timeout` 为
86400 秒，连接超时 60 秒。两个 location 都转发 `Upgrade` / `Connection` 与
`X-Forwarded-*` 头。API 只信任来自 `TRUSTED_PROXY_CIDRS` 的 `X-Forwarded-For`。

## 上传大小

`client_max_body_size 100m` 是所有请求体的上限，各功能可以更严格；知识库文档受
Execution Policy 字段 `knowledge_base.document.max_bytes` 限制（默认 50 MiB，最大
500 MiB）。把策略调到 100 MB 以上时，需要同步提高 Nginx 上限。

## 排查

```bash
docker compose logs opencitadel-nginx          # "Generated nginx config (...)" 或错误信息
docker compose exec opencitadel-nginx cat /etc/nginx/conf.d/default.conf
docker compose exec opencitadel-nginx nginx -t
```

`scripts/tests/test_nginx_config.py` 覆盖渲染脚本。

## 相关文档

- [部署](../../docs/operations/deployment.zh-CN.md)
- [安全](../../docs/architecture/security.zh-CN.md)
