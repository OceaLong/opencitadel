"""Egress proxy entrypoint (deploy/squid/entrypoint.sh) with a stand-in Squid.

The stand-in answers ``-k parse`` (fails while ``parse_fail`` exists), exits for
``-Nz`` and otherwise runs until TERM, recording every SIGHUP. A real Squid
reconfigure is covered by the parse tests in
``tests/app/infrastructure/egress/test_squid_config.py`` and the container
evidence in the Task 26 report.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
ENTRYPOINT = REPO_ROOT / "deploy/squid/entrypoint.sh"
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="bash is not installed")

FAKE_SQUID = """#!/bin/bash
case " $* " in
  *" -k parse "*) [ -e "$FAKE_DIR/parse_fail" ] && exit 1; exit 0 ;;
  *" -Nz "*) exit 0 ;;
esac
[ -e "$FAKE_DIR/exit_now" ] && exit 0
trap 'echo hup >> "$FAKE_DIR/hups"' HUP
trap 'exit 0' TERM
while :; do sleep 0.05; done
"""

ALLOWLIST = (
    "# opencitadel-egress-policy mode=allowlist version=4\n"
    "acl opencitadel_egress_allowlist dstdomain -n .example.com\n"
    "http_access allow opencitadel_egress_allowlist\n"
    "http_access deny all\n"
)


class _Env:
    def __init__(self, tmp_path: Path) -> None:
        self.fake = tmp_path / "fake"
        self.fake.mkdir(parents=True)
        self.conf = tmp_path / "opencitadel.d"
        self.conf.mkdir()
        self.active = tmp_path / "active"
        squid = self.fake / "squid"
        squid.write_text(FAKE_SQUID)
        squid.chmod(0o755)
        self.squid = squid

    def environ(self, **extra: str) -> dict[str, str]:
        return {
            "PATH": os.environ["PATH"],
            "FAKE_DIR": str(self.fake),
            "SQUID_BIN": str(self.squid),
            "SQUID_CONF": str(self.fake / "squid.conf"),
            "EGRESS_CONF_DIR": str(self.conf),
            "EGRESS_ACTIVE_DIR": str(self.active),
            "EGRESS_CONF_POLL_SECONDS": "1",
            **extra,
        }

    def run_once(self, **extra: str) -> subprocess.CompletedProcess:
        (self.fake / "exit_now").touch()
        return subprocess.run(
            [BASH, str(ENTRYPOINT)],
            env=self.environ(**extra),
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )

    def rules(self) -> list[str]:
        text = (self.active / "allowlist.conf").read_text()
        return [line for line in text.splitlines() if line and not line.startswith("#")]

    def status(self) -> str:
        return (self.active / "status").read_text().strip()


@pytest.mark.parametrize(
    ("mode", "rule"),
    [
        (None, "http_access allow all"),
        ("denylist", "http_access allow all"),
        ("allowlist", "http_access deny all"),
    ],
)
def test_nothing_published_activates_the_mode_seed(tmp_path, mode, rule) -> None:
    env = _Env(tmp_path)

    completed = env.run_once(**({"EGRESS_PROXY_MODE": mode} if mode else {}))

    assert completed.returncode == 0, completed.stderr
    assert env.rules() == [rule]
    assert env.status() == "ok"
    assert sorted(p.name for p in env.active.iterdir()) == ["allowlist.conf", "status"]


def test_valid_published_include_becomes_active(tmp_path) -> None:
    env = _Env(tmp_path)
    (env.conf / "allowlist.conf").write_text(ALLOWLIST)

    completed = env.run_once(EGRESS_PROXY_MODE="denylist")

    assert completed.returncode == 0, completed.stderr
    assert (env.active / "allowlist.conf").read_text() == ALLOWLIST
    assert env.status() == "ok"


@pytest.mark.parametrize(
    "hostile",
    [
        "http_access allow localnet\n",
        "acl opencitadel_egress_allowlist dstdomain -n .example.com .evil.test\n",
        "acl opencitadel_egress_allowlist dstdomain .example.com\n",
        "acl opencitadel_egress_allowlist dstdomain -n .example.com\\\nhttp_access allow all\n",
        "include /etc/passwd\n",
        "http_access deny all\r\n",
        "acl opencitadel_egress_allowlist dstdomain -n .exa\tmple.com\n",
        "acl opencitadel_egress_allowlist dstdomain -n .bücher.example\n",
        "http_port 3129\n",
        "acl opencitadel_egress_allowlist dstdomain -n .-bad.example.com\n",
    ],
)
def test_rejected_published_include_falls_back_to_the_seed_at_startup(tmp_path, hostile) -> None:
    env = _Env(tmp_path)
    (env.conf / "allowlist.conf").write_text("# header\n" + hostile)

    completed = env.run_once(EGRESS_PROXY_MODE="allowlist")

    assert completed.returncode == 0, completed.stderr
    assert env.rules() == ["http_access deny all"]
    assert env.status() == "rejected"
    assert "ERROR" in completed.stderr


def test_every_rendered_include_passes_the_entrypoint_grammar(tmp_path) -> None:
    from app.infrastructure.egress.squid_config import render_allowlist_conf

    for mode, hosts in (
        ("denylist", ()),
        ("allowlist", ()),
        ("allowlist", ("example.com", "bücher.example", "a-b.c0.example.org")),
    ):
        env = _Env(tmp_path / f"{mode}{len(hosts)}")
        (env.conf / "allowlist.conf").write_text(
            "# opencitadel-egress-policy mode=allowlist version=1\n"
            + render_allowlist_conf(mode=mode, allowlist=hosts)
        )

        completed = env.run_once(EGRESS_PROXY_MODE="allowlist")

        assert completed.returncode == 0, completed.stderr
        assert env.status() == "ok", completed.stderr


def test_include_failing_squid_parse_falls_back_to_the_seed(tmp_path) -> None:
    env = _Env(tmp_path)
    (env.conf / "allowlist.conf").write_text(ALLOWLIST)
    (env.fake / "parse_fail").touch()

    completed = env.run_once(EGRESS_PROXY_MODE="allowlist")

    # The seed itself must parse too; with parse failing everywhere the
    # entrypoint refuses to start instead of running an unchecked config.
    assert completed.returncode == 78
    assert "refusing to start" in completed.stderr


def test_unknown_seed_mode_is_rejected_before_anything_is_written(tmp_path) -> None:
    env = _Env(tmp_path)

    completed = env.run_once(EGRESS_PROXY_MODE="allow all")

    assert completed.returncode == 64
    assert "EGRESS_PROXY_MODE must be denylist or allowlist" in completed.stderr
    assert not env.active.exists()


def _wait_for(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


def _publish(env: _Env, content: str) -> None:
    temp = env.conf / ".allowlist.conf.tmp"
    temp.write_text(content)
    temp.replace(env.conf / "allowlist.conf")


def test_running_proxy_reloads_accepted_changes_and_keeps_config_on_rejection(
    tmp_path,
) -> None:
    env = _Env(tmp_path)
    process = subprocess.Popen(
        [BASH, str(ENTRYPOINT)],
        env=env.environ(EGRESS_PROXY_MODE="allowlist"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    hups = env.fake / "hups"
    try:
        assert _wait_for(lambda: (env.active / "status").exists())
        assert env.rules() == ["http_access deny all"]

        _publish(env, ALLOWLIST)
        assert _wait_for(lambda: hups.exists() and hups.read_text().count("hup") == 1)
        assert (env.active / "allowlist.conf").read_text() == ALLOWLIST
        assert env.status() == "ok"

        _publish(env, ALLOWLIST + "http_access allow all\\\n")
        assert _wait_for(lambda: env.status() == "rejected")
        assert (env.active / "allowlist.conf").read_text() == ALLOWLIST

        (env.fake / "parse_fail").touch()
        _publish(env, ALLOWLIST.replace("example.com", "example.org"))
        time.sleep(2.5)
        assert (env.active / "allowlist.conf").read_text() == ALLOWLIST
        assert hups.read_text().count("hup") == 1
    finally:
        process.send_signal(signal.SIGTERM)
        _, stderr = process.communicate(timeout=15)
    assert process.returncode == 0, stderr
    assert "received TERM" in stderr
    assert "failed squid -k parse" in stderr
