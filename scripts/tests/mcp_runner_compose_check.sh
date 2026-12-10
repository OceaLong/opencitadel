#!/usr/bin/env bash
# P4-A22 Compose check: a stdio MCP integration runs in an mcp-runner container.
#
# Needs a running stack whose broker and kernel see MCP_RUNNER_IMAGE (default)
# and the runner image built:
#   docker compose build opencitadel-mcp-runner
#   docker compose up -d
# Inside the execution-kernel container the check launches a runner for a
# stdio server through the real launcher (sandbox broker /v1/mcp-runners),
# connects with the real MCP client over streamable HTTP and calls a tool.
#
# Expectations:
#   1. the tool answers over HTTP (the server reports the secret it was given);
#   2. the kernel's PID 1 has no child process running the MCP server;
#   3. the runner container's env holds the integration secret, the kernel's
#      and every sandbox container's env do not;
#   4. the runner is read-only, non-root, cap-drop ALL, on the runner network.
# Only the runner this script started is removed (through the broker).
#
# Exit status: 0 pass, 1 an expectation failed, 2 the stack is not ready.
set -euo pipefail

COMPOSE=${COMPOSE:-docker compose}
KERNEL_SERVICE=${KERNEL_SERVICE:-opencitadel-execution-kernel}
SECRET="oc-a22-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"

fail() { echo "FAIL: $*" >&2; exit 1; }

if ! $COMPOSE ps --status running --services 2>/dev/null | grep -x "$KERNEL_SERVICE" >/dev/null; then
  echo "stack not ready: $KERNEL_SERVICE is not running" >&2
  exit 2
fi
if ! docker image inspect opencitadel-mcp-runner >/dev/null 2>&1; then
  echo "runner image missing: docker compose build opencitadel-mcp-runner" >&2
  exit 2
fi

# Runs in the kernel container: launch, connect, call, report, keep the runner
# alive until stdin closes so the host side can inspect it, then stop it.
read -r -d '' PROBE <<'PY' || true
import asyncio, json, os, sys
from datetime import timedelta
import psutil
from app.domain.models.integration_runtime import MCPRuntime, MCPServerRuntime, MCPTransport
from app.infrastructure.external.tools.mcp_client import MCPClientManager
from app.infrastructure.external.tools.mcp_runner_launcher import build_mcp_runner_launcher
from core.config import load_deployment_settings

SERVER = (
    "from mcp.server.fastmcp import FastMCP\n"
    "import os\n"
    "m = FastMCP('a22')\n"
    "@m.tool()\n"
    "def secret_seen() -> str:\n"
    "    return os.environ.get('A22_SECRET', '')\n"
    "m.run()\n"
)

async def main():
    launcher = build_mcp_runner_launcher(load_deployment_settings())
    if launcher is None:
        print(json.dumps({"error": "launcher not configured"})); return
    server = MCPServerRuntime(
        id="a22-check", name="a22", transport=MCPTransport.STDIO,
        command="python", args=("-c", SERVER), env={"A22_SECRET": sys.argv[1]},
    )
    manager = MCPClientManager(
        runtime=MCPRuntime(servers={server.id: server}),
        connect_timeout=timedelta(seconds=60), tool_timeout=timedelta(seconds=30),
        runner_launcher=launcher,
    )
    await manager.initialize()
    try:
        result = await manager.invoke("mcp_a22_secret_seen", {})
        children = [
            " ".join(p.cmdline()) for p in psutil.Process(1).children(recursive=True)
            if "FastMCP" in " ".join(p.cmdline())
        ]
        print(json.dumps({
            "errors": manager.connection_errors,
            "success": result.success,
            "data": json.dumps(result.data, ensure_ascii=False),
            "runners": sorted(launcher.runner_ids),
            "kernel_mcp_children": children,
            "kernel_env_has_secret": sys.argv[1] in os.environ.values(),
        }), flush=True)
        await asyncio.to_thread(sys.stdin.read)
    finally:
        await manager.cleanup()
        await launcher.shutdown()

asyncio.run(main())
PY

REPORT=$(mktemp)
FIFO=$(mktemp -u)
mkfifo "$FIFO"
cleanup() { exec 3>&- 2>/dev/null || true; rm -f "$FIFO" "$REPORT"; }
trap cleanup EXIT

$COMPOSE exec -T "$KERNEL_SERVICE" python -c "$PROBE" "$SECRET" <"$FIFO" >"$REPORT" &
PROBE_PID=$!
exec 3>"$FIFO"

for _ in $(seq 1 120); do
  [ -s "$REPORT" ] && break
  kill -0 "$PROBE_PID" 2>/dev/null || break
  sleep 1
done
[ -s "$REPORT" ] || fail "probe produced no report"
echo "probe: $(head -c 2000 "$REPORT" | sed "s/$SECRET/<secret>/g")"

field() { python3 -c "import json,sys; print(json.loads(open(sys.argv[1]).readline())[sys.argv[2]])" "$REPORT" "$1"; }

[ "$(field success)" = "True" ] || fail "tool call over HTTP failed"
field data | grep "$SECRET" >/dev/null || fail "server did not receive the integration env"
[ "$(field kernel_mcp_children)" = "[]" ] || fail "kernel has an MCP child process"
[ "$(field kernel_env_has_secret)" = "False" ] || fail "secret in kernel env"
RUNNER=$(python3 -c "import json,sys; print(json.loads(open(sys.argv[1]).readline())['runners'][0])" "$REPORT")

docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$RUNNER" | grep "^A22_SECRET=$SECRET$" >/dev/null \
  || fail "runner env lacks the integration secret"
[ "$(docker inspect -f '{{.HostConfig.ReadonlyRootfs}} {{.Config.User}} {{.HostConfig.CapDrop}}' "$RUNNER")" = "true 10001:10001 [ALL]" ] \
  || fail "runner is not hardened like a sandbox"
docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{println $k}}{{end}}' "$RUNNER" \
  | grep "opencitadel-mcp-runner-network" >/dev/null || fail "runner not on the runner network"
for sandbox in $(docker ps -q --filter label=opencitadel.io/sandbox=true); do
  if docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$sandbox" | grep "$SECRET" >/dev/null; then
    fail "sandbox $sandbox env holds the integration secret"
  fi
done

exec 3>&-
wait "$PROBE_PID" || true
echo "PASS: stdio MCP served by $RUNNER over HTTP; secret only in the runner"
