# Governed Web Operator

[中文](04-governed-web-operator.zh-CN.md)

The built-in **Web Operator** Skill (`slug: web-operator`, defined in
`api/app/application/services/skill_service.py`) drives a Chromium instance
inside the Run's isolated sandbox. In this tutorial it operates the bundled
OpsConsole ticket backend (`demo/ops-console`) under three controls:

- an **exact-host boundary** declared when the session starts and enforced on
  every browser request;
- **per-invocation approval** of every interactive browser call, decided through
  a dedicated approval command rather than a chat message;
- an **evidence trail** (audit hash chain, execution chain, signed ZIP) you
  verify afterwards.

Time: about 20 minutes once the stack is running.

## Prerequisites

- Docker with Compose v2, and the repository checked out.
- A tool-capable chat model. Either put `DEMO_INFERENCE_BASE_URL`,
  `DEMO_INFERENCE_CREDENTIAL`, `DEMO_INFERENCE_MODEL` (and optionally
  `DEMO_INFERENCE_PROVIDER`, default `openai`) into `.env` before seeding, or
  add an endpoint, model and `chat` binding afterwards in **Settings →
  Inference**.

## 1. Start the stack with the demo profile

```bash
bash scripts/quickstart.sh --demo
```

`--demo` adds the Compose profiles `local`, `patrol` and `demo`, builds the
sandbox image, waits for readiness and runs `python -m app.seed_demo` inside
`opencitadel-api`. The `demo` profile starts `ops-console`, published on host
port `${OPS_CONSOLE_PORT:-9099}`.

| Where you are | OpsConsole URL |
|---|---|
| Your workstation browser | `http://localhost:9099` |
| The sandbox browser (Agent) | `http://ops-console:9099` |

Demo login is `agent` / `agent123`. Inside the sandbox, `localhost` is the
sandbox itself, never your workstation. OpenCitadel is at the URL quickstart
prints (default `http://localhost:8088`).

## 2. Let the sandbox browser reach OpsConsole

Sandbox Chromium is started with `SANDBOX_CHROME_ARGS`, which by default is
`--proxy-server=http://opencitadel-sandbox-egress:3128`. The egress proxy
(`deploy/squid/squid.conf`) always denies private, loopback, link-local and
metadata ranges and only allows ports 80, 443, 8080 and 8443. `ops-console:9099`
is a private Compose address on a non-standard port, so with stock settings the
navigation is refused by the proxy.

For this local demo, let Chromium connect to `ops-console` directly (the
container shares `opencitadel-sandbox-network` with the sandboxes) by setting
in `.env`:

```bash
SANDBOX_CHROME_ARGS="--proxy-server=http://opencitadel-sandbox-egress:3128 --proxy-bypass-list=ops-console"
```

Then re-run `bash scripts/quickstart.sh --demo` so `opencitadel-sandbox-broker`
(which creates the sandbox containers), `opencitadel-api` and
`opencitadel-execution-kernel` are recreated with it; sandboxes created before
the change keep the old flags, so start a new session. The seed is idempotent. Do not add
bypass entries for real internal systems without a security review; see
[Security](../architecture/security.md).

The Operations Policy setting `egress_proxy.mode` (Settings → Runtime policy)
does not change this: `denylist` (default) allows public hosts, `allowlist`
allows only `source_access.url_allowlist` hosts, and both apply the private
range denies first.

## 3. Start a Web Operator session

1. Sign in and open **Chat** (`/`).
2. Pick the **Web Operator** Skill and the chat model.
3. Type the task, for example:
   > Open http://ops-console:9099, sign in as agent/agent123, open ticket
   > ORD-1001, set its status to in_progress and add the note "checked by
   > operator".
4. Sending opens the **Web Operator scope** dialog
   (`ui/src/components/session/operator-scope-dialog.tsx`):
   - **System ownership**: keep **Owned infrastructure** (`owned`). The other
     choice is **Third-party SaaS** (`third_party_saas`).
   - **Allowed domains**: keep the default `ops-console, localhost`.
5. Click **Start Web Operator session**.

The UI sends `operator_scope` and `operator_domains` with
`POST /api/sessions`. The API records an `operator_scope_declared` audit event
and stores both on the session. The dialog only appears for the `web-operator`
Skill; other Skills start without a host boundary unless the session is
created with those fields through the API or an Automation job (step 8).

### How the boundary is enforced

| Layer | Code | Behavior |
|---|---|---|
| Host normalization | `api/app/domain/models/operator.py` | Exact host names: a scheme or port is dropped; paths, query, credentials and `*` wildcards are rejected; lower-cased and IDNA-encoded when the list is edited |
| Navigation | `api/app/infrastructure/external/browser/playwright_browser.py` (`navigate`) | `browser_navigate` to a host outside the list raises before the page loads |
| Every request | same file, `_guard_route` | Sub-resources, redirects and clicks that leave the list are aborted (`blockedbyclient`); `about:`, `blob:`, `data:` pass |
| Run payload | `api/app/application/execution/agent_tool_catalog.py` | The list is frozen into the Run when it starts |

## 4. Approve interactive browser calls

Browser tools have two policies (`api/app/domain/services/tools/browser.py`):

| Tools | Policy | Effect | Baseline tier |
|---|---|---|---|
| `browser_view`, `browser_screenshot`, `browser_console_view` | `WEB_READ` | read_only | T0, runs without approval |
| `browser_navigate`, `browser_restart`, `browser_click`, `browser_input`, `browser_move_mouse`, `browser_press_key`, `browser_select_option`, `browser_scroll_up` / `browser_scroll_down`, `browser_console_exec` | `INTERACTIVE_BROWSER` | interactive | T1, one approval per invocation |

With the default execution policy (`governance.tiers = "baseline"`), every
call that is not read-only (or kernel state) needs one approval. When the Run
asks for one, the session shows an approval card with the frozen tool name,
arguments and risk details:

- **Approve** sends `POST /api/approval-batches/{approval_id}/commands/decide`
  for exactly that persisted invocation. Typing "approved" into the chat does
  nothing.
- **Reject** requires a reason. When several calls wait together, the card
  offers **Approve all** / **Reject all (cancels run)**.
- Pending approvals also appear in the **Approval inbox** (`/approvals`).

Who may approve: in a personal workspace the requester may self-approve; in a
team workspace the baseline policy does not allow self-approval, so another
team member or an approver group decides. A pending approval expires after
Operations Policy `approval.ttl_minutes` (default 1440); the Execution Policy
`governance.on_expire` (default `cancel_run`) decides what happens next. The
`template` tier set and T2 quorum approvals are described in
[Governance](../architecture/governance.md).

The approved call is re-evaluated before it is sent; if the policy changed in
between, the call is refused as policy drift instead of executing under the
old verdict.

## 5. Watch or take over the browser

While the session is running, the workbench shows **Take over browser**. It
opens a VNC view of the sandbox browser. Use it to inspect the page or to fix
something by hand. Manual interaction does not complete a pending tool call or
approval; the Run continues only through its own tool results and approval
decisions.

## 6. Adjust the host list

The operator panel in the session header shows the ownership and allowed
domains. **Allowed domains** opens the **Operator domains** dialog, which replaces the list through
`PATCH /api/sessions/{id}`; an operator session cannot be saved with an empty
list. The new list applies to Runs started after the change.

## 7. Verify the evidence

After the Run ends, as an admin or auditor:

| Step | Where | What to check |
|---|---|---|
| Audit chain | **Admin → Audit log** (`/admin/audit`), **Verify chain** | The append-only audit hash chain is intact; `operator_scope_declared` and approval events are listed |
| Session profile | **Admin → Evidence center** (`/admin/compliance`), open the session | `/admin/compliance/sessions/{sessionId}` shows Run, approval and Activity timelines; **Verify chain** checks the execution chain |
| Evidence package | **Evidence center → Download ZIP** | `manifest.json` lists every member hash plus `operator_scope` and `operator_domains`; signatures are in `signatures.json` and `chain-signature.txt` |

Verify the ZIP offline with **Download public keys** from the same page:

```bash
python scripts/verify_evidence_package.py evidence-<sessionId>.zip \
  --public-keys opencitadel-evidence-signing-keys.json
```

Exit codes: `0` verified, `1` failed, `2` usage error, `3` not fully trusted
(for example, checked only against the keys embedded in the package). The
script needs the `cryptography` package; see [scripts](../../scripts/README.md).

## 8. Schedule the same task

**Automation** (`/automation`) → **New job** has **Operator scope** and
**Operator domains** fields next to **Skill ID** and **Model ID**. An operator
job requires at least one domain. Each firing starts an Agent Run with the
same frozen boundary and the same approval gates; its approvals land in the
Approval inbox. See [Automation and artifacts](../architecture/automation-artifacts.md).

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Navigation error mentioning the proxy, or the page never loads | Step 2 bypass not applied; containers not recreated |
| `operator domain is not allowed: <host>` | The URL host is not in the frozen list; edit the domains and start a new Run. Enter hosts in lower case when starting the session |
| "No model" toast when sending | No `chat` binding; configure Settings → Inference |
| The Run sits in waiting | An approval is pending; check the card or `/approvals` |
| Take over browser is missing | The session is not running, or you are not the session owner in this workspace |

## Further reading

- [Agent capabilities](../architecture/agent-capabilities.md): Skills, tools and the browser pack
- [Governance](../architecture/governance.md): tiers, approvals, Cedar policies
- [Execution kernel](../architecture/execution-kernel.md): Runs, Activities, approvals as events
- [Deployment](../operations/deployment.md): Compose profiles and `.env`
- [OpsConsole](../../demo/ops-console/README.md): demo pages and stable element ids
