# Maintainer handoff

Reconciled **December 3, 2026**. This is the standalone Tarrant Roof Survey Portal source handoff. Work was isolated from the live installation; publishing this repository does not deploy a change or migrate data.

Canonical private repository: [tarrantbot-ops/TRT-Site-Intelligence](https://github.com/tarrantbot-ops/TRT-Site-Intelligence). Repository access must be granted separately from portal account access.

## First steps

1. Read [README.md](README.md), [VERIFICATION.md](VERIFICATION.md), and [OPERATIONS.md](OPERATIONS.md).
2. Create the clean Python environment and run the checkout tests. The reconciled export passed 105 tests with 14 external-service skips in a fresh Python 3.13.12 environment. Review the skipped contracts before drawing conclusions about storage behavior.
3. Obtain deployment configuration, the public LAN CA, and administrator access through the secure administrative channel. An administrator account exists in the live portal; account details, passwords, hashes, private keys, tokens, and sessions are excluded from Git.
4. Review `environment.example` and `deploy/site-intelligence.service.example` against the destination host. Provision independent storage and scanning dependencies before enabling field capture.
5. On the existing host, identify the five standalone services and inspect health, jobs, walks, and process descendants before maintenance. Use its checked restart procedure rather than touching original TRT services.

The existing installation is `/home/tarrantagent/apps/site_intelligence`, with private state under `/home/tarrantagent/.local/share/site-intelligence-8890`. Local access is `http://localhost:8890`; LAN access is `https://10.0.8.194:8890` after device trust is configured. No public tunnel is part of the deployment.

The December 3 handoff check found local health HTTP 200 with `ready:true` and all five standalone services active, retaining their December 2 activation timestamps. No service changes were made during this handoff. Export-only portability/test changes are not a live deployment.

## Architecture and authority boundaries

`app/main.py` assembles FastAPI, the standalone account/project adapters, and the field-survey runtime. SQLite holds users, hashed sessions, projects, and selected-plan metadata. The independent PostgreSQL database holds walks, observations, operations, layers, processing jobs, and report state. S3-compatible storage retains evidence and derived objects; project files retain source plans and published PDFs.

The home/login UI is plain HTML/CSS/JavaScript. The field workspace is an installable browser shell with a service worker, encrypted per-user IndexedDB records, media capture, and a retryable operation queue. It uses same-origin API routes under `/api/batcher/projects/{project_id}/site-intelligence`; the retained route name does not imply a live TRT dependency.

A project plan is explicitly selected by type and page. Rendering verifies source hashes, and field capture requires plan-layer approval. PDF previews use 300 DPI; image previews preserve pixel proportions without inventing physical scale. Approved-layer reuse matches source path/page/hash. GPS evidence and normalized drawing placement remain separate.

Original observations/media, optional AI drafts, human verification, repair history, and published reports are distinct records. A local save is not a server receipt, an AI draft is not human verification, and a healthy service is not a completed field acceptance test.

## Most recent fix

The `20261202-auth2` release addresses indefinite-looking project loading:

- Project listing starts without waiting on browser-vault initialization.
- Selecting a project still waits for storage before evidence access.
- Storage delays and GET requests time out into actionable UI states.
- Anonymous/401 responses redirect to sign-in while preserving a same-origin return path.
- Error paths clear the loading count/busy state and re-enable Refresh.
- No browser vaults were cleared, and the static-asset update needed no server restart.

The December 2 in-app browser check loaded two project cards after the update; no browser workflow was rerun for the December 3 handoff. The original stall's exact cause was not conclusively reproduced; regression checks cover the confirmed vulnerable loading paths. See [VERIFICATION.md](VERIFICATION.md).

## Repository versus private deployment

Included: runtime source, migrations, frontend, tests, dependency descriptions, sanitized environment/service examples, local development helpers, and the media-scanner adapter.

Excluded: private `host/` configuration/receipts/imports, live databases, object stores, project evidence, generated reports, credentials, sessions, certificates/private keys, virtual environments, and raw diagnostic captures.

Original provisioning/recovery/configuration/TLS/restart/browser-QA scripts were host-bound. They remain on the original host and are intentionally excluded from this export. Review that host's records before any recovery; do not assume setup scripts can safely be rerun. Database down-migrations and old-data restoration are not normal rollback steps for captured evidence.

The export disables ambient Codex/OpenClaw credential discovery by default. Any provider-file use must be an explicit opt-in with an independently supplied private path. The current runtime factory still requires `TRT_SITE_INTELLIGENCE_AI_ENABLED=1` for the entire enabled field runtime even when the provider is lazy; setting it to 0 disables field readiness. Credentials are needed when a provider job is actually requested. This coupling is a known implementation limitation, not evidence that AI requests were tested.

## Work still required

- Validate a physical phone: install the trusted CA, sign in, approve the intended plan, capture audio/photos/GPS, interrupt/reopen offline, reconnect, and verify server receipts.
- Validate live AI reasoning/transcription only with an explicitly authorized provider test. Saved credentials and status flags do not prove a working connection.
- Establish standalone backups, off-host encrypted storage, separate key custody, scheduling, and a restore rehearsal into isolated targets.
- Review the destination infrastructure before claiming a fresh production deployment is ready.

Keep training and synthetic validation projects visibly labeled. Do not infer customer roof findings, measurements, or permissions from those records. Preserve original evidence and pending browser captures during maintenance.

## Handoff completion record

The December 3 source handoff passed **105 tests with 14 external integration skips** in a fresh Python **3.13.12** virtual environment without system site packages; dependency installation and `pip check` also passed. Both Node frontend regressions are included in that count. See [VERIFICATION.md](VERIFICATION.md) for the complete dated matrix and [the private repository](https://github.com/tarrantbot-ops/TRT-Site-Intelligence) for the published source revision.

The live host's health check and unchanged services are recorded above. Physical-device, paid-provider, and backup acceptance remain open. Publishing the repository does not establish successful deployment on another host.
