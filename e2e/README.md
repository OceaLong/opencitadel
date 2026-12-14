# Full-Stack Acceptance (E2E)

[中文](README.zh-CN.md)

`e2e/` holds the Playwright product suite that drives a real OpenCitadel stack
through its public UI and API: identity, inference control plane, Runtime
Policy, knowledge bases, Agent/Ask execution with SSE, approvals, dynamic
sandboxes, evaluations, analysis, exports, Ops Patrol and cleanup. It needs no
external model key: inference comes from a deterministic fixture provider
registered through the normal control plane.

The suite is **local-only**. It is not part of CI; run it before releases or
when changing execution, sandbox or deployment behavior.

## Running

From the repository root:

```bash
make acceptance-e2e                                   # ./scripts/run-acceptance-e2e.sh
./scripts/run-acceptance-e2e.sh --disposable          # also remove this run's volumes
./scripts/run-acceptance-e2e.sh --playwright-project patrol-admin --disposable
./scripts/run-acceptance-e2e.sh --phase1-browser --disposable
./scripts/run-acceptance-e2e.sh --phase2-context --disposable
```

`scripts/run-acceptance-e2e.sh` runs `python -m scripts.acceptance.runner`
with the API virtualenv (or `uv run --project api`). The runner
(`scripts/acceptance/runner.py`):

1. Allocates a unique Compose project, run id, product namespace and sandbox
   name prefix (`--compose-project-name` / `--run-id` override).
2. Starts `docker-compose.yml` plus `scripts/acceptance/compose.loopback.yml`
   (host ports bound to `127.0.0.1` only) with `.env.e2e` and the profiles
   `local`, `demo`, `patrol` and `acceptance`, then waits for readiness
   (`--readiness-timeout-seconds`, default 300).
3. Runs the dependency-ordered Playwright projects from
   `playwright.config.ts`.
4. Writes evidence under `tmp/acceptance/<run-id>/` (`--evidence-root` must stay
   under `tmp/acceptance`).
5. Drains only resources carrying this run's ownership labels
   (`--shutdown-timeout-seconds`, default 45).

`--playwright-project` (repeatable) selects projects for debugging; such runs
are marked partial and are not a release result. `--phase1-browser` and
`--phase2-context` run focused execution evidence sets
(`phase1-manifest.json`, `phase2-context-manifest.json`) and cannot be combined
with other selections. `--fault playwright|readiness` exists only to test the
runner's own failure handling.

SIGINT/SIGTERM interrupts the owned command process group; after a five-second
grace it is killed. The run is recorded as interrupted, never as a pass, and
cleanup still runs.

## Projects

| Project | Depends on | Specs |
| --- | --- | --- |
| `bootstrap` | none | `bootstrap.setup.ts`: admin login, fixture inference endpoint, models and bindings |
| `identity` | bootstrap | `identity.spec.ts`: login/logout, teams, invitations, workspace isolation, anonymous denial |
| `control-plane` | bootstrap | `control-plane.spec.ts`: inference endpoint/model/probe/bindings/capabilities, Runtime Policy edit/history/restore |
| `resources` | control-plane | `resources.spec.ts`: keyword-only knowledge base build, publication, pinning, partial documents |
| `patrol-admin` | control-plane | `patrol-admin.spec.ts`, `web-operator.spec.ts` |
| `execution` | bootstrap, control-plane, resources, patrol-admin | `execution.spec.ts`, `execution-workbench.spec.ts`, `evaluations.spec.ts`, `execution-analysis.spec.ts`, `evaluation-governance.spec.ts`, `long-running-context.spec.ts` (one worker) |
| `cleanup` | teardown of bootstrap | `cleanup.setup.ts` |

Required acceptance ids per project are listed in
`scripts/acceptance/manifest.py` and validated against
`contracts/acceptance-evidence.schema.json`. The zero-skip reporter
(`reporters/`) fails on any missing, duplicated, skipped, interrupted or failed
required id.

Separate configs cover narrower checks: `artifact-preview.config.ts`,
`analysis-native.config.ts`, `phase1.config.ts`, `phase2-context.config.ts`,
and `meta/playwright.config.ts` (tests of the suite's own helpers, run with
`npm run test:meta`).

## Strict consumers and capacity

For full and `execution` runs that were not cancelled, the runner validates the
native strict report and restoration receipt produced by the run and then runs
the six tests in
`api/tests/app/integration/test_execution_visualization_closed_loop.py`,
retaining `strict-pytest.xml` and requiring six passes with zero skips. This
file needs that producer, which is why `make test-api` and CI's API job exclude
it.

Full and `execution` runs also check AC21 reference-capacity evidence and
require `ACCEPTANCE_CAPACITY_REPORT` and `ACCEPTANCE_CAPACITY_FIXTURE_MANIFEST`.
The CLI does not construct the private offline proof context the validator
needs, so AC21 currently fails and keeps the command's exit status nonzero even
when every product project passes. Judge product coverage from the project
results and strict consumers; do not substitute a smaller report. Capacity
tooling lives in `scripts/execution_capacity/` (`make test-capacity`).

## Deterministic inference

`fixtures/inference-provider/` is a small OpenAI-compatible server whose
responses are deterministic functions of the request. It runs only in the
Compose `acceptance` profile as `acceptance-inference`: internal network only,
non-root, read-only filesystem, all capabilities dropped, no database, storage,
OAuth or Docker credentials. It is never part of Helm, quickstart or the
release images.

## Evidence and cleanup

Each run writes `manifest.json` plus logs (`logs/stack.log`), JUnit, Playwright
JSON, traces and screenshots on failure, image digests, migration head, service
health and restarts, the sandbox lifecycle and residue counts. On failure read
`failure_reason` in the manifest first.

Ownership requires all applicable labels to match:
`com.docker.compose.project=<project>`, `com.opencitadel.acceptance.project=<project>`,
`com.opencitadel.acceptance.run=<run-id>`, and for dynamic sandboxes also
`opencitadel.io/sandbox=true` with the run's name prefix. Containers, networks
and sandboxes are always drained. Without `--disposable`, volumes and product
history are kept for investigation and reported; with it, the run's volumes
must reach zero. Published history that the product keeps by design (for
example a published evaluation recording pinned to a team) is recorded as
retained rather than deleted. The runner never uses a broad Docker prune; do not
replace it with one.

## Direct Playwright use

Only for debugging against a stack the runner already prepared; it provides no
isolation, bootstrap, evidence validation or cleanup:

```bash
cd e2e
npm ci
npx playwright install chromium
npm test                # or: npm run test:headed, test:list, test:meta,
                        #     test:artifact-preview, test:analysis-native
```

## Related

- [Repository scripts](../scripts/README.md)
- [Deployment](../docs/operations/deployment.md)
- [Ops Patrol operations](../docs/operations/ops-patrol.md)
