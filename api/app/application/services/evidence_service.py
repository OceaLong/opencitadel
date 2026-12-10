"""Session evidence package builder (ZIP + PDF summary).

Signing and trust model (the Task 24 offline verifier implements exactly this):

* ``manifest.json`` lists every other member in ``file_hashes`` (sha256),
  including ``signing-keys.json``. Exactly two members are intentionally
  outside it, because they sign it: ``signatures.json`` and the historical
  ``chain-signature.txt`` (plus the anchor receipt members of an anchored
  package, see below). A verifier rejects any other member that is not
  listed, and any listed member whose hash differs.
* ``signatures.json`` lists signatures over the exact ``manifest.json`` bytes:
  Ed25519 (active key of the ``evidence_signing_keys`` ring, when configured)
  and the compatibility HMAC-SHA256 (``AUDIT_SIGNING_KEY``). Each entry is
  matched by ``(algorithm, key_id)``; ``signed`` names the covered member.
* Trusted public keys come from ``GET /api/compliance/signing-keys`` (or an
  archived copy of it), never from the package alone. The embedded
  ``signing-keys.json`` must match the trusted set for every key it lists; it
  only makes offline checks convenient and lets the manifest commit to it.
* A signature made while another replica rotated the key is re-made with the
  new active key (bounded retry), so packages are signed by the active key.
* Anchoring (``anchor=true`` with ``EVIDENCE_ANCHOR`` configured): the manifest
  is built with ``anchor.status = "anchored"`` and signed, then a receipt over
  ``sha256(manifest.json bytes)`` is requested. The receipt is written to
  ``anchor/receipt.bin`` (verbatim) and ``anchor/receipt.json`` (digest, kind,
  receipt hash). Like the signatures, these two members cover the manifest and
  so cannot be listed in it; a verifier accepts them only when the manifest
  says ``anchored``. On any anchoring failure the manifest is rebuilt with
  ``anchor_unavailable`` and re-signed, and the export continues.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from app.application.execution import activity_types
from app.application.ports.anchor import (
    ANCHOR_KIND_NONE,
    ANCHOR_STATUS_ANCHORED,
    ANCHOR_STATUS_UNAVAILABLE,
    AnchorAdapter,
    AnchorReceipt,
    EvidenceAnchorRecorderPort,
)
from app.application.ports.observability import GovernanceCounter
from app.application.ports.queries import EvidenceSessionQueryPort
from app.application.ports.reporting import (
    EvidenceSignerPort,
    EvidenceSigningKeysPort,
    ReportRendererPort,
)
from app.application.services.artifact_service import ArtifactService
from app.application.services.audit_service import AuditService
from app.application.services.execution_evidence_collector import (
    ExecutionEvidenceCollector,
    ExecutionEvidenceSourcePort,
)
from app.application.services.governance_profile_service import GovernanceProfileService
from app.domain.errors import NotFoundError
from app.domain.models.scope import OwnerScope
from app.domain.repositories.uow import IUnitOfWork
from app.domain.services.audit_chain import canonical as canonical_json
from app.domain.utils.audit_redaction import redact_value, scrub_secret_patterns

logger = logging.getLogger(__name__)

DEFAULT_EVIDENCE_MAX_CONTENT_BYTES = 1_048_576


class EvidenceSessionNotFoundError(ValueError):
    """The session to export does not exist (or has no owner scope)."""


# Fixed entry timestamp: equal inputs give equal member bytes and headers.
_ZIP_DATE_TIME = (1980, 1, 1, 0, 0, 0)


def _md_value(key: str, value: Any) -> str:
    """Redact then render a single profile field for Markdown, treating
    None/missing uniformly as '-' (mirrors patrol_report_service's
    deterministic-render-only-persisted-fields discipline).

    Two-layer defense, same as PatrolReportService: ``redact_value`` masks
    by field *name* (password/token/... keys) and known PII shapes
    (email/phone); ``scrub_secret_patterns`` additionally regex-scans the
    rendered text itself, so a credential pasted into a freeform field
    (e.g. approval feedback) that isn't caught by the key check still gets
    caught here.
    """
    if value is None:
        return "-"
    safe = redact_value(key, value)
    text = scrub_secret_patterns(safe)
    return text.replace("|", "\\|").replace("\n", " ") or "-"


def _redact_profile_for_export(key: str, value: Any) -> Any:
    """Recursively apply the same two-layer redaction as ``_md_value`` to a
    governance profile before it is serialized to JSON, so
    governance-profile.json gets the same free-text secret scrubbing as
    governance-profile.md rather than only the key-based pass."""
    if isinstance(value, str):
        return scrub_secret_patterns(redact_value(key, value))
    if isinstance(value, dict):
        return {k: _redact_profile_for_export(k, v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_profile_for_export(key, item) for item in value]
    return value


def render_governance_profile_md(profile: dict[str, Any]) -> bytes:
    """Deterministic, LLM-free Markdown rendering of a governance profile.

    Pure function: same input dict always yields the same bytes. All
    string fields are redacted via ``redact_value`` before interpolation,
    matching the defense-in-depth pattern used by PatrolReportService.
    """
    session = profile.get("session") or {}
    chain = profile.get("chain") or {}
    runs = profile.get("runs") or []
    approvals = profile.get("approvals") or []
    activities = profile.get("activities") or []

    lines: list[str] = [
        f"# 治理档案: {_md_value('id', session.get('id'))}",
        "",
        "## Session 概要",
        "",
        f"- 标题: {_md_value('title', session.get('title'))}",
        f"- 所有者: {_md_value('owner_user_id', session.get('owner_user_id'))}",
        f"- 团队: {_md_value('team_id', session.get('team_id'))}",
        f"- 状态: {_md_value('status', session.get('status'))}",
        f"- Operator Scope: {_md_value('operator_scope', session.get('operator_scope'))}",
        f"- Operator Domains: {_md_value('operator_domains', session.get('operator_domains'))}",
        f"- 创建时间: {_md_value('created_at', session.get('created_at'))}",
        f"- 更新时间: {_md_value('updated_at', session.get('updated_at'))}",
        (
            f"- 执行事件链校验: {'通过' if chain.get('verified') else '异常'} "
            f"(`{chain.get('checked_runs')}` Runs / `{chain.get('checked_entries')}` 事件)"
        ),
        "",
        "## Run 时间线",
        "",
        "| Run ID | 类型 | 状态 | 创建时间 | 终止时间 |",
        "| --- | --- | --- | --- | --- |",
    ]
    if runs:
        lines.extend(
            (
                "| "
                + " | ".join(
                    [
                        _md_value("run_id", row.get("run_id")),
                        _md_value("family", row.get("family")),
                        _md_value("status", row.get("status")),
                        _md_value("created_at", row.get("created_at")),
                        _md_value("terminal_at", row.get("terminal_at")),
                    ]
                )
                + " |"
            )
            for row in runs
        )
    else:
        lines.append("| - | - | - | - | - |")

    lines.extend(
        [
            "",
            "## 审批时间线",
            "",
            "| 请求时间 | 决定时间 | 状态 | 操作者 | 对象 | Approval ID | 反馈 |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    if approvals:
        lines.extend(
            (
                "| "
                + " | ".join(
                    [
                        _md_value("requested_at", row.get("requested_at")),
                        _md_value("decided_at", row.get("decided_at")),
                        _md_value("status", row.get("status")),
                        _md_value("decided_by_user_id", row.get("decided_by_user_id")),
                        _md_value("subject_label", row.get("subject_label")),
                        _md_value("approval_id", row.get("approval_id")),
                        _md_value("feedback", row.get("feedback")),
                    ]
                )
                + " |"
            )
            for row in approvals
        )
    else:
        lines.append("| - | - | - | - | - | - | - |")

    lines.extend(
        [
            "",
            "## Activity 时间线",
            "",
            "| 创建时间 | Activity ID | 类型 | 状态 | 尝试 | 失败代码 |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )
    if activities:
        lines.extend(
            (
                "| "
                + " | ".join(
                    [
                        _md_value("created_at", row.get("created_at")),
                        _md_value("activity_id", row.get("activity_id")),
                        _md_value("activity_type", row.get("activity_type")),
                        _md_value("status", row.get("status")),
                        _md_value("attempt", row.get("attempt")),
                        _md_value("failure_code", row.get("failure_code")),
                    ]
                )
                + " |"
            )
            for row in activities
        )
    else:
        lines.append("| - | - | - | - | - | - |")

    lines.append("")
    return ("\n".join(lines).rstrip() + "\n").encode("utf-8")


MAX_MANIFEST_SIGNING_ATTEMPTS = 3


class EvidenceSigningRace(RuntimeError):
    """The active signing key kept rotating while a manifest was being signed."""


async def resolve_manifest_signing(
    keyring: EvidenceSigningKeysPort | None,
) -> tuple[EvidenceSignerPort | None, list[dict[str, Any]]]:
    """The active Ed25519 signer and the published keys (empty without a key ring).

    The signer is resolved first, then the key list, so a concurrent rotation
    can only add keys after the signer's (the signer's key is always listed).
    """
    if keyring is None:
        return None, []
    signer = await keyring.active_signer()
    keys = await keyring.public_keys()
    if signer is not None and signer.key_id not in {key["key_id"] for key in keys}:
        raise RuntimeError(f"evidence signing key [{signer.key_id}] is not published")
    return signer, keys


def signing_keys_json(keys: list[dict[str, Any]]) -> bytes:
    """``signing-keys.json``: public keys for offline verification. Written
    before the manifest so the signed manifest commits to the key set."""
    return json.dumps(keys, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")


async def sign_manifest(
    keyring: EvidenceSigningKeysPort | None,
    build_manifest: Callable[[bytes], bytes],
) -> tuple[bytes, bytes, dict[str, str] | None]:
    """Build and Ed25519-sign a manifest that commits to ``signing-keys.json``.

    ``build_manifest(signing_keys_json)`` returns the exact manifest bytes. After
    signing, the key is re-checked against the database: if another replica
    rotated it meanwhile, the manifest is rebuilt and signed with the new active
    key (bounded, ``MAX_MANIFEST_SIGNING_ATTEMPTS``). Returns the key list bytes,
    the manifest bytes and the Ed25519 ``signatures.json`` entry (None when
    asymmetric signing is not configured).
    """
    for _attempt in range(MAX_MANIFEST_SIGNING_ATTEMPTS):
        signer, keys = await resolve_manifest_signing(keyring)
        keys_json = signing_keys_json(keys)
        manifest_bytes = build_manifest(keys_json)
        if signer is None or keyring is None:
            return keys_json, manifest_bytes, None
        entry = {
            "algorithm": signer.algorithm,
            "key_id": signer.key_id,
            "signature": signer.sign(manifest_bytes),
            "signed": "manifest.json",
        }
        if await keyring.active_key_id() == signer.key_id:
            return keys_json, manifest_bytes, entry
    raise EvidenceSigningRace(
        "the evidence signing key rotated repeatedly during export; retry the export"
    )


def signatures_json(
    asymmetric: dict[str, str] | None,
    *,
    hmac_signer: EvidenceSignerPort,
    hmac_signature: str,
) -> bytes:
    """``signatures.json``: every signature over the exact ``manifest.json`` bytes.

    Entries are matched by ``(algorithm, key_id)``; ``signed`` names the member
    they cover. The file (like ``chain-signature.txt``) cannot be listed in the
    manifest it signs, so verifiers accept exactly these two unlisted members.
    """
    signatures: list[dict[str, str]] = []
    if asymmetric is not None:
        signatures.append(asymmetric)
    signatures.append(
        {
            "algorithm": hmac_signer.algorithm,
            "key_id": hmac_signer.key_id,
            "signature": hmac_signature,
            "signed": "manifest.json",
        }
    )
    return json.dumps(signatures, ensure_ascii=False, indent=2).encode("utf-8")


# Exports that asked for an anchor and were marked anchor_unavailable.
_ANCHOR_UNAVAILABLE = GovernanceCounter("evidence_anchor_unavailable_total")
ANCHOR_RECEIPT_MEMBER = "anchor/receipt.bin"
ANCHOR_RECEIPT_JSON_MEMBER = "anchor/receipt.json"


def anchor_receipt_json(receipt: AnchorReceipt, manifest_bytes: bytes) -> bytes:
    """``anchor/receipt.json``: what the receipt covers and how to check it."""
    issued_at = receipt.issued_at.astimezone(UTC).replace(microsecond=0)
    nonce = {"nonce": receipt.nonce} if receipt.nonce is not None else {}
    return json.dumps(
        {
            **nonce,
            "digest_algorithm": "sha256",
            "digest_hex": hashlib.sha256(manifest_bytes).hexdigest(),
            "issued_at": issued_at.isoformat().replace("+00:00", "Z"),
            "kind": receipt.kind,
            "receipt": ANCHOR_RECEIPT_MEMBER,
            "receipt_sha256": hashlib.sha256(receipt.receipt).hexdigest(),
            "signed": "manifest.json",
            "verifier_hint": receipt.verifier_hint,
        },
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    ).encode("utf-8")


class EvidenceService:
    def __init__(
        self,
        uow_factory: Callable[[], IUnitOfWork],
        audit_service: AuditService,
        artifact_service: ArtifactService,
        governance_profile_service: GovernanceProfileService,
        report_renderer: ReportRendererPort,
        evidence_signer: EvidenceSignerPort,
        session_query: EvidenceSessionQueryPort,
        *,
        execution_source: ExecutionEvidenceSourcePort | None = None,
        max_content_bytes: int = DEFAULT_EVIDENCE_MAX_CONTENT_BYTES,
        signing_keyring: EvidenceSigningKeysPort | None = None,
        anchor_adapter: AnchorAdapter | None = None,
        anchor_recorder: EvidenceAnchorRecorderPort | None = None,
    ) -> None:
        self._anchor_adapter = (
            anchor_adapter
            if anchor_adapter is not None and anchor_adapter.kind != ANCHOR_KIND_NONE
            else None
        )
        self._anchor_recorder = anchor_recorder
        self._uow_factory = uow_factory
        self._audit_service = audit_service
        self._artifact_service = artifact_service
        self._governance_profile_service = governance_profile_service
        self._report_renderer = report_renderer
        self._evidence_signer = evidence_signer
        self._signing_keyring = signing_keyring
        self._session_query = session_query
        self._execution = (
            ExecutionEvidenceCollector(execution_source, max_content_bytes=max_content_bytes)
            if execution_source is not None
            else None
        )

    async def signing_public_keys(self) -> list[dict[str, Any]]:
        """Published evidence signing keys (public keys only; active and retired)."""
        if self._signing_keyring is None:
            return []
        return await self._signing_keyring.public_keys()

    async def list_evidence_sessions(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        sessions = await self._session_query.list_sessions(limit=limit, offset=offset)

        items: list[dict[str, Any]] = []
        for record in sessions:
            session_id = record.session_id
            if record.team_id:
                scope = OwnerScope.team("evidence-auditor", record.team_id)
            elif record.owner_user_id:
                scope = OwnerScope.personal(record.owner_user_id)
            else:
                continue
            try:
                profile = await self._governance_profile_service.build_profile(
                    session_id,
                    scope=scope,
                )
            except NotFoundError:
                # One inconsistent row (e.g. a session no longer visible in its
                # reconstructed scope) must not 404 the whole compliance
                # listing; such a row has no buildable evidence profile anyway.
                logger.warning("evidence listing skipped session %s: 治理画像不可构建", session_id)
                continue
            items.append(
                {
                    "session_id": session_id,
                    "title": record.title,
                    "owner_user_id": record.owner_user_id,
                    "team_id": record.team_id,
                    "operator_scope": record.operator_scope,
                    "status": record.status,
                    "updated_at": record.updated_at.isoformat() if record.updated_at else None,
                    "chain_ok": profile["chain"]["verified"],
                    "tool_invocation_count": sum(
                        1
                        for activity in profile["activities"]
                        if activity["activity_type"] == activity_types.TOOL_CALL
                    ),
                    "governance_action_count": len(profile["approvals"]),
                }
            )
        return items

    async def build_session_evidence_package(
        self,
        session_id: str,
        scope: OwnerScope | None = None,
        *,
        include_content: bool = False,
        anchor: bool = False,
        signed: bool = True,
    ) -> bytes:
        """Build the session evidence ZIP.

        ``include_content`` adds sanitized captured bodies under
        ``execution/content/`` (bounded by ``max_content_bytes``); callers gate
        it on an elevated role and audit the export. ``anchor`` requests a
        receipt over ``sha256(manifest.json)`` from the configured anchor
        adapter; without one, or when it fails, the manifest is marked
        ``anchor_unavailable`` and the export continues.
        ``signed=False`` skips the Ed25519 signature (``signing-keys.json`` is
        then empty): for callers that replace the manifest and its signatures
        (the patrol export signs its own manifest).
        """
        package, _summary = await self.build_session_evidence_package_with_summary(
            session_id, scope, include_content=include_content, anchor=anchor, signed=signed
        )
        return package

    async def build_session_evidence_package_with_summary(
        self,
        session_id: str,
        scope: OwnerScope | None = None,
        *,
        include_content: bool = False,
        anchor: bool = False,
        signed: bool = True,
    ) -> tuple[bytes, dict[str, Any]]:
        """The package and a summary for the export audit record.

        Raises ``EvidenceSessionNotFoundError`` only when the session is absent
        (or has no owner scope); every other failure propagates unchanged.
        """
        async with self._uow_factory() as uow:
            session = await uow.session.get_by_id(session_id, scope=scope)
            if not session:
                raise EvidenceSessionNotFoundError(f"会话[{session_id}]不存在")
        resolved_scope = scope
        if resolved_scope is None:
            if session.team_id:
                resolved_scope = OwnerScope.team("evidence-auditor", session.team_id)
            elif session.owner_user_id:
                resolved_scope = OwnerScope.personal(session.owner_user_id)
            else:
                raise EvidenceSessionNotFoundError(f"会话[{session_id}]没有所有权作用域")

        audit_chain = await self._audit_service.verify_session_chain(session_id)
        audit_json = await self._audit_service.build_session_audit_report_json(session_id)
        audit_md = await self._audit_service.build_session_audit_report(session_id)

        async with self._uow_factory() as uow:
            chained = await uow.audit.list_chained(resource_id=session_id)
        chain_by_id = {log.id: log for log in chained}
        for entry in audit_json.get("entries", []):
            log = chain_by_id.get(entry.get("id", ""))
            if log:
                entry["chain_seq"] = log.chain_seq
                entry["prev_hash"] = log.prev_hash
                entry["entry_hash"] = log.entry_hash

        artifacts = await self._artifact_service.list_by_session(
            session_id,
            scope=resolved_scope,
        )
        artifact_files: dict[str, bytes] = {}
        for art in artifacts:
            content = await self._artifact_service.get_content(
                art.id,
                scope=resolved_scope,
                sanitize_html=False,
            )
            ext = "md" if art.kind == "doc" else "html"
            artifact_files[f"artifacts/{art.id}.{ext}"] = content

        profile = await self._governance_profile_service.build_profile(
            session_id,
            scope=resolved_scope,
        )
        governance_profile_json = canonical_json(_redact_profile_for_export("", profile)).encode(
            "utf-8"
        )
        governance_profile_md = render_governance_profile_md(profile)

        file_hashes: dict[str, str] = {}
        buffer = io.BytesIO()
        pdf_skipped = False
        pdf_bytes: bytes | None = None

        summary_markdown = (
            f"Session: {session_id}\n\n"
            f"- Operator scope: {session.operator_scope}\n"
            f"- 执行事件链: {'通过' if profile['chain']['verified'] else '异常'}\n"
            f"- Runs: {len(profile['runs'])}\n"
            f"- Activities: {len(profile['activities'])}\n"
            f"- Approvals: {len(profile['approvals'])}\n"
        )
        pdf_bytes = self._report_renderer.render_pdf(
            markdown=summary_markdown,
            title="证据摘要",
        )
        pdf_skipped = pdf_bytes is None

        # Ed25519 signer first, then the key list, so a concurrent rotation can
        # only add keys after the signer's (the signer's key is always listed).
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:

            def _add(name: str, data: bytes) -> None:
                if name in file_hashes:
                    raise ValueError(f"duplicate evidence package member {name}")
                info = zipfile.ZipInfo(name, date_time=_ZIP_DATE_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(info, data)
                file_hashes[name] = hashlib.sha256(data).hexdigest()

            _add("audit.json", json.dumps(audit_json, ensure_ascii=False, indent=2).encode("utf-8"))
            _add("audit-report.md", audit_md.encode("utf-8"))
            _add("governance-profile.json", governance_profile_json)
            _add("governance-profile.md", governance_profile_md)
            for name, data in artifact_files.items():
                _add(name, data)
            if pdf_bytes:
                _add("evidence-summary.pdf", pdf_bytes)
            execution_section: dict[str, Any] | None = None
            if self._execution is not None:
                execution_section = await self._execution.write(
                    _add,
                    run_ids=[str(run["run_id"]) for run in profile["runs"]],
                    owner_scope=resolved_scope,
                    include_content=include_content,
                )

            # Public keys for offline verification; hashed into the manifest so
            # the signed manifest commits to the published key set.
            base_manifest: dict[str, Any] = {
                "session_id": session_id,
                "title": session.title,
                "operator_scope": session.operator_scope,
                "operator_domains": session.operator_domains,
                "generated_at": datetime.now(UTC)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z"),
                "execution_chain_verification": profile["chain"],
                "audit_chain_verification": audit_chain,
                "pdf": "skipped" if pdf_skipped else "included",
                "execution": execution_section
                if execution_section is not None
                else {"status": "unavailable", "include_content": include_content},
            }
            adapter = self._anchor_adapter if anchor else None

            def anchor_section(status: str) -> dict[str, Any]:
                if not anchor:
                    return {"requested": False, "status": "not_requested"}
                kind = adapter.kind if adapter is not None else ANCHOR_KIND_NONE
                return {"requested": True, "status": status, "kind": kind}

            def manifest_builder(status: str) -> Callable[[bytes], bytes]:
                def build_manifest(keys_json: bytes) -> bytes:
                    hashes = {
                        **file_hashes,
                        "signing-keys.json": hashlib.sha256(keys_json).hexdigest(),
                    }
                    manifest = {
                        **base_manifest,
                        "anchor": anchor_section(status),
                        "file_hashes": dict(sorted(hashes.items())),
                    }
                    return json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")

                return build_manifest

            keyring = self._signing_keyring if signed else None
            keys_json, manifest_bytes, asymmetric = await sign_manifest(
                keyring,
                manifest_builder(
                    ANCHOR_STATUS_ANCHORED if adapter is not None else ANCHOR_STATUS_UNAVAILABLE
                ),
            )
            receipt: AnchorReceipt | None = None
            if adapter is not None:
                receipt = await self._request_anchor(adapter, manifest_bytes)
                if receipt is None:
                    # The manifest must not claim an anchor it does not carry.
                    keys_json, manifest_bytes, asymmetric = await sign_manifest(
                        keyring, manifest_builder(ANCHOR_STATUS_UNAVAILABLE)
                    )
                await self._record_anchor(adapter.kind, manifest_bytes, receipt)
            if anchor and receipt is None:
                _ANCHOR_UNAVAILABLE.add(
                    1, {"kind": adapter.kind if adapter is not None else ANCHOR_KIND_NONE}
                )
            _add("signing-keys.json", keys_json)
            _add("manifest.json", manifest_bytes)

            sig = self._evidence_signer.sign(manifest_bytes)
            sig_text = (
                f"manifest HMAC-SHA256: {sig}\n"
                "Verify: HMAC-SHA256("
                f"AUDIT_SIGNING_KEY[{self._evidence_signer.key_id}], "
                "manifest.json bytes)\n"
            ).encode()
            _add("chain-signature.txt", sig_text)

            # Signatures over the exact manifest.json bytes written above.
            _add(
                "signatures.json",
                signatures_json(asymmetric, hmac_signer=self._evidence_signer, hmac_signature=sig),
            )
            if receipt is not None:
                # Receipts over the manifest: outside file_hashes, like signatures.json.
                _add(ANCHOR_RECEIPT_MEMBER, receipt.receipt)
                _add(ANCHOR_RECEIPT_JSON_MEMBER, anchor_receipt_json(receipt, manifest_bytes))

        package = buffer.getvalue()
        section = execution_section or {}
        return package, {
            "package_sha256": hashlib.sha256(package).hexdigest(),
            "content_bytes": int(section.get("content_bytes", 0)),
            "content_truncated": bool(section.get("content_truncated", False)),
        }

    async def _request_anchor(
        self, adapter: AnchorAdapter, manifest_bytes: bytes
    ) -> AnchorReceipt | None:
        """A receipt over sha256(manifest.json), or None: anchoring never blocks an export."""
        try:
            return await adapter.anchor(hashlib.sha256(manifest_bytes).digest())
        except Exception as error:  # noqa: BLE001 - anchoring never blocks an export
            logger.warning(
                "evidence anchor unavailable (%s): %s",
                adapter.kind,
                error if isinstance(error, RuntimeError) else type(error).__name__,
            )
            return None

    async def _record_anchor(
        self, kind: str, manifest_bytes: bytes, receipt: AnchorReceipt | None
    ) -> None:
        if self._anchor_recorder is None:
            return
        try:
            await self._anchor_recorder.record(
                package_digest=hashlib.sha256(manifest_bytes).hexdigest(),
                kind=kind,
                status=ANCHOR_STATUS_ANCHORED if receipt is not None else ANCHOR_STATUS_UNAVAILABLE,
                receipt=receipt.receipt if receipt is not None else None,
            )
        except Exception:
            # The receipt travels in the package; the table is an index of it.
            logger.warning(
                "evidence anchor record could not be persisted (%s)", kind, exc_info=True
            )
