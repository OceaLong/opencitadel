#!/usr/bin/env bash
# P4-A21 Compose check: deployment-global egress allowlist containing only
# example.com.
#
# Needs a running stack with the fixed sandbox, for example:
#   COMPOSE_PROFILES=local,fixed-sandbox docker compose up -d
# The allowlist is published through the API container's own publisher (the
# same render + atomic write the Operations Policy publish path uses); the
# egress proxy entrypoint picks it up and reconfigures Squid. The include that
# was in place before the check is restored on exit.
#
# Expectations from inside opencitadel-sandbox (through its HTTPS_PROXY):
#   https://example.com            -> 200/301/302 (allowed)
#   https://httpbin.org            -> CONNECT 403 (not on the allowlist)
#   http://10.0.0.1                -> 403 (private range denied before the allowlist)
#   http://169.254.169.254/        -> 403 (metadata range denied before the allowlist)
#
# Exit status: 0 pass, 1 an expectation failed, 2 the stack is not ready.
# Hosts whose DNS answers public names with 198.18.0.0/15 "fake IPs" (some
# local VPN/TUN tools) make example.com fail: that range is benchmark space
# and stays denied by design; the script reports it.
set -euo pipefail

COMPOSE=${COMPOSE:-docker compose}
API_SERVICE=${API_SERVICE:-opencitadel-api}
PROXY_SERVICE=${PROXY_SERVICE:-opencitadel-sandbox-egress}
SANDBOX_SERVICE=${SANDBOX_SERVICE:-opencitadel-sandbox}
CONF_PATH=${EGRESS_POLICY_CONF_PATH:-/var/lib/opencitadel/egress-conf.d/allowlist.conf}
SETTLE_SECONDS=${EGRESS_CHECK_SETTLE_SECONDS:-12}

compose() {
  # shellcheck disable=SC2086 # COMPOSE may be a multi-word command
  $COMPOSE "$@"
}

running=$(compose ps --status running --services 2>/dev/null || true)
for service in "$API_SERVICE" "$PROXY_SERVICE" "$SANDBOX_SERVICE"; do
  if ! grep -qx "$service" <<<"$running"; then
    echo "egress check: service $service is not running" >&2
    exit 2
  fi
done

backup=$(mktemp)
# Atomic rewrite inside the API container (temp name never matches *.conf).
RESTORE_PY='
import os, sys, tempfile
path = sys.argv[1]
content = sys.stdin.read()
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".allowlist.conf.", suffix=".tmp")
with os.fdopen(fd, "w") as handle:
    handle.write(content)
os.chmod(tmp, 0o644)
os.replace(tmp, path)
'
restore() {
  if [ -s "$backup" ]; then
    compose exec -T "$API_SERVICE" python -c "$RESTORE_PY" "$CONF_PATH" <"$backup" >/dev/null || true
    echo "egress check: restored the previous include"
  fi
  rm -f "$backup"
}
trap restore EXIT

compose exec -T "$API_SERVICE" cat "$CONF_PATH" >"$backup" 2>/dev/null || true

compose exec -T "$API_SERVICE" python - <<'PY'
import asyncio
import re
from pathlib import Path

from app.domain.runtime_policy import (
    EgressProxyOperationsPolicy,
    OperationsPolicy,
    SourceAccessPolicy,
)
from app.infrastructure.egress.conf_stores import (
    EgressPolicyPublisherSettings,
    build_egress_policy_publisher,
)

settings = EgressPolicyPublisherSettings()
publisher = build_egress_policy_publisher(settings)
assert publisher is not None, "EGRESS_POLICY_PUBLISHER is not configured for the API"
current = Path(settings.egress_policy_conf_dir, "allowlist.conf")
match = re.search(r"version=(\d+)", current.read_text() if current.exists() else "")
policy = OperationsPolicy(
    source_access=SourceAccessPolicy(url_allowlist=["example.com"]),
    egress_proxy=EgressProxyOperationsPolicy(mode="allowlist"),
)
result = asyncio.run(publisher.publish(policy, version=int(match.group(1)) if match else 0))
print(f"egress check: publish outcome={result.outcome.value} mode={result.mode}")
assert result.outcome.value in {"written", "unchanged"}, result
PY

echo "egress check: waiting ${SETTLE_SECONDS}s for the proxy to reconfigure"
sleep "$SETTLE_SECONDS"

probe() {
  # Prints "<CONNECT status> <HTTP status>"; curl reports 000 when absent.
  compose exec -T "$SANDBOX_SERVICE" curl -s -o /dev/null -I --max-time 20 \
    -w '%{http_connect} %{http_code}' "$1" || true
}

failures=0
expect() {
  local url=$1 want=$2 got
  got=$(probe "$url")
  local connect=${got%% *} code=${got##* }
  local verdict=FAIL
  case "$want" in
    allowed) [[ "$code" =~ ^(200|301|302)$ ]] && verdict=ok ;;
    denied) { [ "$connect" = 403 ] || [ "$code" = 403 ]; } && verdict=ok ;;
  esac
  printf 'egress check: %-32s want=%-7s connect=%s http=%s %s\n' "$url" "$want" "$connect" "$code" "$verdict"
  [ "$verdict" = ok ] || failures=$((failures + 1))
}

expect https://example.com allowed
expect https://httpbin.org denied
expect http://10.0.0.1 denied
expect http://169.254.169.254/latest/meta-data/ denied

if [ "$failures" -gt 0 ]; then
  resolved=$(compose exec -T "$SANDBOX_SERVICE" getent hosts example.com 2>/dev/null | awk '{print $1; exit}' || true)
  case "$resolved" in
    198.18.* | 198.19.*)
      echo "egress check: example.com resolves to $resolved (fake-IP DNS); 198.18.0.0/15 stays denied" >&2 ;;
  esac
  echo "egress check: $failures expectation(s) failed" >&2
  exit 1
fi
echo "egress check: passed"
