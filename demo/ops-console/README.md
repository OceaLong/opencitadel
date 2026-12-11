# OpsConsole demo ticket backend

[中文](README.zh-CN.md)

OpsConsole is a small FastAPI + Jinja2 + SQLite app that stands in for an internal ticket and settlement console. It is a target, not part of the platform: the governed Web Operator drives its forms ([tutorial 04](../../docs/tutorials/04-governed-web-operator.md)), the refund reconciliation scenario reads its JSON API ([tutorial 05](../../docs/tutorials/05-refund-reconciliation-compliance.md)), and the Compose Ops Collector probes it as `demo-console` / `demo-console-tcp` ([tutorial 06](../../docs/tutorials/06-ops-patrol.md)).

It has no real security. Use it only on a trusted local network with demo data.

## Data and accounts

`seed.py` creates `data/ops_console.db` with demo tickets and a settlement ledger whose expected reconciliation result has four discrepancies: `MISSING_SETTLEMENT`, `AMOUNT_MISMATCH`, `DUPLICATE_REFUND` and `ORPHAN_SETTLEMENT` (`compute_expected_reconciliation`). Seeded users:

| Username | Password |
| --- | --- |
| `agent` | `agent123` |
| `supervisor` | `super123` |

Login sets an in-memory session cookie `ops_console_session`; sessions are lost on restart.

## Pages (login required)

| Path | Purpose |
| --- | --- |
| `/login`, `/logout` | Form login |
| `/tickets` | List with `status`, `assignee`, `refund_status` filters |
| `/tickets/{id}` | Detail; `POST /tickets/{id}/update` changes status, assignee, notes |
| `/tickets/{id}/close` | High-risk confirmation page; `POST` requires typing `close` |
| `/tickets/{id}/refund` | High-risk confirmation page; `POST` requires typing `refund` |
| `/settlements` | Settlement ledger |

Pages carry stable element ids for browser automation, for example `#login-form`, `#username`, `#password`, `#btn-login`, `#btn-close-ticket`, `#btn-refund-ticket`, `#btn-confirm-close`, `#btn-confirm-refund`, `#settlement-table`.

## JSON endpoints (no login)

| Method | Path | Returns |
| --- | --- | --- |
| GET | `/api/tickets` | All tickets |
| GET | `/api/settlements` | Settlement records |
| GET | `/api/reconciliation/expected` | Expected discrepancies (for test assertions) |
| GET | `/health` | `{"status": "ok", "service": "ops-console"}` |
| POST | `/api/_seed/reset` | Recreate the database from the seed |

`/api/_seed/reset` is an unauthenticated write with no environment gate.

## Run

With the stack (Compose profile `demo`, also enabled by `bash scripts/quickstart.sh --demo`):

```bash
docker compose --profile local --profile demo up -d --build ops-console
```

Inside Compose the service is `ops-console:9099` on the application and sandbox networks; the host port is `${OPS_CONSOLE_PORT:-9099}`. The image seeds the database at build time and runs as UID 10001; there is no persistent volume.

Standalone:

```bash
cd demo/ops-console
pip install -r requirements.txt
python seed.py
uvicorn app:app --host 0.0.0.0 --port 9099
```

## Tests

`tests/test_reconciliation.py` asserts the seeded discrepancies:

```bash
cd demo/ops-console
pip install -r requirements.txt pytest
python -m pytest -q tests
```
