"""The deployment outbound network policy, shared by the API and kernel processes."""

from __future__ import annotations

from app.application.ports.crypto import OutboundNetworkPolicy
from app.domain.utils.outbound_url import parse_allowed_ports
from core.config import DeploymentSettings


def outbound_network_policy(settings: DeploymentSettings) -> OutboundNetworkPolicy:
    """Allowed outbound ports and explicitly allowed private hosts from settings."""
    return OutboundNetworkPolicy(
        allowed_ports=parse_allowed_ports(settings.outbound_allowed_ports),
        allow_private_hosts=frozenset(
            value.strip()
            for value in settings.outbound_private_host_allowlist.split(",")
            if value.strip()
        ),
    )


__all__ = ["outbound_network_policy"]
