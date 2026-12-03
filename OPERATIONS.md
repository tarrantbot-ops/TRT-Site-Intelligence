# Operations and deployment

Reconciled December 3, 2026. This document distinguishes the portable application source from the existing host's deployment. A checkout alone is not a complete production installation.

## Fresh deployment prerequisites

Use Linux or WSL, Python 3.13, a private application data directory, and an explicit `SITE_PORTAL_DATA_ROOT`. Start with `environment.example` and `deploy/site-intelligence.service.example`; replace paths and account names for the destination. Obtain administrator access/configuration through a secure administrative channel. Account records and credentials remain outside Git; there is no account-management screen.

An enabled field runtime requires:

- PostgreSQL with the required PostGIS capability and the migrations in `app/migrations/`.
- A private S3-compatible object store with its required versioning/immutability behavior and verified TLS.
- A working media-scanning command and its native tools. The included `ops/scan_media.py` is a ClamAV INSTREAM client for `127.0.0.1:53310`; it does not install or run ClamAV.
- Writable source-plan, media-staging, and report directories inside the instance's data root.
- A provider adapter and the runtime's configured feature/policy gates. Connection presence does not prove a successful provider request.
- HTTPS trusted by field devices, or localhost for same-host browser use.

The existing setup uses PostgreSQL, MinIO, gocryptfs, Caddy, ClamAV, `file`, and FFmpeg/`ffprobe`. Install `file` and FFmpeg for full media behavior. The Python source uses `fcntl`, so native Windows is not supported. `psycopg[binary]` supplies libpq on supported-wheel platforms. Node.js 18+ runs the frontend regressions. Do not assume a new virtual environment has the original host's native binaries or shared Python packages.

## Local development

After installing `requirements-dev.txt` in a clean virtual environment, copy `environment.example` to a private, ignored `.env`. Provision a local account using the interactive helper; use a development username of your choice:

```bash
.venv/bin/python tools/bootstrap_admin.py --data-root .local-data --username YOUR_DEVELOPMENT_USERNAME
.venv/bin/python tools/run.py --env-file .env --data-root .local-data --port 8891
```

The bootstrap helper prompts for a password instead of accepting it in the command. It creates local account state outside Git. The launcher loads only the explicit environment file, binds loopback, and uses a separate port/data directory; it does not start or alter the live 8890 deployment.

The example defaults to `TRT_SITE_INTELLIGENCE_ENABLED=0`: accounts and the project catalog can operate, while capture is disabled and `/healthz` deliberately returns 503. This is a development shell, not an acceptance-ready field deployment. Enable the complete runtime only after supplying its independent storage/scanner/configuration prerequisites.

## Configuration map

The complete names and defaults are in `app/main.py` and `app/site_intelligence/factory.py`. Important groups:

| Settings | Purpose |
| --- | --- |
| `SITE_PORTAL_DATA_ROOT`, `SITE_PORTAL_FRONTEND_ROOT` | Independent account/project data and optional static frontend root |
| `SITE_PORTAL_IMPORT_USERS_JSON`, `SITE_PORTAL_IMPORT_PROJECTS_JSON` | Optional privately prepared one-time account/project imports |
| `SITE_PORTAL_SECURE_COOKIE`, `SITE_PORTAL_MAX_PLAN_BYTES` | Session transport and plan-upload controls |
| `TRT_SITE_INTELLIGENCE_ENABLED`, `TRT_SITE_INTELLIGENCE_PILOT_PROJECT_IDS` | Runtime enablement and initial project activation scope |
| `TRT_SITE_INTELLIGENCE_DATABASE_URL_FILE` | Private file containing the dedicated database connection |
| `TRT_SITE_INTELLIGENCE_S3_ENDPOINT`, `…_S3_BUCKET`, `…_S3_VERIFY_TLS` | Private object endpoint, bucket, and trust configuration |
| `…_S3_ACCESS_KEY_ID_FILE`, `…_S3_SECRET_ACCESS_KEY_FILE` | Private object-store credential files |
| `…_STAGING_ROOT`, `…_MALWARE_SCANNER_COMMAND` | Media staging and scanner adapter |
| `…_AI_ENABLED`, `…_MEDIA_ENABLED`, `…_REPORTS_ENABLED` | Processing feature gates |
| `…_OBJECT_POLICY_ID`, `…_RETENTION_POLICY_ID`, `…_AI_POLICY_ID`, `…_FIELD_POLICY_ID`, `…_NOTIFICATION_POLICY_ID` | Explicit runtime decision identifiers |
| Provider connection settings | Configure privately; never commit tokens, account exports, or API-key files |

In the rows abbreviated with `…_`, the prefix is `TRT_SITE_INTELLIGENCE_`. Missing required configuration causes the field runtime to remain disabled. `TRT_SITE_INTELLIGENCE_TEST_MODE` is for isolated tests, not a production shortcut.

The factory currently couples field readiness to `TRT_SITE_INTELLIGENCE_AI_ENABLED=1`, even with a lazy provider that has not authenticated or run a request. Setting it to 0 disables the whole field runtime. Do not mistake that gate for AI verification: actual provider credentials are needed only when an AI job is requested. The export defaults `OPENAI_USE_CODEX_OAUTH` and `OPENAI_USE_OPENCLAW_OAUTH` to 0; provider-file access requires explicit opt-in and an independently supplied private path. For the Codex file adapter, that path setting is `OPENAI_CODEX_AUTH_JSON`.

The existing host's `ops/serve.py` reads a private `host/environment` file and checks its encrypted mount. That host-bound launcher is not included in this export. A fresh deployment must load its own environment and implement equivalent storage prerequisites before starting `app.main:app`.

## Accounts and browser state

The live instance initially copied TRT username/password-hash records, roles, and functions into its own SQLite database. It did not import TRT sessions. A one-time marker prevents repeating that import on every start; later TRT account changes do not synchronize here.

Sessions last 12 hours and use `si_portal_8890`, HttpOnly and SameSite=Lax. HTTPS sign-in sets the Secure flag. Administrators can access the project catalog; other users are restricted to their own projects and granted functions. Request account administration through the secure administrative channel.

The field UI keeps encrypted per-user records in IndexedDB. Localhost and the LAN URL have separate origins, caches, and sign-ins. Do not clear site data while evidence is pending; first verify server receipts. The current asset/cache version is `20261202-auth2`. Version assets and the service-worker shell together when publishing frontend changes, then inspect the real rendered UI.

## Existing host inventory

The following values describe the original standalone deployment, not default requirements for another host.

| User service | Purpose | Listener/location |
| --- | --- | --- |
| `site-intelligence-volume.service` | Encrypted filesystem | `~/.local/share/site-intelligence-8890/ciphertext` mounted at `data` |
| `site-intelligence-db.service` | PostgreSQL | `127.0.0.1:55434`; `data/postgres` |
| `site-intelligence-objects.service` | MinIO | TLS API `127.0.0.1:59002`; console bind `127.0.0.1:59003` with browser disabled; `data/objects` |
| `site-intelligence.service` | FastAPI/Uvicorn | HTTP `127.0.0.1:8890` |
| `site-intelligence-proxy.service` | Caddy LAN proxy | HTTPS `10.0.8.194:8890` to the loopback app |

Units are under `/home/tarrantagent/.config/systemd/user/`. The app is under `/home/tarrantagent/apps/site_intelligence`. The private root is `/home/tarrantagent/.local/share/site-intelligence-8890`:

- `data/portal.sqlite3`: independent accounts, hashed sessions, projects, registered plans.
- `data/projects/`: copied/uploaded plans and generated project reports.
- `data/postgres/`, `data/objects/`, `data/staging/`: field database, evidence bucket data, and staging.
- `data/tls/`: instance certificates and private TLS keys.
- `secrets/`: protected volume, storage, and provider connection files.
- `ciphertext/`: encrypted backing filesystem.

The bucket is `site-intelligence-8890`. Native executables are reused from `/home/tarrantagent/.local/lib/trt-site-intelligence/`; Caddy is `/usr/local/bin/caddy`. Those executable installations must remain available while the units depend on them. The deployed virtual environment originally used system site packages; that is not the clean-checkout test strategy.

## Existing-host checks and maintenance

These are read-only checks for the original host:

```bash
env XDG_RUNTIME_DIR=/run/user/1000 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus \
  systemctl --user status --no-pager \
  site-intelligence-volume.service site-intelligence-db.service \
  site-intelligence-objects.service site-intelligence.service site-intelligence-proxy.service
```

```bash
curl --fail --silent --show-error http://localhost:8890/healthz
curl --fail --silent --show-error \
  --cacert /home/tarrantagent/apps/site_intelligence/host/Site-Intelligence-local-CA.crt \
  https://10.0.8.194:8890/healthz
```

`/healthz` returns 200 when configured runtime checks report ready, otherwise 503. Signed-in `/api/status` includes detailed runtime checks and explicitly configuration-only provider status. Neither endpoint performs a field survey or paid-provider test.

```bash
env XDG_RUNTIME_DIR=/run/user/1000 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus \
  journalctl --user -u site-intelligence.service -u site-intelligence-proxy.service \
  --since '30 minutes ago' --no-pager
```

Inspect logs locally and redact private data before sharing. For an app reload on the existing host, its retained guard is:

```bash
/home/tarrantagent/apps/site_intelligence/.venv/bin/python \
  /home/tarrantagent/apps/site_intelligence/ops/restart_checked.py
```

The guard checks queued/running/retry-wait jobs, active walks, the systemd app PID, and process descendants. It refuses a detected hold and restarts only the standalone app when checks pass. It is not a lock against work starting after the checks. Arrange an idle maintenance window and verify both health routes afterward. Do not bypass holds or restart original TRT services.

The guard and the original provisioning, clone, configuration, TLS-repair, and browser-QA scripts are retained **only on the deployment host**. They contain host-specific assumptions and were intentionally excluded from this source export. They are not generic installers; do not copy or run them blindly against a new deployment.

## LAN trust, backups, and unfinished acceptance

The host's public CA export is `host/Site-Intelligence-local-CA.crt`; it is supplied separately from Git. Trust it on the intended LAN device. Never distribute private keys. No public tunnel is configured.

Physical-phone certificate trust, camera/microphone/GPS capture, and offline recovery still need a device acceptance test. Desktop mobile emulation is not that test.

A coordinated standalone backup schedule, off-host encrypted copy, separate key custody, and restore rehearsal remain pending. A source repository does not back up the database, evidence, or encryption keys. Use a consistent database/object/file snapshot or a quiesced copy; copying a running PostgreSQL directory alone is not a valid database backup.
