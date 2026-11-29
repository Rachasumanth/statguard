# StatGuard — Bayesian Release Gate, OSS Stack & Agent Skill for Flagsmith

[![Live Demo](https://img.shields.io/badge/Live_Demo-CloudFront_HTTPS-10b981?style=for-the-badge)](https://d36avlyfr4clp4.cloudfront.net/)
[![Preview Treatment](https://img.shields.io/badge/Preview-preloaded__starter-3b82f6?style=for-the-badge)](https://d36avlyfr4clp4.cloudfront.net/?variant=preloaded_starter)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=for-the-badge)](LICENSE)

> **Live Public Demo (`AWS S3 + CloudFront OAC` -> Flagsmith Cloud):** **[https://d36avlyfr4clp4.cloudfront.net/](https://d36avlyfr4clp4.cloudfront.net/)**
> - **Instant variant previews (non-tracking):** [`?variant=preloaded_starter`](https://d36avlyfr4clp4.cloudfront.net/?variant=preloaded_starter) · [`?variant=blank_canvas`](https://d36avlyfr4clp4.cloudfront.net/?variant=blank_canvas) (click **Live Flagsmith** in `TelemetryHUD` or **New Visitor ID** to test live Flagsmith Cloud 50/50 bucketing and `$flag_exposure` / `first_run_completed` flushing).

**StatGuard** is a production-safe Flagsmith experimentation suite spanning a live **API Contract Bench** web app (`app/`), a 1-command **Self-Hosted OSS Flagsmith** Docker stack (`deploy/`), a hardened **5-tool MCP server** (`statguard-mcp`) + Bayesian CLI (`statguard`), and a standalone **`agentskills.io` Agent Skill** (`flagsmith-statguard-ship`). It stops AI agents from shipping "90% green" Bayesian mirages or guardrail regressions, enforces an out-of-band HMAC challenge (`statguard confirm <challenge_id>`), snapshots Flagsmith state before mutations, and opens an automated dead-code cleanup PR after rollout.

> ### Why This Matters to Flagsmith
> - **Eliminates premature AI rollouts & silent setup bugs:** Runs a 7-check preflight `doctor`, enforces 95% credible intervals, SRM (`p >= 0.001`), sample floors (`n >= 50`), `not_increase` guardrails, and local Welch/Bayesian fallback (`local_oss_fallback`) when OSS Flagsmith returns `inference: null`.
> - **Retires dead flag debt cleanly:** Pairs Flagsmith CLI v2+ archival (verified by readback + pre-write rollback snapshot) with AST/marker dead-code pruning (`janitor.py`) and verified `npm run build && npm test` (`rg workspace_onboarding_mode app/` = `0`).
> - **Fits every Flagsmith surface:** Ships as a standalone Track 04 CLI skill (`81.99%` inspect+gate payload reduction across 6 API endpoints), a 5-tool MCP server (`statguard-mcp`), a 1-command `flagsmith/flagsmith:2.295.2` OSS Compose stack, and GitHub Actions workflows ([`ci.yml`](.github/workflows/ci.yml), [`statguard-gate.example.yml`](.github/workflows/statguard-gate.example.yml)).

## For Judges — Per-Track Cheat Sheet

| Track | What StatGuard Delivers | Exact Code Entry Point | Proof Artifact | Demo Timestamp |
| :--- | :--- | :--- | :--- | :--- |
| **Track 01**<br>Test Something Real | **StatGuard — API Contract Bench** A/B test (`workspace_onboarding_mode`: `blank_canvas` vs `preloaded_starter`) with real `fetch()` HTTP probes, persistent `localStorage` visitor ID, collapsible `TelemetryHUD`, 1-click `?variant=` preview, `$flag_exposure` + `trackEvent` flush, and `DEFAULT_FLAGS` fallback | [`app/src/components/OnboardingWorkspace.tsx`](app/src/components/OnboardingWorkspace.tsx), [`app/src/components/TelemetryHUD.tsx`](app/src/components/TelemetryHUD.tsx), [`app/src/utils/visitorId.ts`](app/src/utils/visitorId.ts) | [`proof/cloud-health.log`](proof/cloud-health.log), [`proof/cloud-cli-inspect.log`](proof/cloud-cli-inspect.log), [`proof/screenshots/`](proof/screenshots/), [`proof/JUDGE_PROOF_INDEX.md`](proof/JUDGE_PROOF_INDEX.md#track-01-4-toggle-wars-wiring-checks) | `0:20–0:55` |
| **Track 02**<br>AI Agents & Feature Flags | `statguard doctor`, 6-stage Bayesian + SRM + guardrail gate (`exit 2`), out-of-band HMAC `statguard confirm <challenge_id>` approval, pre-write snapshot + `--allow-prod`, `janitor.py` cleanup PR, 5-tool `statguard-mcp`, and reusable GitHub Action | [`agent/statguard_agent/mcp_server.py`](agent/statguard_agent/mcp_server.py), [`agent/statguard_agent/security.py`](agent/statguard_agent/security.py), [`agent/statguard_agent/gatekeeper.py`](agent/statguard_agent/gatekeeper.py), [`agent/statguard_agent/janitor.py`](agent/statguard_agent/janitor.py), [`.github/workflows/statguard-gate.example.yml`](.github/workflows/statguard-gate.example.yml) | [`proof/doctor-audit.log`](proof/doctor-audit.log), [`proof/bayesian-mirage-block.log`](proof/bayesian-mirage-block.log), [`proof/guardrail-block.log`](proof/guardrail-block.log), [`proof/converged-ship.log`](proof/converged-ship.log), [`proof/dead-code-cleanup.diff`](proof/dead-code-cleanup.diff) | `0:55–2:10` |
| **Track 03**<br>Open-Source Flagsmith | 1-command self-hosted **`flagsmith/flagsmith:2.295.2` + `postgres:15-alpine`** stack with Postgres Warehouse auto-bootstrap, `FLAGSMITH_AUTH_SCHEME` non-dotted OSS `Api-Key` support, and local `inference: null` Bayesian fallback (`local_oss_fallback`) | [`deploy/docker-compose.oss.yml`](deploy/docker-compose.oss.yml), [`scripts/setup/setup_oss.sh`](scripts/setup/setup_oss.sh), [`agent/statguard_agent/stats.py`](agent/statguard_agent/stats.py) | [`deploy/README.md`](deploy/README.md), [`docs/CONTRACTS.md`](docs/CONTRACTS.md#3-tri-mode-environment--url-contract-cloud--oss--sandbox) | `0:20–0:55` |
| **Track 04**<br>Flagsmith Agent Skills | Portable, standalone `agentskills.io`-validated skill (`v2.1.0`) with `doctor.sh`, `gojq`-safe array `--jq` projections, stderr/readback safety, pre-write snapshots, `--allow-prod`, and `81.99%` payload reduction (`826` full-cycle tokens vs `1,960` raw) | [`.claude/skills/flagsmith-statguard-ship/SKILL.md`](.claude/skills/flagsmith-statguard-ship/SKILL.md), [`.claude/skills/flagsmith-statguard-ship/scripts/`](.claude/skills/flagsmith-statguard-ship/scripts/) | [`proof/skills-ref-validate.log`](proof/skills-ref-validate.log), [`proof/token-usage.md`](proof/token-usage.md) | `2:10–2:30` |

## Tri-Mode Quickstarts (Cloud, Self-Hosted OSS & Sandbox)

### Option A: Live Flagsmith Cloud (`cloud`)

Create `.env` from [`.env.example`](.env.example) with your Flagsmith Cloud credentials (never commit `.env`):

```dotenv
STATGUARD_MODE=cloud
FLAGSMITH_CLIENT_KEY=<your_cloud_client_key>
FLAGSMITH_ENVIRONMENT_KEY=<your_cloud_client_key>
FLAGSMITH_API_KEY=<your_cloud_org_api_token>
FLAGSMITH_API_URL=https://edge.api.flagsmith.com/api/v1/
FLAGSMITH_EVENTS_URL=https://events.api.flagsmith.com/
FLAGSMITH_ADMIN_API_URL=https://api.flagsmith.com
VITE_FLAGSMITH_ENV_KEY=<your_cloud_client_key>
VITE_FLAGSMITH_API_URL=https://edge.api.flagsmith.com/api/v1/
VITE_FLAGSMITH_EVENTS_URL=https://events.api.flagsmith.com/
```

```bash
# 1. Verify Cloud warehouse + idempotently provision flag, metrics, & 50/50 experiment
python3 scripts/setup/provision_flagsmith.py --mode cloud

# 2. Run 7-check preflight doctor & inspect Cloud experiment (zero mutations)
./.claude/skills/flagsmith-statguard-ship/scripts/doctor.sh --mode cloud --experiment-id "${FLAGSMITH_EXPERIMENT_ID}" --json
./.claude/skills/flagsmith-statguard-ship/scripts/check_experiment.sh --mode cloud --experiment-id "${FLAGSMITH_EXPERIMENT_ID}"

# 3. Evaluate Bayesian CI, SRM, and guardrail release gates (exit 0=SHIP_READY, 2=BLOCKED)
./.claude/skills/flagsmith-statguard-ship/scripts/evaluate_gate.sh --mode cloud --experiment-id "${FLAGSMITH_EXPERIMENT_ID}" --no-refresh --json
```

Read-only Cloud output on live experiment `1712` ([`proof/cloud-cli-inspect.log`](proof/cloud-cli-inspect.log)):

```json
{"experiment_id":1712,"feature_name":"workspace_onboarding_mode","verdict":"BLOCKED_COLLECTING_DATA","srm_p_value":null,"inference_source":"unavailable"}
```

- **Live Cloud verified entities** ([`proof/cloud-health.log`](proof/cloud-health.log)): Project `56960`, Feature `308209` (`workspace_onboarding_mode`, variant option `38659` `preloaded_starter`), Metrics `1758` (`first_run_completed`, `up`) & `1759` (`session_reset_or_error`, `down`), Experiment `1712` (`running`).
- **Live Cloud Web App Deployment** (AWS S3 `statguard-demo-897913033365-us-east-1` + CloudFront OAC `E3HRGUAT6VJAJ4`): [https://d36avlyfr4clp4.cloudfront.net/](https://d36avlyfr4clp4.cloudfront.net/) (`cd app && VITE_BASE_PATH=/ npm run build`, sync `dist/assets/` with `max-age=31536000, immutable` and `dist/index.html` with `no-cache, no-store, must-revalidate`, then invalidate `/*`).

### Option B: 1-Command Self-Hosted Open-Source Flagsmith (`oss`)

Boot `flagsmith/flagsmith:2.295.2` + `postgres:15-alpine` with Postgres experimentation enabled, bootstrap an org/project/Master API key into gitignored `.env.oss`, and seed the experiment:

```bash
./scripts/setup/setup_oss.sh
statguard --mode oss doctor
```

See [`deploy/docker-compose.oss.yml`](deploy/docker-compose.oss.yml) and [`deploy/README.md`](deploy/README.md) for optional `--seed-traffic converged` seeding and `local_oss_fallback` details when OSS `inference` is `null`.

### Option C: Offline Deterministic CI Test Double (`sandbox`)

Negative edge cases (`aa`, `mirage`, `guardrail`, `converged`, `dead-code-cleanup`) execute against [`sandbox/`](sandbox/README.md) so live Cloud experiment `1712` is never poisoned:

```bash
python3 -m sandbox.server --host 127.0.0.1 --port 8000 --no-rate-limit
python3 scripts/setup/provision_flagsmith.py --mode sandbox
cd app && npm run dev -- --host 127.0.0.1 --port 5173
```

---

## System Architecture

```text
+-------------------------------------------------------------------+
|          StatGuard — API Contract Bench Web App (app/)            |
|  React + Vite + TS + @flagsmith/flagsmith@^12.6.0 (useExperiment) |
|  TelemetryHUD + ?variant= preview + real fetch() HTTP probes      |
|  Control: blank_canvas         Treatment: preloaded_starter       |
|  Goal:    first_run_completed  Guardrail: session_reset_or_error  |
+-----------------------------+-------------------------------------+
                              |
       SDK Evaluation + Events| (Cloud OR OSS Compose OR Sandbox)
                              v
+-------------------------------------------------------------------+
|       Flagsmith Surface (Cloud | OSS Docker 2.295.2 | Sandbox)    |
|  cloud:   edge.api.flagsmith.com + api.flagsmith.com              |
|  oss:     deploy/docker-compose.oss.yml (flagsmith:2.295.2 + PG15)|
|  sandbox: sandbox/ deterministic CI double (127.0.0.1:8000)       |
+-----------------------------+-------------------------------------+
                              ^
        CLI v2+ (--json --jq) |  Management API + MCP stdio
          +-------------------+-------------------+
          |                                       |
+---------+--------------------+      +-----------+-----------------+
|   Traffic Simulator          |      |   StatGuard Agent & MCP     |
|   (scripts/traffic/)         |      |   (agent/statguard_agent/)  |
|   @flagsmith/nodejs@^9.5.0   |      |   1. Doctor + Bayesian Gate |
|   Modes: aa, mirage,         |      |   2. OSS inference:null math|
|          guardrail, converged|      |   3. HMAC Confirm + Snapshot|
+------------------------------+      |   4. Dead-Code Janitor + PR |
                                      |   5. statguard-mcp (5 tools)|
                                      +-----------------------------+
                                                  ^
                                                  | Wrapped by
                              +-------------------+-------------------+
                              | Track 04 Skill + Active Repo CI       |
                              | .claude/skills/flagsmith-statguard-ship|
                              | .github/workflows/ci.yml & gate...    |
                              +---------------------------------------+
```

### "Delete Flagsmith Test" Compliance

Removing Flagsmith does **not** leave `app/` unchanged—Flagsmith performs causal product work:
- **Enrolled runtime**: Splits persistent visitors (`localStorage` key `statguard_visitor_id`) 50/50 between an empty scratchpad ([`BlankCanvasEditor`](app/src/components/BlankCanvasEditor.tsx)) and a pre-populated API/Webhook contract suite ([`PreloadedStarterEditor`](app/src/components/PreloadedStarterEditor.tsx)) with live `fetch()` probes (`executeLiveHttpProbe`) and Schema Dry-Run validation, streaming `$flag_exposure`, `first_run_completed`, and deduped `session_reset_or_error` events in [`TelemetryHUD`](app/src/components/TelemetryHUD.tsx).
- **1-click preview & offline resilience**: `?variant=blank_canvas|preloaded_starter` renders `PREVIEW OVERRIDE (non-tracking)` for zero-friction exploration without poisoning analytics; unreachable Flagsmith collapses safely to `DEFAULT_FLAGS` (`blank_canvas`, `Source: DEFAULT_FLAGS`).
- **Post-experiment cleanup**: Once StatGuard retires `workspace_onboarding_mode`, [`janitor.py`](agent/statguard_agent/janitor.py) removes the Flagsmith wrapper and losing branch completely so `rg workspace_onboarding_mode app/` returns `0` matches.

---

## Track 02 — MCP Server (`statguard-mcp`), Challenge-Response Safety & CI

### 1. StatGuard MCP Server (`statguard-mcp`)

Registered in [`agent/pyproject.toml`](agent/pyproject.toml) as `statguard-mcp = "statguard_agent.mcp_server:main"` (JSON-RPC 2.0 stdio server in [`agent/statguard_agent/mcp_server.py`](agent/statguard_agent/mcp_server.py) with `SecretRedactor` output sanitization and `<untrusted_flagsmith_data>` prompt-injection fencing):

| MCP Tool | Purpose & Non-Bypassable Safety Guarantees |
| :--- | :--- |
| `statguard_doctor` | Runs 7 preflight checks (`multivariate_options`, `control_baseline_weight`, `goal_and_guardrail_metrics`, `inference_or_raw_stats`, `client_sdk_flags`, `gojq_cli_compatibility`, `warehouse_status`) with actionable fixes. |
| `statguard_inspect_experiment` | Read-only single-fetch Flagsmith experiment & fenced metadata snapshot. |
| `statguard_evaluate_gate` | Evaluates SRM, sample floors, 95% Bayesian CI (with OSS `inference: null` `local_oss_fallback`), and guardrails; when `READY_FOR_APPROVAL`, issues an HMAC-signed `challenge_id` instructing the operator to run `statguard confirm <challenge_id>` in an interactive TTY. |
| `statguard_promote_winner` | **Non-bypassable safety**: Re-evaluates live Flagsmith results first, requires a human-confirmed single-use `challenge_id` (zero static `"APPROVE"` token in schemas), enforces `allow_prod=true` on `prod`/`production`/`live` environments, writes a pre-mutation snapshot + 1-line `flagsmith` rollback command to `.statguard/snapshots/`, completes the experiment, and archives the flag. |
| `statguard_cleanup_flag_debt` | Computes deterministic dead-code removal diff + PR payload using a real `EvaluationReport` (`apply=true` requires experiment `completed`, flag `is_archived=true`, and confirmed `challenge_id`). |

### 2. Six Sequential Release Gates + Challenge Flow

1. **Gate 1 — Sample Ratio Mismatch (`BLOCKED_SRM`, exit `2`)**: Blocks if `srm_p_value < 0.001` (once `total >= 100`, falling back to local chi-squared if `srm_p_value` is `null`).
2. **Gate 2 — Minimum Data Floor (`BLOCKED_COLLECTING_DATA`, exit `2`)**: Blocks if `n < 50`, occurrence conversions `sum < 5`, or both warehouse `inference` and local OSS stats are unavailable.
3. **Gate 3 — Primary Goal 95% Credible Interval (`BLOCKED_INCONCLUSIVE`, exit `2`)**: Blocks unless `ci_low > 0` and `chance_to_win >= 0.95` (defeating the Bayesian Mirage and reporting `additional_sessions_needed_per_arm`).
4. **Gate 4 — Guardrail Regression (`BLOCKED_GUARDRAIL`, exit `2`)**: Blocks if any `not_increase` guardrail metric shows credible harm (`ci_low > 0` or `chance_to_win < 0.05`).
5. **Gate 5 — Out-of-Band Human Approval (`ABORTED`, exit `3`)**:
   - **CLI (`statguard ship`)**: Displays scorecard + diff preview, checks `PROD_PATTERN` (`--allow-prod`), and requires exact terminal `APPROVE`.
   - **MCP (`statguard_evaluate_gate` -> `statguard_promote_winner`)**: Agent receives `challenge_id`, human runs `statguard confirm <challenge_id>` in a real TTY to type `APPROVE`, and `statguard_promote_winner` verifies & consumes the HMAC challenge.
6. **Gate 6 — Snapshot, Rollout, Archival & Dead-Code Cleanup (`exit 0`)**: Writes `.statguard/snapshots/<exp>-<ts>.json` + rollback command, completes experiment, archives flag via Flagsmith CLI v2+ (with readback verification), strips `@statguard-flag-*` regions under `--app-dir`, verifies `rg workspace_onboarding_mode <app_dir>` = `0` and `npm run build && npm test`, and opens a PR via `gh pr create`.

### 3. Active Repo CI & Reusable GitHub Action

- **Active Repo CI** ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)): Runs on `push` & `pull_request` with zero secrets required — tests & builds `app/`, `scripts/traffic/`, `agent/` (`pip install -e .[dev] && pytest -v`), `tests/test_contracts.py`, `bash -n` on skill/setup scripts, and `skills-ref validate`.
- **Reusable Gate Example** ([`.github/workflows/statguard-gate.example.yml`](.github/workflows/statguard-gate.example.yml)): Supports `pull_request`, `push` `v*`, `workflow_dispatch`, and `workflow_call` (`cloud` | `oss` | `sandbox`), gracefully skipping with `GITHUB_STEP_SUMMARY` setup guidance on fork PRs without repo secrets (or failing strictly when `require_secrets=true`).

---

## Track 04 — Agent Skill (`flagsmith-statguard-ship`) & Token Efficiency

The standalone, portable skill lives at [`.claude/skills/flagsmith-statguard-ship/`](.claude/skills/flagsmith-statguard-ship/SKILL.md) (`v2.1.0`):

- **100% Self-Contained**: Works standalone if copied into `flagsmith-skills` without `app/`, `sandbox/`, or `statguard` installed (`doctor.sh`, `check_experiment.sh`, `evaluate_gate.sh`, `ship_and_clean.sh`, `_statguard_lib.py`).
- **CLI v2.0.0 Hardened**: Uses `gojq`-safe `(if type == "object" then (.results // []) else . end)` filters, isolates `✓ Updated feature ...` stderr from JSON stdout with readback verification, supports non-dotted OSS `Api-Key` via `FLAGSMITH_AUTH_SCHEME`, fences untrusted Flagsmith strings, enforces `--allow-prod`, and captures pre-write snapshots + 1-line `--unarchive` rollback commands.
- **Validated**: Passes `skills-ref validate`, `skills-ref read-properties`, and `agentskills validate` with exit `0` ([`proof/skills-ref-validate.log`](proof/skills-ref-validate.log)).

### Token-Efficiency Benchmark (`proof/token-usage.json`, `cl100k_base`, 6-Endpoint Parity)

Measured across the exact **6 Flagsmith endpoints** queried by the skill (`/environments/`, `/warehouse-connections/`, `/experiment-metrics/`, `/features/{id}/`, `/experiments/{id}/`, `/experiments/{id}/results/`):

| Workflow Approach | Payload Bytes | Payload Tokens | `SKILL.md` Tokens | Total Context Tokens | Reduction vs. Raw |
| :--- | ---: | ---: | ---: | ---: | :--- |
| **Unassisted Raw Flagsmith API (6 endpoints)** | `6,859` | `1,960` | `0` | `1,960` | `Baseline` *(Cloud exp 1712: `1,563` raw)* |
| **`flagsmith-statguard-ship` (inspect + gate)** | `1,044` | `353` (`141` check + `212` eval) | `326` | `679` | **81.99%** payload (`65.36%` total) |
| **`flagsmith-statguard-ship` (`check` + `eval` + `ship --dry-run`)** | `1,301` | `418` (`+ 65` ship dry-run) | `326` | `744` | **78.67%** payload (`62.04%` total, `1,216` saved) |
| **`flagsmith-statguard-ship` (full cycle w/ `doctor` + `ship --dry-run`)** | `1,641` | `500` (`+ 82` doctor) | `326` | `826` | **74.49%** payload (**57.86%** total, `1,134` saved) |

---

## Track 01 — Experiment Readings & Traffic Disclosure

> **Traffic Source Disclosure**:
> All statistical edge-case scenarios below (`aa`, `mirage`, `guardrail`, `converged`) use deterministic synthetic visitor sessions generated by [`scripts/traffic/simulate.mjs`](scripts/traffic/simulate.mjs) (`@flagsmith/nodejs@^9.5.0`) emitting real `$flag_exposure`, `first_run_completed`, and `session_reset_or_error` events with explicit `flushEvents()` / `close()`, paired with interactive browser sessions in **StatGuard — API Contract Bench** (`app/`). Destructive negative tests and Dead-Code Janitor execution run against [`sandbox/`](sandbox/README.md) and temporary git worktrees so live Flagsmith Cloud experiment `1712` stays uncontaminated.

| Scenario | Traffic Source | Sessions (`Control` / `Treatment`) | SRM `p`-value | `first_run_completed` (`Control` -> `Treatment`, Lift, 95% CI, Win Prob) | `session_reset_or_error` Guardrail | StatGuard Verdict |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **A/A Baseline (`aa`, seed `101`)** | Simulated (`simulate.mjs`) | `600` (`309` / `291`) | `0.4624` | `31.4%` -> `30.9%`, lift `-1.5%`, 95% CI `[-25.0%, +22.0%]`, win prob `45.1%` | `9.1%` -> `7.9%` (`-12.8%`, healthy) | `BLOCKED_INCONCLUSIVE` |
| **Bayesian Mirage (`mirage`, seed `42`)** | Simulated (`simulate.mjs`) | `502` (`259` / `243`) | `0.4752` | `31.3%` -> `35.0%`, lift `+11.8%`, 95% CI `[-16.1%, +39.7%]`, win prob `79.7%` (`~1141` more/arm) | `8.9%` -> `5.3%` (`-39.8%`, healthy) | `BLOCKED_INCONCLUSIVE` |
| **Guardrail Regression (`guardrail`, seed `42`)** | Simulated (`simulate.mjs`) | `800` (`410` / `390`) | `0.4795` | `30.2%` -> `44.1%`, lift `+45.8%`, 95% CI `[+18.9%, +72.8%]`, win prob `99.96%` | `9.0%` -> `21.5%`, lift `+138.7%`, CI `[+52.4%, +224.9%]`, win prob `0.1%` | `BLOCKED_GUARDRAIL` |
| **Converged Winner (`converged`, seed `42`)** | Simulated (`simulate.mjs`) | `800` (`425` / `375`) | `0.0771` | `30.1%` -> `46.7%`, lift `+54.9%`, 95% CI `[+26.9%, +83.0%]`, win prob `99.99%` | `9.2%` -> `7.2%` (`-21.5%`, healthy) | `SHIP_READY` -> `completed` |

---

## Prerequisites, Verification & Key Gotchas

- **Prerequisites**: Node.js `>= 20`, Python `>= 3.11` (`uv`/`uvx`), Flagsmith CLI `v2.0.0+`, `jq`, `rg`, `git`, `gh`, `skills-ref==0.1.1`, plus Docker Compose (optional for OSS `setup_oss.sh`). Run `./scripts/setup/setup.sh` to verify dependencies.
- **Verification & Proofs**: See [`proof/JUDGE_PROOF_INDEX.md`](proof/JUDGE_PROOF_INDEX.md) for the complete Source-of-Truth Verification Table, Track 01 4-point wiring audit, [`proof/demo/statguard-demo-2m30s.mp4`](proof/demo/statguard-demo-2m30s.mp4), and [`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md).
- **Test Suites**: `app/` (`14 passed`), `scripts/traffic/` (`8 passed`), `agent/` (`63 passed`), `tests/` (`10 passed` across `test_contracts.py` + `test_e2e_statguard.py` — `0` secret leaks).

### Key Flagsmith Integration Gotchas Handled
- **Multivariate variant key preservation**: Creates base feature (`--value blank_canvas --enabled`) first, then `feature variant add --key preloaded_starter`—never `--variants` on `feature create`, which omits keys and drops `$flag_exposure` attribution.
- **`gojq` bare-array crash & CLI stderr**: Skill `--jq` filters normalize objects/arrays via `(if type == "object" then (.results // []) else . end)`, and `ship_and_clean.sh` isolates CLI stderr (`✓ Updated feature ...`) with feature readback verification (`is_archived == true`).
- **Host-scoped CLI v2+ & non-dotted OSS `Api-Key`**: Exports `FLAGSMITH_API_KEY_<host>_<port>` / `FLAGSMITH_ACCESS_TOKEN_<host>_<port>` when `FLAGSMITH_ADMIN_API_URL` is non-default, and routes non-dotted OSS `Api-Key` tokens via `FLAGSMITH_AUTH_SCHEME` without `401 Bearer` mismatches.
- **5-minute `results/refresh/` throttle & event flushing**: Handles HTTP `429` (`Retry-After`) gracefully and calls `flushEvents()` immediately on actions and `beforeunload`/`pagehide`.

---

## License

Licensed under the [MIT License](LICENSE).
