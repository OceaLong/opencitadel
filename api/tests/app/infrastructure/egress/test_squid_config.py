"""Squid allowlist include rendering (P4-A21).

The rendered text is included by ``deploy/squid/squid.conf`` after the
private-range / metadata denies, so it can only narrow egress further.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.domain.runtime_policy import (
    EgressProxyOperationsPolicy,
    OperationsPolicy,
    SourceAccessPolicy,
)
from app.domain.runtime_policy.operations import (
    MAX_EGRESS_ALLOWLIST_ENTRIES,
    normalize_egress_domain,
)
from app.infrastructure.egress.squid_config import (
    ALLOWLIST_ACL_NAME,
    render_allowlist_conf,
)

REPO_ROOT = Path(__file__).resolve().parents[5]
SQUID_IMAGE = "ubuntu/squid:6.6-24.04_edge"
DOCKER = shutil.which("docker")


def _directives(text: str) -> list[str]:
    return [line for line in text.splitlines() if line and not line.startswith("#")]


def test_allowlist_mode_renders_dstdomain_acls_and_deny_all() -> None:
    text = render_allowlist_conf(mode="allowlist", allowlist=("example.com", "api.github.com"))

    assert _directives(text) == [
        f"acl {ALLOWLIST_ACL_NAME} dstdomain -n .api.github.com",
        f"acl {ALLOWLIST_ACL_NAME} dstdomain -n .example.com",
        f"http_access allow {ALLOWLIST_ACL_NAME}",
        "http_access deny all",
    ]


def test_denylist_mode_renders_allow_all() -> None:
    text = render_allowlist_conf(mode="denylist", allowlist=("example.com",))

    assert _directives(text) == ["http_access allow all"]


def test_empty_allowlist_denies_everything() -> None:
    assert _directives(render_allowlist_conf(mode="allowlist", allowlist=())) == [
        "http_access deny all"
    ]


def test_rendering_is_deterministic_and_drops_covered_subdomains() -> None:
    first = render_allowlist_conf(
        mode="allowlist",
        allowlist=(
            "b.example.com",
            "Example.COM.",
            "*.example.org",
            ".example.org",
            "a.b.example.com",
        ),
    )
    second = render_allowlist_conf(
        mode="allowlist",
        allowlist=("example.org", "example.com", "a.b.example.com"),
    )

    assert first == second
    assert [line.rsplit(" ", 1)[-1] for line in _directives(first)[:-2]] == [
        ".example.com",
        ".example.org",
    ]


def test_internationalized_domains_render_as_punycode() -> None:
    text = render_allowlist_conf(mode="allowlist", allowlist=("bücher.example",))

    assert f"acl {ALLOWLIST_ACL_NAME} dstdomain -n .xn--bcher-kva.example" in text


@pytest.mark.parametrize(
    "value",
    [
        "example.com\nhttp_access allow all",
        "example.com http_access",
        "example.com#x",
        "exa mple.com",
        "example.com\r",
        "\texample.com",
        "all",
        "localhost",
        "-n",
        "-example.com",
        "example-.com",
        "exa_mple.com",
        "example..com",
        "10.0.0.1",
        "169.254.169.254",
        "[::1]",
        "::1",
        "example.com:443",
        "https://example.com",
        "example.com/path",
        "a" * 64 + ".com",
        ("a" * 60 + ".") * 5 + "com",
        "*",
        "*.",
        ".",
        "",
        "example.123",
        '"example.com"',
        "example.com;",
        "%{x}.example.com",
        "straße.de",
        "ｅxample.com",
        "xn--zz.com",
        "xn--strae-oqa.de",
        "1.2.3.0x4",
        "0x7f.0x1",
        "co.uk",
        "com.cn",
        "github.io",
    ],
)
def test_hostile_or_invalid_entries_are_rejected(value: str) -> None:
    with pytest.raises(ValueError, match="egress allowlist"):
        normalize_egress_domain(value)
    with pytest.raises(ValueError, match="egress allowlist"):
        render_allowlist_conf(mode="allowlist", allowlist=(value,))


def test_unknown_mode_is_rejected() -> None:
    with pytest.raises(ValueError, match="egress proxy mode"):
        render_allowlist_conf(mode="allow all\nhttp_access allow all", allowlist=())


def test_allowlist_size_is_capped() -> None:
    entries = tuple(f"host{i}.example.com" for i in range(MAX_EGRESS_ALLOWLIST_ENTRIES + 1))
    with pytest.raises(ValueError, match="at most"):
        render_allowlist_conf(mode="allowlist", allowlist=entries)


def test_operations_policy_rejects_invalid_hosts_only_in_allowlist_mode() -> None:
    source = SourceAccessPolicy(url_allowlist=["internal_host.example.com"])

    assert OperationsPolicy(source_access=source).egress_proxy.mode == "denylist"
    with pytest.raises(ValidationError):
        OperationsPolicy(
            source_access=source,
            egress_proxy=EgressProxyOperationsPolicy(mode="allowlist"),
        )
    with pytest.raises(ValidationError):
        EgressProxyOperationsPolicy(mode="open")


def test_main_squid_conf_denies_private_ranges_before_the_include() -> None:
    for path in (
        REPO_ROOT / "deploy/squid/squid.conf",
        REPO_ROOT / "deploy/helm/opencitadel/files/squid/squid.conf",
    ):
        lines = [line.strip() for line in path.read_text().splitlines()]
        access = [line for line in lines if line.startswith(("http_access", "include"))]
        assert access == [
            "http_access deny !Safe_ports",
            "http_access deny CONNECT !SSL_ports",
            "http_access deny blocked_names",
            "http_access deny blocked_dst",
            "include /tmp/opencitadel-egress/allowlist.conf",
            "http_access deny all",
        ], path
        assert "acl blocked_dst dst 169.254.0.0/16" in lines
        assert "acl blocked_dst dst 198.18.0.0/15" in lines
        assert "acl SSL_ports port 443" in lines
    assert (REPO_ROOT / "deploy/squid/squid.conf").read_bytes() == (
        REPO_ROOT / "deploy/helm/opencitadel/files/squid/squid.conf"
    ).read_bytes()
    assert (REPO_ROOT / "deploy/squid/entrypoint.sh").read_bytes() == (
        REPO_ROOT / "deploy/helm/opencitadel/files/squid/entrypoint.sh"
    ).read_bytes()


def _squid_image_available() -> bool:
    if DOCKER is None:
        return False
    probe = subprocess.run(
        [DOCKER, "image", "inspect", SQUID_IMAGE],
        capture_output=True,
        check=False,
    )
    return probe.returncode == 0


@pytest.mark.skipif(
    not _squid_image_available(), reason=f"docker with {SQUID_IMAGE} is not available"
)
@pytest.mark.parametrize(
    ("mode", "allowlist"),
    [("denylist", ()), ("allowlist", ()), ("allowlist", ("example.com", "bücher.example"))],
)
def test_rendered_conf_passes_squid_parse(tmp_path: Path, mode: str, allowlist) -> None:
    conf_dir = tmp_path / "opencitadel.d"
    conf_dir.mkdir()
    (conf_dir / "allowlist.conf").write_text(render_allowlist_conf(mode=mode, allowlist=allowlist))
    completed = subprocess.run(
        [
            DOCKER,
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "squid",
            "-v",
            f"{REPO_ROOT / 'deploy/squid/squid.conf'}:/etc/squid/squid.conf:ro",
            "-v",
            f"{conf_dir / 'allowlist.conf'}:/tmp/opencitadel-egress/allowlist.conf:ro",
            SQUID_IMAGE,
            "-k",
            "parse",
            "-f",
            "/etc/squid/squid.conf",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    assert "Processing Configuration File: /tmp/opencitadel-egress/allowlist.conf" in (
        completed.stderr
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0x7f.example", "0x7f.example"),
        ("www.163.com", "www.163.com"),
        ("a.co.uk", "a.co.uk"),
        ("xn--bcher-kva.example", "xn--bcher-kva.example"),
        ("Bücher.Example.", "xn--bcher-kva.example"),
    ],
)
def test_legitimate_names_near_the_rejection_rules_are_accepted(value, expected) -> None:
    assert normalize_egress_domain(value) == expected


def test_source_access_rejects_hosts_that_idna_mapping_would_change() -> None:
    with pytest.raises(ValidationError):
        SourceAccessPolicy(url_allowlist=["straße.de"])


def test_revisions_written_before_the_idna_check_still_load() -> None:
    # Pre-change normalization stored whatever ASCII the operator typed,
    # including ``xn--`` labels that do not round-trip; loading such a
    # revision (denylist mode) must keep working unchanged.
    from app.domain.runtime_policy import OperationsPolicyRevision, policy_digest

    stored = {
        "source_access": {
            "url_allowlist": ["xn--strae-oqa.de", "xn--zz.example", "strasse.de"],
            "url_denylist": ["xn--bcher-kva.example"],
        }
    }
    policy = OperationsPolicy.model_validate(stored)
    revision = OperationsPolicyRevision.model_validate(
        {
            "id": "00000000-0000-0000-0000-000000000001",
            "sequence": 1,
            "schema_version": 1,
            "policy": stored,
            "digest": policy_digest(1, policy),
            "created_by": "seed",
            "note": "pre-change revision",
            "created_at": "2026-11-01T00:00:00Z",
        }
    )

    assert revision.policy.source_access.url_allowlist == (
        "strasse.de",
        "xn--strae-oqa.de",
        "xn--zz.example",
    )
    assert revision.policy.source_access.url_denylist == ("xn--bcher-kva.example",)
    # New Unicode input is still checked: IDNA would map it.
    with pytest.raises(ValidationError):
        SourceAccessPolicy(url_allowlist=["straße.de"])
