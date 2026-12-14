# Nginx Gateway

[中文](README.zh-CN.md)

`opencitadel-nginx` is the Compose edge gateway and the only base-stack service
that publishes host ports (the optional `demo` and `observability` profiles add
`ops-console` on `OPS_CONSOLE_PORT` and the OTel collector on `127.0.0.1:4317`).
It serves the UI and the API under one origin, terminates TLS when HTTPS is enabled, and adds security headers.
Kubernetes deployments use an Ingress instead (see the
[Helm chart](../helm/opencitadel/README.md)).

![Compose topology](../../docs/assets/diagrams/deploy-compose-topology.png)

## Routing

| Location | Upstream | Notes |
| --- | --- | --- |
| `/api/` | `opencitadel-api:8000` | REST, SSE (`/api/sessions/{id}/chat`), VNC WebSocket (`/api/sessions/{id}/vnc`) |
| `/` | `opencitadel-ui:3000` | Next.js application, WebSocket upgrade passed through |

Upstreams are resolved at request time through Docker's embedded DNS
(`resolver 127.0.0.11 valid=10s`) with variables in `proxy_pass`, so recreating
the API or UI container does not leave Nginx pointing at a stale IP (502).

## Files

| File | Purpose |
| --- | --- |
| [`nginx.conf`](nginx.conf) | Global settings: `server_tokens off`, gzip, `client_max_body_size 100m`, the `$connection_upgrade` map, `include /etc/nginx/conf.d/*.conf` |
| [`templates/default.http.conf.template`](templates/default.http.conf.template) | HTTP server on port 80 |
| [`templates/default.https.conf.template`](templates/default.https.conf.template) | Port 80 redirect plus TLS server on 443 |
| [`generate-config.sh`](generate-config.sh) | Entrypoint hook that renders one template into `/etc/nginx/conf.d/default.conf` |
| `letsencrypt/` | Empty placeholder mounted at `/etc/letsencrypt` unless `LETSENCRYPT_DIR` is set |

Compose mounts the templates at `/etc/nginx/templates-src` (not the image's
default `/etc/nginx/templates`, whose stock envsubst hook would render them
with an empty domain) and mounts `generate-config.sh` as
`/docker-entrypoint.d/40-generate-config.sh`. The rendered file lives in the
`nginx_conf` volume.

## Rendering rules

`generate-config.sh` reads `OPENCITADEL_DOMAIN`, `HTTPS_ENABLED`,
`FRONTEND_BASE_URL` and `NGINX_HTTPS_PORT`:

- `HTTPS_ENABLED` not in `true|TRUE|1|yes|YES`: render the HTTP template; an
  empty domain becomes `server_name _`.
- HTTPS enabled: the domain is required. The redirect target is
  `FRONTEND_BASE_URL`, or `https://<domain>[:NGINX_HTTPS_PORT]` when it is empty,
  and must be a plain `https://` origin. Certificates are read from
  `/etc/letsencrypt/live/<domain>/fullchain.pem` and `privkey.pem`; TLS 1.2 and
  1.3 only.
- Any violation exits nonzero and the container does not start.

Compose maps `NGINX_PORT` (default `8088`) to container port 80 and
`NGINX_HTTPS_PORT` (default `443`) to 443. `make quickstart` derives port,
domain and `HTTPS_ENABLED` from `FRONTEND_BASE_URL`; explicit values in `.env`
win. The procedure for a real domain is in
[Deployment: Domain and HTTPS](../../docs/operations/deployment.md#domain-and-https).
Rendering never obtains certificates.

## Headers

Both templates send `X-Content-Type-Options: nosniff`,
`Referrer-Policy: strict-origin-when-cross-origin` and this CSP:

```text
default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline';
img-src 'self' data: blob:; frame-ancestors 'none'; object-src 'none'; base-uri 'self'
```

Only the HTTPS template adds `Strict-Transport-Security: max-age=31536000; includeSubDomains`.
The Helm chart injects the same CSP from `securityHeaders.contentSecurityPolicy`;
keep the two in sync.

## Streaming

`/api/` sets `proxy_buffering off`, `proxy_cache off`, the upstream header
`X-Accel-Buffering: no`, `gzip off`, `proxy_read_timeout`/`proxy_send_timeout`
86400 s and a 60 s connect timeout. Both locations forward `Upgrade` /
`Connection` and `X-Forwarded-*` headers. The API trusts `X-Forwarded-For`
only from `TRUSTED_PROXY_CIDRS`.

## Upload size

`client_max_body_size 100m` is the ceiling for every request body. Features can
be stricter; knowledge-base documents are limited by the Execution Policy field
`knowledge_base.document.max_bytes` (default 50 MiB, maximum 500 MiB). Raise the
Nginx limit if you raise the policy above 100 MB.

## Troubleshooting

```bash
docker compose logs opencitadel-nginx          # "Generated nginx config (...)" or the error
docker compose exec opencitadel-nginx cat /etc/nginx/conf.d/default.conf
docker compose exec opencitadel-nginx nginx -t
```

`scripts/tests/test_nginx_config.py` covers the rendering script.

## Related

- [Deployment](../../docs/operations/deployment.md)
- [Security](../../docs/architecture/security.md)
