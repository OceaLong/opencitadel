{{- define "opencitadel.fullname" -}}
{{- printf "%s" .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
Selector labels：component + release instance。带上 instance 后同 namespace
安装两个 release 时，各自的 Deployment/Service/NetworkPolicy 不再互抢对方
的 Pod。用法：
  {{ include "opencitadel.selectorLabels" (dict "root" $ "component" "api") }}
*/}}
{{- define "opencitadel.selectorLabels" -}}
app.kubernetes.io/component: {{ .component }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
{{- end -}}

{{/*
镜像引用：tag 留空时回退到 Chart.appVersion。用法：
  image: {{ include "opencitadel.image" (dict "root" $ "image" .Values.image.api) }}
*/}}
{{- define "opencitadel.image" -}}
{{- printf "%s:%s" .image.repository (.image.tag | default .root.Chart.AppVersion) -}}
{{- end -}}

{{/*
Sandbox image env. 显式 .Values.env.SANDBOX_IMAGE 优先；留空时由
.Values.image.sandbox 推导（tag 空则回退 Chart.appVersion）。
*/}}
{{- define "opencitadel.sandboxImage" -}}
{{- if .Values.env.SANDBOX_IMAGE -}}
{{- .Values.env.SANDBOX_IMAGE -}}
{{- else -}}
{{- include "opencitadel.image" (dict "root" . "image" .Values.image.sandbox) -}}
{{- end -}}
{{- end -}}

{{/*
mcp-runner image: mcpRunner.image, else image.mcpRunner (tag 空回退 Chart.appVersion).
*/}}
{{- define "opencitadel.mcpRunnerImage" -}}
{{- $runner := .Values.mcpRunner | default dict -}}
{{- if $runner.image -}}
{{- $runner.image -}}
{{- else -}}
{{- include "opencitadel.image" (dict "root" . "image" .Values.image.mcpRunner) -}}
{{- end -}}
{{- end -}}

{{- define "opencitadel.postgresHost" -}}
{{- if .Values.env.POSTGRES_HOST -}}
{{- .Values.env.POSTGRES_HOST -}}
{{- else if .Values.postgresql.enabled -}}
{{- printf "%s-postgres" (include "opencitadel.fullname" .) -}}
{{- else -}}
{{- fail "env.POSTGRES_HOST is required when postgresql.enabled=false" -}}
{{- end -}}
{{- end -}}

{{- define "opencitadel.redisHost" -}}
{{- if .Values.env.REDIS_HOST -}}
{{- .Values.env.REDIS_HOST -}}
{{- else if .Values.redis.enabled -}}
{{- printf "%s-redis" (include "opencitadel.fullname" .) -}}
{{- else -}}
{{- fail "env.REDIS_HOST is required when redis.enabled=false" -}}
{{- end -}}
{{- end -}}

{{- define "opencitadel.minioEndpoint" -}}
{{- if .Values.env.MINIO_ENDPOINT -}}
{{- .Values.env.MINIO_ENDPOINT -}}
{{- else if .Values.minio.enabled -}}
{{- printf "%s-minio:9000" (include "opencitadel.fullname" .) -}}
{{- else -}}
{{- if eq (include "opencitadel.storageProvider" .) "minio" -}}
{{- fail "env.MINIO_ENDPOINT is required for external MinIO" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "opencitadel.postgresUser" -}}
{{- .Values.env.POSTGRES_USER | default .Values.postgresql.user -}}
{{- end -}}

{{- define "opencitadel.postgresDatabase" -}}
{{- .Values.env.POSTGRES_DB | default .Values.postgresql.database -}}
{{- end -}}

{{- define "opencitadel.storageProvider" -}}
{{- if .Values.env.STORAGE_PROVIDER -}}
{{- .Values.env.STORAGE_PROVIDER -}}
{{- else if and .Values.env.COS_REGION .Values.env.COS_BUCKET -}}
cos
{{- else if .Values.minio.enabled -}}
minio
{{- else -}}
cos
{{- end -}}
{{- end -}}

{{- define "opencitadel.publicUrl" -}}
{{- $origin := .Values.env.FRONTEND_BASE_URL | default .Values.publicUrl -}}
{{- $production := eq (lower (.Values.env.ENV | default "production")) "production" -}}
{{- if not $origin -}}
{{- if and .Values.ingress.enabled .Values.ingress.host -}}
{{- $scheme := "http" -}}
{{- if or $production .Values.ingress.tls -}}{{- $scheme = "https" -}}{{- end -}}
{{- $origin = printf "%s://%s" $scheme .Values.ingress.host -}}
{{- else if $production -}}
{{- fail "Set publicUrl, env.FRONTEND_BASE_URL, or an enabled ingress.host to the real production HTTPS origin" -}}
{{- else -}}
{{- $origin = "http://localhost:8088" -}}
{{- end -}}
{{- end -}}
{{- $url := urlParse $origin -}}
{{- if or (not (has $url.scheme (list "http" "https"))) (not $url.host) $url.userinfo $url.query $url.fragment (and $url.path (ne $url.path "/")) -}}
{{- fail "publicUrl / env.FRONTEND_BASE_URL must be an HTTP(S) origin without credentials, path, query, or fragment" -}}
{{- end -}}
{{- if and $production (ne $url.scheme "https") -}}
{{- fail "Production publicUrl / env.FRONTEND_BASE_URL must use HTTPS" -}}
{{- end -}}
{{- trimSuffix "/" $origin -}}
{{- end -}}

{{- define "opencitadel.ingressHost" -}}
{{- .Values.ingress.host | default (get (urlParse (include "opencitadel.publicUrl" .)) "host" | regexFind "^[^:]+") -}}
{{- end -}}

{{/* Render deployment-specific defaults once, retaining explicit env overrides. */}}
{{- define "opencitadel.deploymentEnv" -}}
{{- $env := deepCopy (.Values.env | default dict) -}}
{{- $origin := include "opencitadel.publicUrl" . -}}
{{- $defaults := dict
  "POSTGRES_USER" (include "opencitadel.postgresUser" .)
  "POSTGRES_DB" (include "opencitadel.postgresDatabase" .)
  "STORAGE_PROVIDER" (include "opencitadel.storageProvider" .)
  "SANDBOX_K8S_NAMESPACE" .Release.Namespace
  "FRONTEND_BASE_URL" $origin
  "OAUTH_REDIRECT_BASE" (printf "%s/api/auth/oauth" $origin)
  "COOKIE_SECURE" (toString (eq (get (urlParse $origin) "scheme") "https"))
  "TRUSTED_PROXY_CIDRS" ""
  "OTEL_ENABLED" (toString .Values.observability.otel.enabled)
  "OTEL_SERVICE_NAME" .Values.observability.otel.serviceName
  "OTEL_EXPORTER_ENDPOINT" .Values.observability.otel.exporterEndpoint
  "OTEL_CAPTURE_CONTENT" .Values.observability.otel.captureContent
  "OTEL_REEXPORT_ON_REBUILD" (toString .Values.observability.otel.reexportOnRebuild)
  "OTEL_TRACE_URL_TEMPLATE" .Values.observability.otel.traceUrlTemplate
-}}
{{- range $key, $value := $defaults -}}
{{- if or (not (hasKey $env $key)) (eq (toString (get $env $key)) "") -}}
{{- $_ := set $env $key $value -}}
{{- end -}}
{{- end -}}
{{- if and (eq (lower (get $env "ENV" | default "production")) "production") (ne (lower (toString (get $env "COOKIE_SECURE"))) "true") -}}
{{- fail "Production requires HTTPS publicUrl and COOKIE_SECURE=true" -}}
{{- end -}}
{{- $timeout := toString .Values.shutdown.timeoutSeconds -}}
{{- if .Values.env.OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS -}}
{{- $timeout = toString .Values.env.OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS -}}
{{- end -}}
{{- if or (not (regexMatch "^[0-9]+(\\.[0-9]+)?$" $timeout)) (le (float64 $timeout) 0.0) (le (float64 .Values.shutdown.terminationGracePeriodSeconds) (float64 $timeout)) -}}
{{- fail "shutdown.terminationGracePeriodSeconds must exceed the effective positive shutdown timeout" -}}
{{- end -}}
{{- $_ := set $env "OPENCITADEL_SHUTDOWN_TIMEOUT_SECONDS" $timeout -}}
{{- /* Sandbox runtime seed defaults: values sandbox.* win over env.* */ -}}
{{- $sandbox := .Values.sandbox | default dict -}}
{{- $_ := set $env "SANDBOX_RUNTIME_CLASS_NAME" ($sandbox.runtimeClassName | default "") -}}
{{- $_ := set $env "SANDBOX_RUNTIME_CLASS_USER_NAMESPACES" (toString ($sandbox.runtimeClassUserNamespaces | default false)) -}}
{{- $_ := set $env "SANDBOX_CHROMIUM_SANDBOX" ($sandbox.chromiumSandbox | default "auto") -}}
{{- /* stdio MCP: mcp-runner Pods (values mcpRunner.* win over env.*) */ -}}
{{- $runner := .Values.mcpRunner | default dict -}}
{{- $_ := set $env "MCP_STDIO_IN_PROCESS" (toString ($runner.stdioInProcess | default false)) -}}
{{- if $runner.enabled -}}
{{- $_ := set $env "MCP_RUNNER_IMAGE" (include "opencitadel.mcpRunnerImage" .) -}}
{{- $_ := set $env "MCP_RUNNER_RUNTIME_CLASS_NAME" ($runner.runtimeClassName | default "") -}}
{{- $_ := set $env "MCP_RUNNER_MEMORY_LIMIT" ($runner.memoryLimit | default "512m") -}}
{{- $_ := set $env "MCP_RUNNER_CPU_LIMIT" (toString ($runner.cpuLimit | default 0.5)) -}}
{{- $_ := set $env "MCP_RUNNER_PIDS_LIMIT" (toString ($runner.pidsLimit | default 256)) -}}
{{- $_ := set $env "MCP_RUNNER_IDLE_SECONDS" (toString ($runner.idleSeconds | default 600)) -}}
{{- $_ := set $env "MCP_RUNNER_MAX_SESSIONS" (toString ($runner.maxSessions | default 4)) -}}
{{- $_ := set $env "MCP_RUNNER_MAX_LIFETIME_SECONDS" (toString ($runner.maxLifetimeSeconds | default 86400)) -}}
{{- $_ := set $env "MCP_RUNNER_MAX_RUNNERS" (toString ($runner.maxRunners | default 32)) -}}
{{- else -}}
{{- $_ := set $env "MCP_RUNNER_IMAGE" "" -}}
{{- end -}}
{{- toYaml $env -}}
{{- end -}}

{{/* Existing Secrets remain separated by application, migration, kernel, etc. */}}
{{- define "opencitadel.secretName" -}}
{{- $suffixes := dict "application" "secret" "postgresBootstrap" "postgres-bootstrap-secret" "migration" "migration-secret" "executionKernel" "execution-kernel-secret" "opsCollector" "ops-collector-secret" "opsActuator" "ops-actuator-secret" -}}
{{- get .root.Values.existingSecrets .group | default (printf "%s-%s" (include "opencitadel.fullname" .root) (get $suffixes .group)) -}}
{{- end -}}

{{/*
Generate each credential only on installation, cache it across templates, and
reuse persisted Secret data on upgrades. Missing durable credentials on an
upgrade fail closed rather than invalidating encryption, RLS, or DB passwords.
*/}}
{{- define "opencitadel.secretValue" -}}
{{- $root := .root -}}
{{- $name := include "opencitadel.secretName" (dict "root" $root "group" .group) -}}
{{- $cacheKey := printf "%s/%s" $name .key -}}
{{- if not (hasKey $root.Values "_opencitadelSecretCache") -}}
{{- $_ := set $root.Values "_opencitadelSecretCache" (dict) -}}
{{- end -}}
{{- if not (hasKey $root.Values "_opencitadelExistingSecrets") -}}
{{- $_ := set $root.Values "_opencitadelExistingSecrets" (dict) -}}
{{- end -}}
{{- $cache := get $root.Values "_opencitadelSecretCache" -}}
{{- if not (hasKey $cache $cacheKey) -}}
{{- $value := .value | default "" -}}
{{- if not $value -}}
{{- $existingCache := get $root.Values "_opencitadelExistingSecrets" -}}
{{- if not (hasKey $existingCache $name) -}}
{{- $_ := set $existingCache $name (lookup "v1" "Secret" $root.Release.Namespace $name | default dict) -}}
{{- end -}}
{{- $existing := get $existingCache $name -}}
{{- if and $existing.data (hasKey $existing.data .key) -}}
{{- $value = get $existing.data .key | b64dec -}}
{{- end -}}
{{- if and (not $value) .generate -}}
{{- if and $root.Release.IsUpgrade (not .allowUpgradeGeneration) -}}
{{- if .upgradeFallback -}}
{{- $value = .upgradeFallback -}}
{{- else -}}
{{- fail (printf "Cannot recover %s/%s on upgrade. Restore the existing Secret or explicitly supply the original credential; refusing automatic rotation" $name .key) -}}
{{- end -}}
{{- end -}}
{{- if not $value -}}
{{- $value = randAlphaNum (.length | default 64 | int) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if and (not $value) .defaultValue -}}{{- $value = .defaultValue -}}{{- end -}}
{{- if and $value .minimum -}}
{{- if or (lt (len $value) (int .minimum)) (regexMatch "(?i)(replace-with|change-?me|change-in-production)" $value) (and (has .key (list "MINIO_ACCESS_KEY" "MINIO_SECRET_KEY")) (eq $value "minioadmin")) -}}
{{- fail (printf "%s/%s must be a strong non-placeholder credential of at least %d characters" $name .key (int .minimum)) -}}
{{- end -}}
{{- end -}}
{{- $_ := set $cache $cacheKey $value -}}
{{- end -}}
{{- get $cache $cacheKey -}}
{{- end -}}

{{/*
Integration-secret KEK (SECRETS_KEK). A stored KEK is never replaced by a
generated one: the value in the release Secret always wins, and an explicit
secrets.secretsKek may differ from it only as a rotation: a NEW
secrets.secretsKekId (never the stored id) and
secrets.secretsPreviousKeks[<stored id>] == the stored KEK. A new key under the
stored id would make every row decrypt with the wrong key, so it fails. Note
that `helm template` / GitOps renders have no lookup: they must pass
secrets.secretsKek or existingSecrets.application. With no stored KEK, a first install, or an
upgrade of a release that never had one (no SECRETS_KEK_ID), generates 48
random bytes as URL-safe base64. An upgrade of a release that had a KEK
(SECRETS_KEK_ID present) fails: its integration secrets would be unreadable.
*/}}
{{- define "opencitadel.secretsKek" -}}
{{- $root := . -}}
{{- $name := include "opencitadel.secretName" (dict "root" $root "group" "application") -}}
{{- if not (hasKey $root.Values "_opencitadelExistingSecrets") -}}
{{- $_ := set $root.Values "_opencitadelExistingSecrets" (dict) -}}
{{- end -}}
{{- $existingCache := get $root.Values "_opencitadelExistingSecrets" -}}
{{- if not (hasKey $existingCache $name) -}}
{{- $_ := set $existingCache $name (lookup "v1" "Secret" $root.Release.Namespace $name | default dict) -}}
{{- end -}}
{{- $data := (get $existingCache $name).data | default dict -}}
{{- $stored := "" -}}
{{- if hasKey $data "SECRETS_KEK" -}}{{- $stored = get $data "SECRETS_KEK" | b64dec -}}{{- end -}}
{{- $explicit := $root.Values.secrets.secretsKek | default "" -}}
{{- if $stored -}}
{{- if and $explicit (ne $explicit $stored) -}}
{{- $storedId := "primary" -}}
{{- if hasKey $data "SECRETS_KEK_ID" -}}{{- $storedId = get $data "SECRETS_KEK_ID" | b64dec -}}{{- end -}}
{{- $newId := $root.Values.secrets.secretsKekId | default $storedId -}}
{{- $previous := $root.Values.secrets.secretsPreviousKeks | default "{}" | fromJson -}}
{{- if eq $newId $storedId -}}
{{- fail (printf "%s/SECRETS_KEK: secrets.secretsKek differs from the stored KEK but keeps kek id %q; a rotation needs a new secrets.secretsKekId (refusing to relabel the stored id)" $name $storedId) -}}
{{- end -}}
{{- if ne (get $previous $storedId | toString) $stored -}}
{{- fail (printf "%s/SECRETS_KEK: to rotate, set secrets.secretsPreviousKeks[%q] to the stored KEK (refusing to drop it)" $name $storedId) -}}
{{- end -}}
{{- $explicit -}}
{{- else -}}
{{- $stored -}}
{{- end -}}
{{- else if $explicit -}}
{{- $explicit -}}
{{- else if and $root.Release.IsUpgrade (hasKey $data "SECRETS_KEK_ID") -}}
{{- fail (printf "Cannot recover %s/SECRETS_KEK on upgrade: this release already had a KEK (SECRETS_KEK_ID is set), so integration secrets may be encrypted under it. Restore the Secret or supply the original key as secrets.secretsKek; refusing to generate a new KEK" $name) -}}
{{- else -}}
{{- randBytes 48 | replace "+" "-" | replace "/" "_" -}}
{{- end -}}
{{- end -}}

{{/* Validate externally managed Secrets when server-side lookup is available.
Offline template renders retain references; application startup still validates
credentials. Legacy HMAC/cursor fallbacks remain optional for external Secrets.
*/}}
{{- define "opencitadel.validateExistingSecrets" -}}
{{- $root := . -}}
{{- $required := dict
  "application" (list "API_KEY_SECRET" "AUDIT_SIGNING_KEY" "JWT_SECRET" "SESSION_SECRET" "SANDBOX_TOKEN_SEED" "SECRETS_KEK" "BOOTSTRAP_ADMIN_EMAIL" "BOOTSTRAP_ADMIN_PASSWORD" "POSTGRES_PASSWORD" "REDIS_PASSWORD")
  "postgresBootstrap" (list "POSTGRES_ADMIN_PASSWORD")
  "migration" (list "POSTGRES_PASSWORD")
  "executionKernel" (list "POSTGRES_PASSWORD")
-}}
{{- if or .Values.minio.enabled (eq (include "opencitadel.storageProvider" .) "minio") -}}
{{- $_ := set $required "application" (concat (get $required "application") (list "MINIO_ACCESS_KEY" "MINIO_SECRET_KEY")) -}}
{{- end -}}
{{- if .Values.monitoring.serviceMonitor.enabled -}}
{{- $_ := set $required "application" (append (get $required "application") "METRICS_TOKEN") -}}
{{- end -}}
{{- if .Values.opsCollector.enabled -}}{{- $_ := set $required "opsCollector" (list "OPS_COLLECTOR_TOKEN") -}}{{- end -}}
{{- if .Values.opsActuator.enabled -}}{{- $_ := set $required "opsActuator" (list "OPS_ACTUATOR_TOKEN") -}}{{- end -}}
{{- if not (hasKey .Values "_opencitadelExistingSecrets") -}}
{{- $_ := set .Values "_opencitadelExistingSecrets" (dict) -}}
{{- end -}}
{{- $cache := get .Values "_opencitadelExistingSecrets" -}}
{{- range $group, $keys := $required -}}
{{- $name := get $root.Values.existingSecrets $group -}}
{{- if $name -}}
{{- if not (hasKey $cache $name) -}}
{{- $_ := set $cache $name (lookup "v1" "Secret" $root.Release.Namespace $name | default dict) -}}
{{- end -}}
{{- $existing := get $cache $name -}}
{{- if $existing -}}
{{- range $key := $keys -}}
{{- if or (not $existing.data) (not (get $existing.data $key)) -}}
{{- fail (printf "existingSecrets.%s Secret %s is missing required key %s" $group $name $key) -}}
{{- end -}}
{{- if and (eq (lower ($root.Values.env.ENV | default "production")) "production") (ne $key "BOOTSTRAP_ADMIN_EMAIL") -}}
{{- $minimum := 32 -}}
{{- if has $key (list "POSTGRES_PASSWORD" "POSTGRES_ADMIN_PASSWORD" "REDIS_PASSWORD") -}}{{- $minimum = 16 -}}{{- end -}}
{{- if eq $key "BOOTSTRAP_ADMIN_PASSWORD" -}}{{- $minimum = 12 -}}{{- end -}}
{{- if has $key (list "MINIO_ACCESS_KEY" "MINIO_SECRET_KEY") -}}{{- $minimum = 1 -}}{{- end -}}
{{- $value := get $existing.data $key | b64dec -}}
{{- if or (lt (len $value) $minimum) (regexMatch "(?i)(replace-with|change-?me|change-in-production)" $value) (and (has $key (list "MINIO_ACCESS_KEY" "MINIO_SECRET_KEY")) (eq $value "minioadmin")) -}}
{{- fail (printf "existingSecrets.%s Secret %s key %s is not a valid production credential" $group $name $key) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if and (eq $group "application") (eq (lower ($root.Values.env.ENV | default "production")) "production") -}}
{{- $trustKeys := list (get $existing.data "API_KEY_SECRET") (get $existing.data "AUDIT_SIGNING_KEY") (get $existing.data "JWT_SECRET") (get $existing.data "SESSION_SECRET") -}}
{{- if ne (len (uniq $trustKeys)) 4 -}}{{- fail "Existing application API, audit, JWT, and session signing secrets must be distinct" -}}{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "opencitadel.egressProxyHost" -}}
{{- printf "%s-egress-proxy" (include "opencitadel.fullname" .) -}}
{{- end -}}

{{/*
Sandbox proxy env. When egressProxy is enabled and no explicit override is
set in .Values.env, point the sandbox driver at the in-cluster egress proxy
Service (networkpolicy-sandbox 已把沙箱 egress 收敛到该代理:3128). An explicit
.Values.env value always wins so operators can target an external proxy.
*/}}
{{- define "opencitadel.sandboxHttpProxy" -}}
{{- if and .Values.egressProxy.enabled (not .Values.env.SANDBOX_HTTP_PROXY) -}}
{{- printf "http://%s:3128" (include "opencitadel.egressProxyHost" .) -}}
{{- else -}}
{{- .Values.env.SANDBOX_HTTP_PROXY -}}
{{- end -}}
{{- end -}}

{{- define "opencitadel.sandboxHttpsProxy" -}}
{{- if and .Values.egressProxy.enabled (not .Values.env.SANDBOX_HTTPS_PROXY) -}}
{{- printf "http://%s:3128" (include "opencitadel.egressProxyHost" .) -}}
{{- else -}}
{{- .Values.env.SANDBOX_HTTPS_PROXY -}}
{{- end -}}
{{- end -}}

{{- define "opencitadel.sandboxChromeArgs" -}}
{{- if and .Values.egressProxy.enabled (not .Values.env.SANDBOX_CHROME_ARGS) -}}
{{- printf "--proxy-server=http://%s:3128" (include "opencitadel.egressProxyHost" .) -}}
{{- else -}}
{{- .Values.env.SANDBOX_CHROME_ARGS -}}
{{- end -}}
{{- end -}}

{{/*
Evidence signing preset (API container only). Validates the values and renders
the two env entries; empty output when no preset is configured.
*/}}
{{- define "opencitadel.evidenceSigningEnv" -}}
{{- $signing := .Values.evidenceSigning | default dict -}}
{{- $keyId := $signing.keyId | default "" -}}
{{- $inline := $signing.privateKeyB64 | default "" -}}
{{- $existing := $signing.existingSecret | default "" -}}
{{- if and (not $keyId) (or $inline $existing) -}}
{{- fail "evidenceSigning.keyId is required when evidenceSigning.privateKeyB64 or existingSecret is set" -}}
{{- end -}}
{{- if $keyId -}}
{{- if and $inline $existing -}}
{{- fail "Set only one of evidenceSigning.privateKeyB64 and evidenceSigning.existingSecret" -}}
{{- end -}}
{{- if not (or $inline $existing) -}}
{{- fail "evidenceSigning.keyId needs evidenceSigning.existingSecret or evidenceSigning.privateKeyB64" -}}
{{- end }}
- name: EVIDENCE_SIGNING_KEY_ID
  value: {{ $keyId | quote }}
- name: EVIDENCE_SIGNING_PRIVATE_KEY_B64
  valueFrom:
    secretKeyRef:
      {{- if $existing }}
      name: {{ $existing | quote }}
      key: {{ $signing.existingSecretKey | default "EVIDENCE_SIGNING_PRIVATE_KEY_B64" | quote }}
      {{- else }}
      name: {{ printf "%s-evidence-signing" (include "opencitadel.fullname" .) | quote }}
      key: EVIDENCE_SIGNING_PRIVATE_KEY_B64
      {{- end }}
{{- end -}}
{{- end -}}
