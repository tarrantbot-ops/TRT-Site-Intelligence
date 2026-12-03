# Verification record

Reconciled **December 3, 2026**. Results below distinguish historical deployed-instance checks from checkout tests and acceptance work still outstanding. No secrets, raw execution captures, or customer evidence are included.

## December 3: source handoff and loading correction

The existing deployment's local `/healthz` returned **HTTP 200** with `ready:true`. All five standalone services were active and retained their December 2 activation timestamps. No service changes or restarts were made for this source handoff. Checkout portability/test changes apply to the exported source; they have not been redeployed over the live installation.

The exported field assets and service worker use **`20261202-auth2`**. This version:

- Starts project-list loading independently of encrypted browser-storage initialization.
- Waits for storage before project selection reads/writes field records.
- Bounds GET requests and project-opening storage waits at 20 seconds.
- Clears loading indicators and enables Refresh after failed requests.
- Sends anonymous/expired sessions to sign-in with a same-origin return path.
- Retains encrypted browser records; it does not clear or migrate user vaults.

During the **December 2 loading-fix verification**, the actual in-app browser was reloaded with this version and displayed **2 of 2 projects**, with `aria-busy=false`. Its project request started at 67 ms and finished at 74 ms in that observed navigation. This is one historical measured reload, not a latency guarantee or proof of the original stall's exact cause. The browser workflow was not rerun during the December 3 handoff.

Targeted frontend regression checks exercised delayed storage, storage rejection, the selection storage gate, anonymous/401 handling, and a stalled GET. All passed. Separate contract checks cover selected PDF pages, pixel-based image previews, both plan-picker choices, cache-mode separation, and approved-layer matching by source path/page/hash.

The exported source passed a fresh, isolated environment run: **105 passed, 14 skipped** on Python **3.13.12**, with `include-system-site-packages=false`. Installation from `requirements-dev.txt` succeeded, and `pip check` reported no broken requirements. Both Node regressions were included and passed. The 14 skips were opt-in external PostgreSQL/PostGIS and object-storage integrations; they were not run against deployed services. No live service changes or provider calls were made.

The dependency file pins direct runtime packages, with `requirements-dev.txt` adding pytest. Transitive dependencies are resolved during installation; `requirements.lock.txt` is not a complete hash-locked dependency graph.

## Checkout test procedure

Use Linux/WSL, Python 3.13, and Node.js 18+. The Python virtual environment must not inherit system site packages:

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pip check
.venv/bin/python -m pytest -q
node tests/frontend/loading_regression.cjs
node tests/frontend/plan_contract.cjs
```

The Python runner includes the two Node regressions and reports an explicit skip if Node is unavailable. The direct Node commands above are useful for focused frontend checks; their output must not be counted as additional independent coverage.

| Test group | Dependency/scope | Result record |
| --- | --- | --- |
| Standalone account/project/API and field subsystem contracts | Temporary fixtures and mocked providers; no deployed state | Passed within the 105-test result |
| Frontend loading and plan contracts | Node VM tests against repository assets; not a real browser render | Both included and passed within the 105-test result |
| PostgreSQL/PostGIS integration | Explicit `TRT_SITE_INTELLIGENCE_TEST_DATABASE_URL` pointing to a disposable database | Skipped unless configured |
| Object-storage integration | Explicit `TRT_SITE_INTELLIGENCE_TEST_OBJECT_ENDPOINT`, `…_BUCKET`, `…_ACCESS_KEY`, `…_SECRET_KEY`, optional `TRT_SITE_INTELLIGENCE_TEST_CA`; disposable storage | Skipped unless configured |
| Real browser/physical device/provider | Separate acceptance exercises, not implied by unit tests | See dated deployment evidence and outstanding checks |

For the abbreviated object-storage variables, the full prefix is `TRT_SITE_INTELLIGENCE_TEST_OBJECT_`. Supply test credentials privately; do not point integration tests at live databases or evidence buckets. The production service configuration is not a test fixture.

## December 2: historical deployment checks

These checks were performed on the independently configured 8890 deployment before the December 3 source handoff:

| Area | Observed result | Scope |
| --- | --- | --- |
| Standalone backend | 12 tests passed | Account-hash compatibility, independent sessions, project access, containment, upload validation, report collection, origin checks, stopped-worker readiness |
| Real Chromium workflow | Successful sign-in, synthetic project/plan upload and approval, walk start, synthetic audio capture, pin placement, evidence upload, walk end, saved-observation reopen | Successful run recorded no page errors or failed HTTP requests |
| Render inspection | Desktop and emulated mobile views inspected; no horizontal overflow in the tested mobile viewport | Microphone and GPS were simulated; no physical phone |
| Report generation | Four-page PDF generated/downloaded from a previously human-verified training observation; every rendered page inspected | No AI-provider request and no actual roof-condition assertion |
| Restart persistence | Recording and exact report hash survived standalone restarts | Existing configured storage |
| Network/session checks | Local health and strict certificate-verified LAN health passed; HTTPS sign-in set Secure cookie; logout denied subsequent private access | Original host and its local CA |
| Source preservation | 29 original source files and 9 original project files matched baseline hashes; all 9 recovered project copies matched | Original TRT source/project records |
| Original services | Five supporting services retained their November 16 start timestamps; original 8770/8771 app services remained offline as found | Historical process/service observation |

The temporary QA login, its sessions, and generated password file were removed after those checks. Clearly labeled synthetic project/evidence/audit records remained and were assigned to an existing administrator.

Historical receipts remain privately on the deployment host under `host/verification/`. Source and recovery manifests also remain there. Those directories, screenshots, provider/account files, and generated reports are intentionally absent from this Git handoff.

## Outstanding checks

| Item | Status |
| --- | --- |
| Clean-checkout suite, adapted test paths, and portable dependency setup | Completed December 3: 105 passed, 14 external integration skips |
| Physical-phone trust, camera/microphone/GPS, and offline recovery | Not validated |
| Live paid AI reasoning/transcription | Not tested; saved connection configuration only |
| Off-host backup and separate key custody | Pending |
| Scheduled standalone backup and restore rehearsal | Pending |
| Public tunnel/public internet deployment | Not configured or tested |
| Fresh production deployment on another host | Not validated by the original-host checks |

Tests that require PostgreSQL/PostGIS, S3-compatible storage, or browser tooling need their own disposable services/dependencies. A skip means that contract did not run; it is not a pass. See [OPERATIONS.md](OPERATIONS.md) for deployment requirements and [HANDOFF.md](HANDOFF.md) for the maintainer sequence.
