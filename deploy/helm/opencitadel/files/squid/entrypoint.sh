#!/bin/bash
# OpenCitadel sandbox egress proxy entrypoint.
#
# Runs Squid in the foreground (as the stock ubuntu/squid entrypoint does) and
# hot-reloads the deployment-global egress allowlist include.
#
# The API publishes $EGRESS_CONF_DIR/allowlist.conf (shared volume or
# ConfigMap). Squid never reads that file directly: squid.conf includes the
# active copy $ACTIVE_DIR/allowlist.conf, which only this script writes, after
#   1. copying the published file (one read, so it cannot change underneath),
#   2. checking every line against the strict include grammar (comments,
#      "http_access allow|deny all", the allowlist acl/allow lines with LDH
#      host names; printable ASCII only, no backslashes), and
#   3. `squid -k parse` of the full configuration.
# A rejected file is logged as an ERROR and the previous active copy stays.
# At startup, if there is no published file yet or it is rejected, the active
# copy is the EGRESS_PROXY_MODE seed: "deny all" in allowlist mode
# (fail-closed), "allow all" only in denylist mode.
#
# Every EGRESS_CONF_POLL_SECONDS the published file is hashed; a changed and
# accepted file triggers SIGHUP (reconfigure). A failed signal is logged as an
# ERROR and recorded in $ACTIVE_DIR/status (reload_failed), which fails the
# readiness probe / healthcheck. SIGTERM/SIGINT are forwarded to Squid, and the
# script exits with Squid's status when it stops for any reason.
# Kept byte-identical with deploy/helm/opencitadel/files/squid/entrypoint.sh.
set -eu

SQUID=${SQUID_BIN:-/usr/sbin/squid}
SQUID_CONF=${SQUID_CONF:-/etc/squid/squid.conf}
CONF_DIR=${EGRESS_CONF_DIR:-/etc/squid/opencitadel.d}
# Must match the include path in squid.conf (overridable for tests only).
ACTIVE_DIR=${EGRESS_ACTIVE_DIR:-/tmp/opencitadel-egress}
POLL_SECONDS=${EGRESS_CONF_POLL_SECONDS:-5}
# Compose only: uid[:gid] of the API process that writes the shared volume.
CONF_OWNER=${EGRESS_CONF_OWNER:-}
# Seed mode while nothing valid is published (same seed as the deployment).
PROXY_MODE=${EGRESS_PROXY_MODE:-denylist}
MAX_INCLUDE_BYTES=1048576

SOURCE="$CONF_DIR/allowlist.conf"
ACTIVE="$ACTIVE_DIR/allowlist.conf"
STATUS="$ACTIVE_DIR/status"

log() { printf '%s opencitadel-egress: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }
error() { log "ERROR: $*"; }

case "$POLL_SECONDS" in
  '' | *[!0-9]*) error "EGRESS_CONF_POLL_SECONDS must be a positive integer"; exit 64 ;;
esac
if [ "$POLL_SECONDS" -lt 1 ] || [ "$POLL_SECONDS" -gt 3600 ]; then
  error "EGRESS_CONF_POLL_SECONDS must be between 1 and 3600"
  exit 64
fi

case "$PROXY_MODE" in
  denylist) seed_rule='http_access allow all' ;;
  allowlist) seed_rule='http_access deny all' ;;
  *) error "EGRESS_PROXY_MODE must be denylist or allowlist"; exit 64 ;;
esac

if [ -n "$CONF_OWNER" ]; then
  case "$CONF_OWNER" in
    *[!0-9:]* | :* | *: | *:*:*) error "EGRESS_CONF_OWNER must be uid or uid:gid"; exit 64 ;;
  esac
  mkdir -p "$CONF_DIR"
  chown "$CONF_OWNER" "$CONF_DIR"
  chmod 0755 "$CONF_DIR"
fi

mkdir -p "$ACTIVE_DIR"
chmod 0755 "$ACTIVE_DIR"

set_status() { printf '%s\n' "$1" >"$STATUS.tmp" && mv -f "$STATUS.tmp" "$STATUS"; }

LABEL='[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?'
valid_include() {
  # Strict grammar of what the API renders; anything else is rejected.
  local file=$1 size
  size=$(wc -c <"$file")
  [ "$size" -le "$MAX_INCLUDE_BYTES" ] || return 1
  if LC_ALL=C grep -aq '[^ -~]' "$file"; then return 1; fi
  if LC_ALL=C grep -aqF "\\" "$file"; then return 1; fi
  if LC_ALL=C grep -avxEq \
    -e '' \
    -e '#.*' \
    -e 'http_access (allow|deny) all' \
    -e 'http_access allow opencitadel_egress_allowlist' \
    -e "acl opencitadel_egress_allowlist dstdomain -n \\.($LABEL\\.)+$LABEL" \
    "$file"; then
    return 1
  fi
  return 0
}

squid_parses() { "$SQUID" -k parse -f "$SQUID_CONF" >/dev/null 2>&1; }

write_seed() {
  printf '%s\n' \
    "# opencitadel-egress-policy mode=$PROXY_MODE version=0" \
    '# Entrypoint seed: nothing valid published yet.' \
    "$seed_rule" >"$ACTIVE.new"
  chmod 0644 "$ACTIVE.new"
  mv -f "$ACTIVE.new" "$ACTIVE"
}

# Make the published file the active copy; on any rejection keep the previous
# active copy and return 1.
activate() {
  if [ ! -e "$SOURCE" ]; then
    error "$SOURCE is missing; keeping the active include"
    return 1
  fi
  if ! cat -- "$SOURCE" >"$ACTIVE.new" 2>/dev/null; then
    rm -f "$ACTIVE.new"
    error "cannot read $SOURCE; keeping the active include"
    return 1
  fi
  chmod 0644 "$ACTIVE.new"
  if ! valid_include "$ACTIVE.new"; then
    rm -f "$ACTIVE.new"
    error "$SOURCE violates the include grammar; keeping the active include"
    return 1
  fi
  if [ -e "$ACTIVE" ]; then cp -p "$ACTIVE" "$ACTIVE.prev"; fi
  mv -f "$ACTIVE.new" "$ACTIVE"
  if squid_parses; then
    rm -f "$ACTIVE.prev"
    return 0
  fi
  if [ -e "$ACTIVE.prev" ]; then mv -f "$ACTIVE.prev" "$ACTIVE"; fi
  error "$SOURCE failed squid -k parse; keeping the active include"
  return 1
}

source_digest() {
  if [ -e "$SOURCE" ]; then
    sha256sum <"$SOURCE" 2>/dev/null | cut -d' ' -f1
  else
    echo missing
  fi
}

current=$(source_digest)
if activate; then
  set_status ok
  log "active include: $SOURCE"
else
  write_seed
  if ! squid_parses; then
    error "squid.conf does not parse even with the $PROXY_MODE seed; refusing to start"
    exit 78
  fi
  if [ -e "$SOURCE" ]; then set_status rejected; else set_status ok; fi
  log "active include: $PROXY_MODE seed ($seed_rule)"
fi
rejected=""

# Same log forwarding as the stock image entrypoint.
tail_pids=""
for logfile in access.log cache.log; do
  tail -F "/var/log/squid/$logfile" 2>/dev/null &
  tail_pids="$tail_pids $!"
done

"$SQUID" -Nz -f "$SQUID_CONF"
"$SQUID" -f "$SQUID_CONF" -NYC &
squid_pid=$!
stopping=""

# shellcheck disable=SC2329 # cleanup/forward are invoked by trap
cleanup() {
  # shellcheck disable=SC2086
  kill $tail_pids 2>/dev/null || true
}

# shellcheck disable=SC2329
forward() {
  log "received $1; stopping squid"
  stopping=1
  kill "-$1" "$squid_pid" 2>/dev/null || true
}
trap 'forward TERM' TERM
trap 'forward INT' INT
trap cleanup EXIT

while kill -0 "$squid_pid" 2>/dev/null; do
  sleep "$POLL_SECONDS" &
  sleep_pid=$!
  # A trapped signal interrupts this wait; the checks below then notice.
  wait "$sleep_pid" 2>/dev/null || true
  kill "$sleep_pid" 2>/dev/null || true
  [ -z "$stopping" ] || break
  kill -0 "$squid_pid" 2>/dev/null || break

  latest=$(source_digest)
  if [ "$latest" = "$current" ] || [ "$latest" = "$rejected" ]; then
    continue
  fi
  if ! activate; then
    rejected=$latest
    set_status rejected
    continue
  fi
  current=$latest
  rejected=""
  if kill -HUP "$squid_pid"; then
    log "egress include changed; reconfigured squid"
    set_status ok
  else
    error "could not signal squid (pid $squid_pid) to reconfigure; the new include is not in effect"
    set_status reload_failed
    current=""
  fi
done

status=0
wait "$squid_pid" || status=$?
log "squid exited with status $status"
exit "$status"
