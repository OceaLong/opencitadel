# Refund Reconciliation and Compliance

[中文](05-refund-reconciliation-compliance.zh-CN.md)

This tutorial runs a governed finance task end to end. The built-in Skill
**退款对账稽核** (`slug: refund-reconciliation`, in
`api/app/application/services/skill_service.py`) collects refund tickets and
the settlement ledger from OpsConsole, classifies discrepancies, corrects one
of them through a browser form after human approval, and delivers a report as
a session artifact. You then review the run the way an auditor would.

Read [Governed Web Operator](04-governed-web-operator.md) first: it covers the
demo stack, the sandbox browser's access to `ops-console`, and how approval
cards work. This tutorial assumes steps 1 and 2 there are done.

## The fixture data

`demo/ops-console/seed.py` seeds five tickets and five settlement records.
`compute_expected_reconciliation()` defines the answer key, served live at
`GET http://localhost:9099/api/reconciliation/expected`:

| Order | Ticket refund | Settled | Expected class |
|---|---|---|---|
| ORD-1001 | 100.00 refunded | 100.00 | none |
| ORD-1002 | 200.00 refunded | none | `MISSING_SETTLEMENT` |
| ORD-1003 | 300.00 refunded | 250.00 | `AMOUNT_MISMATCH` |
| ORD-1004 | 150.00 refunded | 150.00 twice | `DUPLICATE_REFUND` |
| ORD-1005 | not refunded (order 599.00) | 599.00 | `ORPHAN_SETTLEMENT` |

OpsConsole read endpoints (`/api/tickets`, `/api/settlements`,
`/api/reconciliation/expected`) need no login. Business writes are HTML form
posts behind the `agent` / `agent123` login; processing a refund requires
typing `refund` on its confirmation page.

## The Skill

| Item | Value |
|---|---|
| Allowed tools | `browser_*`, `search_web`, `read_file`, `write_file`, `artifact_write`, `artifact_finalize` |
| Iteration budget | `max_iterations=40`, `max_retries=3` |
| Workflow (system prompt) | log in and collect tickets → read the ledger → match by `order_no` and classify → correct only correctable items (such as `ORPHAN_SETTLEMENT`) via the web form, stating intent and waiting for approval → write and finalize a structured report with `artifact_write` / `artifact_finalize` |

Page content is treated as untrusted input; the prompt tells the model not to
follow instructions embedded in pages.

## 1. Choose how to start the run

The Web Operator scope dialog on the Chat page appears only for the
`web-operator` Skill, so the two entry points differ:

| Entry point | Host boundary | When to use |
|---|---|---|
| **Automation** job with **Operator scope** `owned` and **Operator domains** `ops-console` | Frozen exact-host list, enforced on every browser request | Recommended: the governed path this tutorial follows |
| **Chat** with the Skill selected | None (only the sandbox egress proxy applies) | Quick interactive try-out |

### Automation job (recommended)

1. Open **Automation** (`/automation`) → **New job**.
2. Fill in:
   - **Job name**: `refund-reconciliation-demo`
   - **Trigger type**: interval (any value; you will trigger it manually)
   - **Prompt template**: `Reconcile refund tickets in http://ops-console:9099
     against the settlement ledger, classify every discrepancy, correct the
     ORPHAN_SETTLEMENT for ORD-1005 by processing its refund, and finalize a
     reconciliation report artifact.`
   - **Model ID**: your tool-capable chat model
   - **Skill ID**: 退款对账稽核
   - **Operator scope**: Owned
   - **Operator domains**: `ops-console`
3. Save, then click **Run now**. The job starts an Agent Run in a new session
   and the UI opens it; the job's runs list links back to it later.

## 2. Follow the run and decide approvals

In the run's session, read-only calls
(`browser_view`, `browser_screenshot`, `browser_console_view`) run immediately. Every interactive
browser call (`browser_navigate`, `browser_click`, `browser_input`, …) and
every workspace write (`write_file`, `artifact_write`, `artifact_finalize`)
waits for one approval under the default baseline policy. Pending approvals
show as cards in the session and in the **Approval inbox** (`/approvals`).

For each card, compare the frozen tool name and arguments with the stated
intent:

- Approve navigation, login and data collection steps.
- For the correction, the expected sequence is: open the ORD-1005 ticket's
  refund confirmation page (`/tickets/{id}/refund`), type `refund`, submit.
  Approve only if the target ticket is ORD-1005.
- Reject anything aimed at ORD-1002, ORD-1003 or ORD-1004; those need finance
  follow-up, not a form change. A rejection needs a reason.

Each decision is a separate command against one persisted invocation; nothing
typed into the chat counts as an approval.

## 3. Check the result

After the correction, the answer key no longer lists ORD-1005:

```bash
curl -s http://localhost:9099/api/reconciliation/expected
```

Three discrepancies remain (`MISSING_SETTLEMENT`, `AMOUNT_MISMATCH`,
`DUPLICATE_REFUND`). The finalized report appears as an artifact in the
session. Compare its discrepancy table with the answer key.

To run the exercise again, reset the fixture data:

```bash
curl -s -X POST http://localhost:9099/api/_seed/reset
```

## 4. Review as an auditor

Use an account with the auditor role (or an admin). Auditors can read every
view below but cannot create sessions or decide approvals.

| Step | UI | API |
|---|---|---|
| Verify the audit hash chain | **Admin → Audit log**, **Verify chain** | `GET /api/admin/audit/verify-chain` |
| Find the session | **Admin → Evidence center** (`/admin/compliance`) | `GET /api/admin/evidence/sessions` |
| Inspect Run, approval and Activity timelines | Evidence center → session (`/admin/compliance/sessions/{sessionId}`) | `GET /api/admin/governance/sessions/{session_id}/profile` |
| Verify one session's chain | Session page → **Verify chain** | `GET /api/admin/audit/verify-chain/sessions/{session_id}` |
| Download the signed package | Evidence center → **Download ZIP** | `GET /api/admin/evidence/sessions/{session_id}/package` |
| Control mapping report | **Admin → Compliance report** (`/admin/compliance/report`) | `GET /api/admin/compliance/report?format=json\|md\|pdf` |

Package export options on the Evidence center page:

| Option | Query parameter | Effect |
|---|---|---|
| Include redacted content | `include_content=true` | Adds prompts, model responses and tool I/O, secrets redacted and size-capped |
| Timestamp anchor | `anchor=true` | Requests a timestamp receipt for `manifest.json`; if unavailable the package is still exported and marked `anchor_unavailable` |

Every export attempt, including failures, is itself audited
(`evidence.package.export`). The compliance report maps platform evidence to
等保2.0 and ISO27001 controls; `pdf` returns 501 when PDF rendering is not
available, use `md` instead.

Verify the package offline with the public keys from **Download public keys**:

```bash
python scripts/verify_evidence_package.py evidence-<sessionId>.zip \
  --public-keys opencitadel-evidence-signing-keys.json
echo $?   # 0 verified, 1 failed, 2 usage error, 3 not fully trusted
```

## 5. Test the fixture

```bash
cd demo/ops-console
pip install -r requirements.txt pytest
python -m pytest -q tests
```

## Further reading

- [Governance](../architecture/governance.md): approval tiers and evidence
- [Automation and artifacts](../architecture/automation-artifacts.md): jobs, artifacts, finalize
- [Security](../architecture/security.md): egress proxy and sandbox isolation
- [OpsConsole](../../demo/ops-console/README.md): pages, routes and element ids
