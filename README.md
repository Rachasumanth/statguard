# StatGuard + Workspace Sandbox

**Bayesian release gating, mandatory human approval, automated dead-code removal, and a Flagsmith Agent Skill wrapped around a real behavioral onboarding A/B test.**

Built for **Toggle Wars: The Flagsmith Experimentation Hackathon** across three tracks:

| Track | Component | Directory | Core Capability |
| :--- | :--- | :--- | :--- |
| **Track 01** — Test Something Real | **Workspace Sandbox** + Traffic Simulator | `app/`, `scripts/traffic/` | Developer Prompt & API Spec Playground testing `workspace_onboarding_mode` (`blank_canvas` vs `preloaded_starter`) with `@flagsmith/flagsmith@12.6.0` exposures (`$flag_exposure`), primary goal `first_run_completed`, and guardrail `session_reset_or_error`. |
| **Track 02** — AI Agents & Feature Flags | **StatGuard Release & Janitor Agent** | `agent/`, `sandbox/` | Dual-mode Flagsmith CLI v2+ & Management API release agent enforcing SRM (`p >= 0.001`), minimum sample floors (`n >= 50`), 95% Bayesian credible intervals (blocking the **Bayesian Mirage**), guardrail regression checks, interactive `APPROVE` gate, flag archival, dead-code removal, and `gh pr create`. |
| **Track 04** — Flagsmith Agent Skills | **`flagsmith-statguard-ship`** | `.claude/skills/flagsmith-statguard-ship/` | `agentskills.io`-compliant workflow skill validated via `skills-ref==0.1.1` (`agentskills validate`) using CLI v2+ `--json --jq` projection scripts for measured token efficiency. |

---

## System Architecture

```text
+-------------------------------------------------------------------+
|                   Workspace Sandbox Web App (app/)                |
|  React + Vite + TS + @flagsmith/flagsmith@^12.6.0 (useExperiment) |
|  Persistent visitor_id (localStorage) + defaultFlags fallback     |
|                                                                   |
|  Control: blank_canvas         Treatment: preloaded_starter       |
|  Goal:    first_run_completed  Guardrail: session_reset_or_error  |
+-----------------------------+-------------------------------------+
                              |
       SDK Evaluation + Events| (Dual-Mode via Env Vars)
                              v
+-------------------------------------------------------------------+
|              Flagsmith Surface (Cloud OR Local Sandbox)           |
|  Mode "cloud":   edge.api.flagsmith.com + events.api.flagsmith.com|
|                  + api.flagsmith.com (Management API + Warehouse) |
|  Mode "sandbox": sandbox/ local HTTP server (127.0.0.1:8000)      |
|                  Exact Admin API + SDK API + Events + Stats Engine|
+-----------------------------+-------------------------------------+
                              ^
       CLI v2+ (--json --jq)  |  Admin REST + Traffic Injection
       + Management API       |
          +-------------------+-------------------+
          |                                       |
+---------+--------------------+      +-----------+-----------------+
|   Traffic Simulator          |      |   StatGuard Release Agent   |
|   (scripts/traffic/)         |      |   (agent/)                  |
|   @flagsmith/nodejs@^9.5.0   |      |   1. Bayesian Gatekeeper    |
|   Modes: aa, mirage,         |      |   2. Interactive APPROVE    |
|          guardrail, converged|      |   3. Dead-Code Janitor + PR |
+------------------------------+      +-----------------------------+
                                                  ^
                                                  | Wrapped by
                                      +-----------+-----------------+
                                      | Track 04 Agent Skill        |
                                      | .claude/skills/             |
                                      |   flagsmith-statguard-ship/ |
                                      | Validated via skills-ref    |
                                      +-----------------------------+
```

### "Delete Flagsmith Test" Compliance

Removing Flagsmith does **not** leave `app/` unchanged—Flagsmith performs causal product work:
- **Enrolled runtime (`useExperiment('workspace_onboarding_mode')`)**: Splits persistent visitors (`localStorage` key `statguard_visitor_id`) 50/50 between an empty scratchpad (`blank_canvas`) and a pre-populated runnable API/Webhook spec (`preloaded_starter`), firing `$flag_exposure` only when the editor renders and attributing `first_run_completed` and `session_reset_or_error` under the exact same visitor ID.
- **Unreachable / offline resilience**: `defaultFlags` safely serves `{ workspace_onboarding_mode: { enabled: true, value: 'blank_canvas' } }` and renders `Source: DEFAULT_FLAGS` in `data-testid="flagsmith-status-footer"`.
- **Post-experiment cleanup**: Once StatGuard retires `workspace_onboarding_mode`, the Dead-Code Janitor removes the Flagsmith wrapper and losing branch completely so `rg workspace_onboarding_mode app/` returns `0` matches.

---

## Prerequisites

- **Node.js** `>= 20.0.0` & `npm`
- **Python** `>= 3.11` & `uv` / `uvx`
- **Flagsmith CLI** `v2.0.0+` (NOT legacy `0.2.3`)
- **CLI utilities**: `jq`, `rg` (ripgrep), `git`, `gh` (authenticated for PR creation)
- **`skills-ref`** `== 0.1.1` (PyPI package exporting the `agentskills` validator CLI)

Run the automated setup script from the repository root to verify/install Flagsmith CLI `v2.0.0`, `skills-ref==0.1.1`, module dependencies, and initialize `.env` safely from [`.env.example`](.env.example):

```bash
chmod +x scripts/setup/setup.sh
./scripts/setup/setup.sh
```

---

## Environment Variables (Dual-Mode Configuration)

Store Cloud credentials in `.env` and Sandbox credentials in `.env.sandbox`. Both `.env` and `.env.*` (except [`.env.example`](.env.example)) are strictly gitignored. **Never commit or echo real API keys.**

| Variable | Sandbox (`STATGUARD_MODE=sandbox`) | Cloud (`STATGUARD_MODE=cloud`) | Purpose |
| :--- | :--- | :--- | :--- |
| `STATGUARD_MODE` | `sandbox` | `cloud` | Selects target Flagsmith backend |
| `FLAGSMITH_CLIENT_KEY` | `fs_sandbox_client_key` | `<your_cloud_client_key>` | Client-side SDK key |
| `FLAGSMITH_ENVIRONMENT_KEY` | `fs_sandbox_client_key` | `<your_cloud_client_key>` | Environment key used in Management API paths |
| `FLAGSMITH_SERVER_KEY` | `ser.fs_sandbox_server_key` | `<optional_server_key>` | Optional server key for local evaluation |
| `FLAGSMITH_API_KEY` | *(unused on custom host)* | `<your_org_api_token>` | Flagsmith Cloud Admin/Org API token (`Api-Key`) |
| `FLAGSMITH_API_KEY_127_0_0_1_8000` | `fs_sandbox_admin_token` | `N/A` | Host-scoped key required by Flagsmith CLI v2+ when `--api-url` is `http://127.0.0.1:8000` |
| `FLAGSMITH_API_KEY_localhost_8000` | `fs_sandbox_admin_token` | `N/A` | Host-scoped key for `http://localhost:8000` |
| `FLAGSMITH_ENVIRONMENT_KEY_127_0_0_1_8000` | `fs_sandbox_client_key` | `N/A` | Host-scoped client key for CLI `--sdk` calls |
| `FLAGSMITH_API_URL` | `http://127.0.0.1:8000/api/v1/` | `https://edge.api.flagsmith.com/api/v1/` | SDK API endpoint (must end in `/api/v1/`) |
| `FLAGSMITH_EVENTS_URL` | `http://127.0.0.1:8000/api/` | `https://events.api.flagsmith.com/` | SDK `eventsApiUrl` (SDK appends `v1/events`) |
| `FLAGSMITH_ADMIN_API_URL` | `http://127.0.0.1:8000` | `https://api.flagsmith.com` | Management API & Flagsmith CLI v2+ origin (no `/api/v1`) |
| `VITE_FLAGSMITH_ENV_KEY` | `fs_sandbox_client_key` | `<your_cloud_client_key>` | Browser SDK environment key |
| `VITE_FLAGSMITH_API_URL` | `http://127.0.0.1:8000/api/v1/` | `https://edge.api.flagsmith.com/api/v1/` | Browser SDK API endpoint |
| `VITE_FLAGSMITH_EVENTS_URL` | `http://127.0.0.1:8000/api/` | `https://events.api.flagsmith.com/` | Browser SDK events endpoint |
| `FLAGSMITH_PROJECT_ID` | `1` | `<auto_resolved>` | Resolved automatically by `provision_flagsmith.py` |
| `FLAGSMITH_FEATURE_NAME` | `workspace_onboarding_mode` | `workspace_onboarding_mode` | Experiment flag name |
| `FLAGSMITH_EXPERIMENT_ID` | `1` | `<experiment_id>` | Target Flagsmith experiment ID |
| `SANDBOX_HOST` / `SANDBOX_PORT` | `127.0.0.1` / `8000` | `N/A` | Local sandbox bind address |
| `STATGUARD_MIN_IDENTITIES` | `50` | `50` | Minimum identities per variant (`RESULTS_MIN_IDENTITIES_PER_VARIANT`) |
| `STATGUARD_MIN_CONVERSIONS` | `5` | `5` | Minimum conversions per variant (`RESULTS_MIN_CONVERSIONS_PER_VARIANT`) |
| `STATGUARD_MIN_CHANCE_TO_WIN` | `0.95` | `0.95` | Minimum Bayesian win probability threshold |
| `STATGUARD_SRM_ALPHA` | `0.001` | `0.001` | Sample Ratio Mismatch chi-squared threshold |
| `GITHUB_REPO` | `Rachasumanth/statguard` | `Rachasumanth/statguard` | Target GitHub repository for `gh pr create` |

> **Credential Boundary Note**: On Flagsmith Cloud, `VITE_FLAGSMITH_ENV_KEY` alone can evaluate flags and emit `$flag_exposure` + custom events once the experiment and warehouse exist, while `FLAGSMITH_API_KEY` (Organisation API Token) or `flagsmith login` is required for provisioning features/metrics/experiments, refreshing/reading results, completing experiments, and archiving flags.

---

## Quickstart — Mode A: Local Flagsmith Sandbox (Zero Cloud Side Effects)

Use Local Sandbox Mode to run the full end-to-end app, simulator, Bayesian Mirage & Guardrail blocks, and Dead-Code Janitor dry-runs locally without polluting live Flagsmith Cloud statistics.

### 1. Create `.env.sandbox` (if not already initialized)

```bash
cp .env.example .env.sandbox
```

Set `FLAGSMITH_CLIENT_KEY=fs_sandbox_client_key`, `FLAGSMITH_ENVIRONMENT_KEY=fs_sandbox_client_key`, and `VITE_FLAGSMITH_ENV_KEY=fs_sandbox_client_key` inside `.env.sandbox`.

### 2. Start the Local Flagsmith Sandbox Server

```bash
python3 -m sandbox.server --host 127.0.0.1 --port 8000 --no-rate-limit
```

Expected output:

```text
Flagsmith Sandbox listening on http://127.0.0.1:8000 (preseeded=False, rate_limit=False)
```

### 3. Provision the Flag, Metrics & 50/50 Experiment

In a second terminal:

```bash
python3 scripts/setup/provision_flagsmith.py --mode sandbox
```

Expected JSON summary (zero secrets printed):

```json
{
  "mode": "sandbox",
  "admin_api_url": "http://127.0.0.1:8000",
  "cli_version": "flagsmith version v2.0.0",
  "project_id": 1,
  "warehouse_type": "flagsmith",
  "warehouse_status": "connected",
  "feature_id": 1,
  "feature_name": "workspace_onboarding_mode",
  "variant_option_id": 1,
  "variant_key": "preloaded_starter",
  "metric_ids": {
    "first_run_completed": 1,
    "session_reset_or_error": 2
  },
  "experiment_id": 1,
  "experiment_status": "running"
}
```

### 4. Launch Workspace Sandbox Web App (`app/`)

```bash
set -a && source .env.sandbox && set +a
cd app && npm run dev -- --host 127.0.0.1 --port 5173
```

Open `http://127.0.0.1:5173` in a browser. The `flagsmith-status-footer` displays the active `workspace_onboarding_mode` value (`blank_canvas` or `preloaded_starter`), `Variant`, `Source`, and persistent `Visitor ID`, plus a **New Visitor ID** switcher.

### 5. Simulate Experiment Traffic & Test Every StatGuard Gate

```bash
# 5a. A/A baseline sanity check (identical ~30% conversion across both arms)
node scripts/traffic/simulate.mjs --mode aa --count 600 --seed 42 --json
./.claude/skills/flagsmith-statguard-ship/scripts/evaluate_gate.sh --experiment-id 1 --mode sandbox --json
# Expected: exit code 2, verdict "BLOCKED_INCONCLUSIVE", srm_p_value >= 0.001

# 5b. Bayesian Mirage trap (~84% win probability, 95% CI crosses zero)
curl -s -X POST http://127.0.0.1:8000/_sandbox/reset -H 'Content-Type: application/json' -d '{"preseed":true}'
node scripts/traffic/simulate.mjs --mode mirage --count 502 --seed 7 --json
./.claude/skills/flagsmith-statguard-ship/scripts/evaluate_gate.sh --experiment-id 1 --mode sandbox --json
# Expected: exit code 2, verdict "BLOCKED_INCONCLUSIVE", prints additional_sessions_needed_per_arm

# 5c. Guardrail regression trap (primary lifts, session_reset_or_error regresses sharply)
curl -s -X POST http://127.0.0.1:8000/_sandbox/reset -H 'Content-Type: application/json' -d '{"preseed":true}'
node scripts/traffic/simulate.mjs --mode guardrail --count 800 --seed 11 --json
./.claude/skills/flagsmith-statguard-ship/scripts/evaluate_gate.sh --experiment-id 1 --mode sandbox --json
# Expected: exit code 2, verdict "BLOCKED_GUARDRAIL"

# 5d. Converged ship + human APPROVE gate + dead-code cleanup (use --dry-run or an isolated worktree!)
curl -s -X POST http://127.0.0.1:8000/_sandbox/reset -H 'Content-Type: application/json' -d '{"preseed":true}'
node scripts/traffic/simulate.mjs --mode converged --count 800 --seed 19 --json
./.claude/skills/flagsmith-statguard-ship/scripts/evaluate_gate.sh --experiment-id 1 --mode sandbox --json
# Expected: exit code 0, verdict "SHIP_READY"

./.claude/skills/flagsmith-statguard-ship/scripts/ship_and_clean.sh \
  --experiment-id 1 --repo-root . --mode sandbox --dry-run
# Pauses at: "Type APPROVE to ship winner and clean up flag: "
```

---

## Quickstart — Mode B: Flagsmith Cloud

### 1. Configure `.env`

Copy `.env.example` to `.env` and populate your Flagsmith Cloud keys (never commit `.env`):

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

### 2. Provision Cloud Entities & Run Live Inspection

```bash
# Idempotently verify warehouse + provision flag, variant, metrics, and 50/50 experiment
python3 scripts/setup/provision_flagsmith.py --mode cloud

# Token-efficient Cloud inspection using flagsmith CLI v2+ --json --jq projection
./.claude/skills/flagsmith-statguard-ship/scripts/check_experiment.sh \
  --experiment-id "${FLAGSMITH_EXPERIMENT_ID}" --mode cloud --refresh

# Run StatGuard Bayesian & Guardrail Gates against Cloud results
./.claude/skills/flagsmith-statguard-ship/scripts/evaluate_gate.sh \
  --experiment-id "${FLAGSMITH_EXPERIMENT_ID}" --mode cloud --no-refresh --json
```

Verified Flagsmith Cloud provisioning IDs (`provision_flagsmith.py --mode cloud --json`, non-secret):
- `project_id`: `56960` (`warehouse_type`: `"flagsmith"`)
- `feature_id`: `308209` (`workspace_onboarding_mode`), `variant_option_id`: `38659` (`preloaded_starter`)
- `metric_ids`: `first_run_completed` (`1758`, `up`), `session_reset_or_error` (`1759`, `down`)
- `experiment_id`: `1712` (`status`: `"running"`)

When `evaluate_gate.sh` returns `SHIP_READY` (exit `0`), run `ship_and_clean.sh --mode cloud` interactively and type `APPROVE` to complete the Cloud experiment, archive `workspace_onboarding_mode`, clean `app/`, run `npm run build && npm test`, and open the GitHub cleanup PR via `gh pr create`.

---

## Track 01 — Experiment Readings & Traffic Disclosure

> **Traffic Source Disclosure**:
> All statistical validation scenarios below (`aa`, `mirage`, `guardrail`, `converged`) use deterministic synthetic visitor sessions generated by `scripts/traffic/simulate.mjs` (`@flagsmith/nodejs@^9.5.0`) emitting real `$flag_exposure`, `first_run_completed`, and `session_reset_or_error` events with explicit `flushEvents()` / `close()`, paired with interactive browser sessions in Workspace Sandbox (`app/`). Destructive negative tests (`aa`, `mirage`, `guardrail`) and Dead-Code Janitor execution are isolated to Local Sandbox and temporary git worktrees so live Flagsmith Cloud experiment statistics remain uncontaminated.

| Scenario | Traffic Source | Sessions (`Control` / `Treatment`) | SRM `p`-value | `first_run_completed` (`Control` -> `Treatment`, Lift, 95% CI, Win Prob) | `session_reset_or_error` Guardrail | StatGuard Verdict |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **A/A Baseline (`aa`, seed `101`)** | Simulated (`simulate.mjs`) | `600` (`309` / `291`) | `0.4624` | `31.4%` (`97/309`) -> `30.9%` (`90/291`), lift `-1.5%`, 95% CI `[-25.0%, +22.0%]`, win prob `45.1%` | `9.1%` -> `7.9%` (`-12.8%`, healthy) | `BLOCKED_INCONCLUSIVE` |
| **Bayesian Mirage (`mirage`, seed `42`)** | Simulated (`simulate.mjs`) | `502` (`259` / `243`) | `0.4752` | `31.3%` (`81/259`) -> `35.0%` (`85/243`), lift `+11.8%`, 95% CI `[-16.1%, +39.7%]`, win prob `79.7%` (`~1141` more/arm) | `8.9%` -> `5.3%` (`-39.8%`, healthy) | `BLOCKED_INCONCLUSIVE` |
| **Guardrail Regression (`guardrail`, seed `42`)** | Simulated (`simulate.mjs`) | `800` (`410` / `390`) | `0.4795` | `30.2%` (`124/410`) -> `44.1%` (`172/390`), lift `+45.8%`, 95% CI `[+18.9%, +72.8%]`, win prob `99.96%` | `9.0%` (`37/410`) -> `21.5%` (`84/390`), lift `+138.7%`, CI `[+52.4%, +224.9%]`, win prob `0.1%` | `BLOCKED_GUARDRAIL` |
| **Converged Winner (`converged`)** | Simulated (`simulate.mjs`) | `800` (`425` / `375`) | `0.0771` | `30.1%` (`128/425`) -> `46.7%` (`175/375`), lift `+54.9%`, 95% CI `[+26.9%, +83.0%]`, win prob `99.99%` | `9.2%` -> `7.2%` (`-21.5%`, healthy) | `SHIP_READY` -> `completed` |

---

## Track 02 — StatGuard Release Gates & Dead-Code Janitor

StatGuard enforces six sequential gates (never auto-mutating without human approval):

1. **Gate 1 — Sample Ratio Mismatch (`BLOCKED_SRM`, exit `2`)**: Blocks if `srm_p_value < 0.001` (once `total >= 100`).
2. **Gate 2 — Minimum Data Floor (`BLOCKED_COLLECTING_DATA`, exit `2`)**: Blocks if `inference` is `null`, `n < 50`, or occurrence conversions `sum < 5`.
3. **Gate 3 — Primary Goal 95% Credible Interval (`BLOCKED_INCONCLUSIVE`, exit `2`)**: Blocks unless `ci_low > 0` and `chance_to_win >= 0.95` (defeating the Bayesian Mirage and printing `additional_sessions_needed_per_arm`).
4. **Gate 4 — Guardrail Regression (`BLOCKED_GUARDRAIL`, exit `2`)**: Blocks if any `not_increase` guardrail metric shows credible harm (`ci_low > 0` or `chance_to_win < 0.05`).
5. **Gate 5 — Mandatory Human Approval (`ABORTED`, exit `3`)**: Displays full statistical scorecard + planned code diff and requires exact interactive `APPROVE` input.
6. **Gate 6 — Winner Promotion, Flag Archival & Dead-Code Cleanup (`exit 0`)**:
   - Completes experiment (`POST .../experiments/{id}/complete/`).
   - Archives flag (`flagsmith feature update workspace_onboarding_mode --archive`).
   - Strips `@statguard-flag-select-start/end`, `@statguard-flag-only-for`, and `@statguard-flag-only-during-experiment` regions in `app/`.
   - Verifies `rg workspace_onboarding_mode app/` returns `0` matches and `npm run build && npm test` passes.
   - Commits on `chore/retire-workspace-onboarding-mode` and creates PR via `gh pr create`.

---

## Track 04 — Agent Skill (`flagsmith-statguard-ship`) & Token Efficiency

The skill package lives at [`.claude/skills/flagsmith-statguard-ship/`](.claude/skills/flagsmith-statguard-ship/SKILL.md):

- [`SKILL.md`](.claude/skills/flagsmith-statguard-ship/SKILL.md): Strictly `agentskills.io`-compliant (byte-0 `---`, allowed YAML keys only, `< 100` lines).
- [`scripts/`](.claude/skills/flagsmith-statguard-ship/scripts/): Deterministic helpers (`check_experiment.sh`, `evaluate_gate.sh`, `ship_and_clean.sh`) using `flagsmith api ... --json --jq ...` and `statguard`.
- [`references/`](.claude/skills/flagsmith-statguard-ship/references/): On-demand [`api-contracts.md`](.claude/skills/flagsmith-statguard-ship/references/api-contracts.md) and [`decision-rules.md`](.claude/skills/flagsmith-statguard-ship/references/decision-rules.md).

### Validate Skill Compliance

```bash
agentskills validate .claude/skills/flagsmith-statguard-ship
agentskills read-properties .claude/skills/flagsmith-statguard-ship
# Or via uvx:
uvx --from skills-ref==0.1.1 agentskills validate .claude/skills/flagsmith-statguard-ship
```

### Token-Efficiency Comparison (`proof/token-usage.json`, `cl100k_base`)

| Workflow Approach | Payload Bytes | Payload Tokens | Skill Instruction Tokens | Total Context Tokens | Payload Reduction vs. Raw |
| :--- | ---: | ---: | ---: | ---: | :--- |
| **Unassisted Multi-Endpoint Raw Flagsmith API** | `5,471` | `1,522` | `0` | `1,522` | `Baseline` |
| **`flagsmith-statguard-ship` (`--json --jq` + `statguard`)** | `3,164` | `971` (`594` check + `377` eval) | `1,636` | `2,607` | **36.2%** (`551` tokens saved/cycle) |

---

## Judge Proof Index (`proof/`)

Every claim in this README and [`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md) maps to reproducible, secret-redacted artifacts under [`proof/JUDGE_PROOF_INDEX.md`](proof/JUDGE_PROOF_INDEX.md):

| Proof Requirement | Artifact Path(s) | Verification Status |
| :--- | :--- | :--- |
| 1. App UI Screenshots (`blank_canvas`, `preloaded_starter`, `DEFAULT_FLAGS`) | [`proof/screenshots/control-blank-canvas.png`](proof/screenshots/control-blank-canvas.png), [`proof/screenshots/treatment-preloaded-starter.png`](proof/screenshots/treatment-preloaded-starter.png), [`proof/screenshots/offline-fallback.png`](proof/screenshots/offline-fallback.png) | Verified (`1440x900`) |
| 2. A/A Baseline Sanity Check | [`proof/aa-baseline.json`](proof/aa-baseline.json), [`proof/aa-baseline.log`](proof/aa-baseline.log) | Verified (`600` sessions, `srm_p=0.4624`, `BLOCKED_INCONCLUSIVE`) |
| 3. Bayesian Mirage Block (CI crosses zero) | [`proof/bayesian-mirage-block.json`](proof/bayesian-mirage-block.json), [`proof/bayesian-mirage-block.log`](proof/bayesian-mirage-block.log) | Verified (`502` sessions, exit `2`, `BLOCKED_INCONCLUSIVE`, `~1141`/arm) |
| 4. Guardrail Regression Block | [`proof/guardrail-block.json`](proof/guardrail-block.json), [`proof/guardrail-block.log`](proof/guardrail-block.log) | Verified (`800` sessions, exit `2`, `BLOCKED_GUARDRAIL`) |
| 5. Converged Ship + Human `APPROVE` + Dead-Code Diff + PR | [`proof/converged-ship.log`](proof/converged-ship.log), [`proof/dead-code-cleanup.diff`](proof/dead-code-cleanup.diff), [`proof/cleanup-pr.json`](proof/cleanup-pr.json) | Verified (`completed`, archived, `rg app/` = `0`, build+test pass) |
| 6. `skills-ref` (`agentskills`) Validation Output | [`proof/skills-ref-validate.log`](proof/skills-ref-validate.log) | Verified (`validate` + `read-properties` exit `0`) |
| 7. Track 04 Token-Efficiency Logs (`cl100k_base`) | [`proof/token-usage.json`](proof/token-usage.json), [`proof/token-usage.md`](proof/token-usage.md) | Verified (`36.2%` payload token reduction: `1522 -> 971`) |
| 8. Git Security & Secret-Leak Audit | [`proof/git-security-audit.log`](proof/git-security-audit.log) | Verified (`0` secrets across tree, `proof/`, `README.md`, `git log -p`) |
| 9. Flagsmith Cloud Read-Only Health Check | [`proof/cloud-health.log`](proof/cloud-health.log) | Verified (`flags=2`, `project=56960`, `experiment=1712` running) |
| Full Judge Summary Index | [`proof/JUDGE_PROOF_INDEX.md`](proof/JUDGE_PROOF_INDEX.md) | Verified (`9/9` suite passed) |

---

## Key Flagsmith Integration Gotchas Handled

- **Multivariate variant key preservation**: Created base feature (`--value blank_canvas --enabled`) first, then `feature variant add --key preloaded_starter`—never `--variants` on `feature create`, which omits keys and drops `$flag_exposure` attribution.
- **Host-scoped CLI v2+ credentials**: Automatically exports `FLAGSMITH_API_KEY_<host>_<port>` (for `{prefix}.{secret}` Master API keys) or `FLAGSMITH_ACCESS_TOKEN_<host>_<port>` (for sandbox/OAuth tokens without `.`) whenever `FLAGSMITH_ADMIN_API_URL` is not `https://api.flagsmith.com`.
- **Events URL path convention**: SDKs append `v1/events` to `eventsApiUrl` (`http://127.0.0.1:8000/api/` -> `/api/v1/events`).
- **5-minute `results/refresh/` throttle**: Handles HTTP `429` (`Retry-After`) gracefully and falls back to cached `GET .../results/`.
- **Event buffer flushing**: Browser SDK calls `await flagsmith.flushEvents()` on events & `beforeunload`/`pagehide`; Node simulator calls `await flagsmith.flushEvents()` and `await flagsmith.close()` in `try/finally`.
- **MCP experiment restriction**: Never invokes Flagsmith MCP to start experiments; uses `POST .../experiments/{id}/start/`.
