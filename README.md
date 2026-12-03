# Tarrant Roof Survey Portal

Standalone roof surveys, field observations, evidence, and inspection reports for Tarrant Roofing. This handoff was reconciled on **December 3, 2026**. The original standalone deployment was created on December 2; this repository contains application source, not its private data or credentials.

Canonical private repository: [tarrantbot-ops/TRT-Site-Intelligence](https://github.com/tarrantbot-ops/TRT-Site-Intelligence).

## Start here

- [HANDOFF.md](HANDOFF.md): first steps for the next maintainer, architecture, and unfinished work.
- [OPERATIONS.md](OPERATIONS.md): configuration, deployment prerequisites, health checks, and existing-host operations.
- [VERIFICATION.md](VERIFICATION.md): dated test results and what has not been validated.
- `environment.example` and `deploy/site-intelligence.service.example`: sanitized configuration and an application service template. These do not provision the database, object store, scanner, or production accounts.

The existing installation is at `/home/tarrantagent/apps/site_intelligence`. Its access points are [localhost HTTP](http://localhost:8890/) and [office-network HTTPS](https://10.0.8.194:8890/). These addresses describe that computer; they are not a hosted service supplied by a fresh clone. The field workspace is `/app/site_intelligence/`.

The office-network deployment uses its own local CA. Obtain the public CA certificate and account access through the team's secure administrative channel. An administrator account has been provisioned outside Git. Credentials, password hashes, private keys, imported accounts, and sessions are not part of this repository.

## Using the portal

1. Sign in and select a project, or create a project with a name and optional address.
2. Upload a PDF, PNG, JPEG, or WebP plan. Select **Roof plan** or **Site plan** and the exact PDF page, starting at 1. Image plans have one page.
3. Open the field workspace, inspect the selected drawing, prepare its field layer, and approve normalized placement.
4. Start a walk, place observations, and attach photographs or recordings. A pending capture remains local until the server acknowledges it.
5. Review findings, end the walk, and generate an inspection PDF when its report prerequisites are met.

Plan selection is manual. Plan approval does not establish survey control or GPS-to-plan calibration. Original evidence, optional AI drafts, and named human verification remain separate.

The deployment includes a recovered project labeled **Recovered roof walk — TRAINING ONLY** and clearly labeled synthetic validation records. These are not customer-property findings, and their contents are not included in Git.

## Source layout

| Path | Responsibility |
| --- | --- |
| `app/main.py` | FastAPI routes, authentication adapter, project access, runtime assembly, static frontend |
| `app/auth.py`, `app/projects.py` | Independent SQLite accounts/sessions, project registry, manually selected plans |
| `app/site_intelligence/` | Walk synchronization, immutable evidence, map layers, processing jobs, verification, repairs, reports |
| `app/migrations/` | Field-survey database schema |
| `app/provider.py`, `app/clients/`, `app/ai_oauth.py` | Lazy provider adapter and connection support |
| `frontend/` | Home, login, and field UI; no frontend build framework |
| `frontend/site_intelligence/vault.js` | Encrypted per-user browser records and media |
| `tests/` | Isolated contracts and optional external-service integration tests |
| `ops/scan_media.py` | Scanner command adapter; external scanning tools must be installed |
| `deploy/` | Deployment template; adapt it to the destination host |

The standalone application's accounts, sessions, database, evidence store, and project directories are separate from TRT. The existing installation reuses installed executable binaries but has separate writable state. A source checkout does not synchronize with TRT.

## Latest frontend correction

Field assets and the service-worker shell use version **`20261202-auth2`**. The project list loads independently of browser-vault startup; opening a project still waits for storage before reading or writing evidence. GET requests and storage waits have bounded error states, authorization failures offer sign-in with a local return path, and failed loading clears its indicator and enables Refresh.

The correction does not delete or migrate encrypted browser records. PDF previews retain the selected page at 300 DPI. Image plans use bounded pixel previews without inventing a physical DPI.

## Validation and boundaries

For development, use Linux or WSL, Python 3.13, and Node.js 18 or newer. Create a virtual environment without system site packages:

```bash
git clone https://github.com/tarrantbot-ops/TRT-Site-Intelligence.git
cd TRT-Site-Intelligence
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pip check
.venv/bin/python -m pytest -q
```

The source uses Linux's `fcntl`; native Windows is not a supported launch environment. The development helpers can provision a local test administrator with an interactive password and run a loopback-only server on a separate port; see [OPERATIONS.md](OPERATIONS.md). No default password is provided.

The reconciled export passed **105 tests with 14 external integration skips** in a clean Python 3.13.12 environment; both Node regressions passed. Use [VERIFICATION.md](VERIFICATION.md) for scope and reproduction details. Tests must use disposable fixtures/services rather than deployed project data. Runtime requirements pin direct packages; they are not a complete hash lock of transitive dependencies.

No live paid AI request or physical-phone capture/offline acceptance test has been completed. An off-host backup, separate key custody, scheduled standalone backup, and restore rehearsal remain pending. Saved provider configuration and a healthy HTTP endpoint do not establish those outcomes.
