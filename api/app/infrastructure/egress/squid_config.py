"""Render the Squid include that carries the deployment-global egress mode.

``deploy/squid/squid.conf`` denies non-Safe ports, CONNECT outside SSL ports,
local/metadata names and every private, link-local and metadata address range
(``blocked_dst`` resolves the destination, so DNS rebinding to those ranges is
denied too) and only then includes ``/etc/squid/opencitadel.d/*.conf``. This
module renders that included file, so it can only narrow what the main file
already denies, never re-open it.

Every allowlist entry is re-validated here (see ``normalize_egress_domain``):
only LDH host names reach the file, one per ``acl`` line, so no entry can
inject a directive. Output is deterministic (sorted, de-duplicated, entries
covered by a parent domain dropped) so unchanged policy renders identical
bytes and the proxy is not reconfigured needlessly.
"""

from __future__ import annotations

from app.domain.runtime_policy.operations import (
    MAX_EGRESS_ALLOWLIST_ENTRIES,
    normalize_egress_domain,
)

ALLOWLIST_ACL_NAME = "opencitadel_egress_allowlist"
_MODES = frozenset({"denylist", "allowlist"})


def _minimal_domains(allowlist: tuple[str, ...]) -> tuple[str, ...]:
    domains = sorted({normalize_egress_domain(entry) for entry in allowlist})
    kept: set[str] = set()
    for domain in sorted(domains, key=lambda item: item.count(".")):
        labels = domain.split(".")
        parents = (".".join(labels[index:]) for index in range(1, len(labels)))
        if not any(parent in kept for parent in parents):
            kept.add(domain)
    return tuple(sorted(kept))


def render_allowlist_conf(*, mode: str, allowlist: tuple[str, ...]) -> str:
    """Squid directives for ``mode``; ``allowlist`` is ignored in denylist mode."""
    if mode not in _MODES:
        raise ValueError("egress proxy mode must be 'denylist' or 'allowlist'")
    if mode == "denylist":
        return (
            "# denylist mode: destinations not denied by squid.conf are allowed.\n"
            "http_access allow all\n"
        )
    if len(allowlist) > MAX_EGRESS_ALLOWLIST_ENTRIES:
        raise ValueError(
            f"egress allowlist supports at most {MAX_EGRESS_ALLOWLIST_ENTRIES} entries"
        )
    lines = [
        "# allowlist mode: only these hosts and their subdomains are allowed.",
        "# -n: match the requested name only; never reverse-resolve IP destinations.",
    ]
    domains = _minimal_domains(allowlist)
    lines.extend(f"acl {ALLOWLIST_ACL_NAME} dstdomain -n .{domain}" for domain in domains)
    if domains:
        lines.append(f"http_access allow {ALLOWLIST_ACL_NAME}")
    lines.append("http_access deny all")
    return "\n".join(lines) + "\n"


__all__ = ["ALLOWLIST_ACL_NAME", "render_allowlist_conf"]
