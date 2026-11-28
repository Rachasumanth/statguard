# StatGuard + Workspace Sandbox — Architecture & Implementation Plan

StatGuard + Workspace Sandbox is an integrated feature-experimentation, statistical release-gating, and automated flag-hygiene system built around Flagsmith Experimentation (Beta), Flagsmith CLI v2+, and Agent Skills (`agentskills.io`).

It spans three complementary judging tracks in a single cohesive codebase:

1. **Track 01 — Test Something Real (`app/` + `scripts/traffic/`)**: **Workspace Sandbox**, a Developer Prompt & API Spec Playground running a genuine behavioral product experiment (`workspace_onboarding_mode`) comparing `blank_canvas` (control) vs. `preloaded_starter` (treatment) using real Flagsmith SDK exposures (`$flag_exposure`) and downstream conversion/guardrail events (`first_run_completed`, `session_reset_or_error`).
2. **Track 02 — AI Agents & Feature Flags (`agent/`)**: **StatGuard**, a deterministic release and flag-hygiene agent powered by Flagsmith CLI v2+ (`flagsmith api`, `--json`, `--jq`) and the Management API that enforces Bayesian credible-interval, Sample Ratio Mismatch (SRM), and guardrail gates, pauses for mandatory human `APPROVE` confirmation, completes the experiment with the winning rollout decision, and eliminates stale flag code via a clean GitHub pull request (`gh pr create`).
3. **Track 04 — Flagsmith Agent Skills (`.claude/skills/flagsmith-statguard-ship/`)**: **`flagsmith-statguard-ship`**, a strict `agentskills.io`-compliant workflow skill wrapping the StatGuard ship-and-cleanup lifecycle in token-efficient CLI + `jq` + `git` + `gh` + `rg` plumbing, validated with `skills-ref validate` and logged for token efficiency.

---

## 1. Verified Toolchain & Flagsmith SDK Baseline

All versions and API surfaces below are verified directly against package registries and official Flagsmith source code so zero builders rely on guessed or legacy interfaces.

| Component | Verified Version | Constraint / Source Verification | Critical Usage Rules |
| :--- | :--- | :--- | :--- |
| Browser/React SDK | `@flagsmith/flagsmith@12.6.0` | `>= 12.4.0` required | Use `FlagsmithProvider` + `useExperiment('workspace_onboarding_mode')` from `@flagsmith/flagsmith/react`, `enableEvents: true`, `defaultFlags`, `trackEvent`, and `flushEvents()`. Passing `eventProcessorConfig` without `enableEvents: true` throws at `init()`. |
| Node.js SDK | `@flagsmith/nodejs@9.5.0` | `>= 9.1.0` required | **Never** use legacy `flagsmith-nodejs`. `getExperimentFlag(featureName, identifier, traits?)` is `async` and requires `enableEvents: true`. `trackEvent(event, { identifier, value, traits, metadata })` is synchronous and requires an explicit `identifier`. Always call `await flagsmith.close()` before process exit. |
| Python SDK | `flagsmith==6.7.0` | `>= 6.3.0` required | Import `Flagsmith, EventProcessorConfig` from `flagsmith`. Use `EventProcessorConfig(max_buffer_items=1)` for short-lived scripts and call `flagsmith.close()`. |
| Flagsmith CLI | `v2.0.0` (`@flagsmith/cli@2.0.0` or `get.flagsmith.com`) | `v2+` required | **Never** install legacy `flagsmith-cli@0.2.3`. Install via `curl -fsSL https://get.flagsmith.com \| sh` or `npm install -g @flagsmith/cli@2.0.0`. Supports `--json`, `--jq`, `flagsmith api <path> --input -`, `feature create`, `feature variant add`, `feature update --archive`. **Never** use MCP to start experiments. |
| Skill Validator | `skills-ref==0.1.1` | PyPI `skills-ref` | Run via `uvx skills-ref validate` or `skills-ref validate`. Byte-0 `---` YAML frontmatter restricted strictly to `name`, `description`, `license`, `allowed-tools`, `metadata`, `compatibility`. |

### Critical API & Behavior Gotchas Enforced Across All Builders

1. **Multivariate Flag Creation Order**:
   - Create base feature first: `flagsmith feature create workspace_onboarding_mode --value blank_canvas --enabled`
   - Add keyed treatment variant next: `flagsmith feature variant add workspace_onboarding_mode --value preloaded_starter --key preloaded_starter --weight 0`
   - **Never** pass `--variants` during `feature create` — it omits `key`, causing Flagsmith to drop exposure attribution (`variant === null`).
2. **Event Ingestion URL Path Convention**:
   - SDKs append `v1/events` to `eventsApiUrl`.
   - Cloud: omit override (defaults to `https://events.api.flagsmith.com/`, posting to `https://events.api.flagsmith.com/v1/events`).
   - Local Sandbox / Self-Hosted Core API: pass `eventsApiUrl: "http://127.0.0.1:8000/api/"` so SDKs post to `http://127.0.0.1:8000/api/v1/events`.
3. **Host-Scoped Credentials in Flagsmith CLI v2+**:
   - Whenever `FLAGSMITH_API_URL` differs from `https://api.flagsmith.com`, Flagsmith CLI v2+ **ignores** unscoped `FLAGSMITH_API_KEY` and reads `FLAGSMITH_API_KEY_<host>_<port>` (`.` and `:` replaced by `_`, `-` replaced by `__`). Local sandbox setups must export `FLAGSMITH_API_KEY_127_0_0_1_8000` (and `FLAGSMITH_API_KEY_localhost_8000` if using localhost).
4. **Refresh Endpoint Rate Limit**:
   - `POST /api/v1/environments/<env_key>/experiments/<id>/results/refresh/` and `.../exposures/refresh/` are throttled server-side to once every 5 minutes (`429 Too Many Requests` with `Retry-After`). Agents must handle `429` gracefully or fall back to cached `GET .../results/`.
5. **Stats Engine Parity**:
   - Flagsmith's backend (`api/experimentation/stats.py` and `constants.py`) enforces:
     - `RESULTS_MIN_IDENTITIES_PER_VARIANT = 50`
     - `RESULTS_MIN_CONVERSIONS_PER_VARIANT = 5` (for `occurrence` metrics)
     - `SRM_MIN_TOTAL_IDENTITIES = 100` with SRM threshold `srm_p_value < 0.001`
     - Delta-method 95% credible interval (`_Z_95 = 1.959963984540054`) on relative lift `(treatment.mean - control.mean) / control.mean`, with `chance_to_win = NormalDist().cdf(lift / se)` (inverted `1.0 - chance_to_win` when `direction == "down"`).

---

## 2. System Architecture

```text
+-------------------------------------------------------------------+
|                   Workspace Sandbox Web App (app/)                |
|  React + Vite + TS + @flagsmith/flagsmith@12.6.0 (useExperiment)  |
|  Persistent visitor_id (localStorage) + defaultFlags fallback     |
|                                                                   |
|  Control: blank_canvas         Treatment: preloaded_starter       |
|  Metrics: first_run_completed  Guardrail: session_reset_or_error  |
+-----------------------------+-------------------------------------+
                              |
       SDK Evaluation + Events| (Dual-Mode Switch via Env Vars)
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
|   @flagsmith/nodejs@9.5.0    |      |   1. Bayesian Gatekeeper    |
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

### Dual-Mode Design (`cloud` vs `sandbox`)

Every component targets the same HTTP endpoints and JSON schemas defined in [CONTRACTS.md](docs/CONTRACTS.md):
- **Live Cloud Mode (`STATGUARD_MODE=cloud`)**: Points SDKs at `https://edge.api.flagsmith.com/api/v1/` and `https://events.api.flagsmith.com/`, and points CLI/agent at `https://api.flagsmith.com` authenticated with the Flagsmith Cloud Organisation API Token (`FLAGSMITH_API_KEY`) + Client-side Environment Key (`FLAGSMITH_ENVIRONMENT_KEY` / `VITE_FLAGSMITH_ENV_KEY`). Uses Flagsmith Cloud's managed warehouse and Bayesian results engine for real experiment provisioning, live traffic, dashboard screenshots, and CLI v2+ management operations.
- **Local Sandbox Mode (`STATGUARD_MODE=sandbox`)**: Starts `sandbox/` on `http://127.0.0.1:8000` implementing deterministic identity bucketing (matching Flagsmith's percentage-split hashing), Flagsmith Admin REST endpoints (organisations, projects, features, mv-options, environments, warehouse-connections, experiment-metrics, experiments, start, pause, complete, results/refresh, results, exposures), SDK endpoints (`/api/v1/flags/`, `/api/v1/identities/`, `/api/v1/events`), and Flagsmith's exact Bayesian delta-method & chi-squared SRM engine. Crucially, Local Sandbox Mode isolates offline/CI tests and deterministic **Bayesian Mirage** and **Guardrail Regression** refusal proofs so they never pollute live Flagsmith Cloud experiment statistics.

---

## 3. Product Experiment Design (Track 01)

### Hypothesis
Pre-populating the Workspace Sandbox prompt/API spec editor with a runnable starter specification (`preloaded_starter`) increases the proportion of new visitors who complete their first execution (`first_run_completed`) compared to an empty editor (`blank_canvas`), without increasing workspace reset or error abandonment (`session_reset_or_error`).

### Experiment Entities
- **Feature Flag**: `workspace_onboarding_mode` (`MULTIVARIATE`, enabled)
  - Control base value: `"blank_canvas"` (variant key: `"control"`, 50% allocation)
  - Treatment variant: value `"preloaded_starter"`, key `"preloaded_starter"` (50% allocation)
- **Primary Goal Metric**: `first_run_completed`
  - Aggregation: `occurrence`
  - Direction: `up` (`expected_direction: "increase"`)
  - Trigger: User validates & runs a spec in the playground for the first time in their session.
- **Guardrail Metric**: `session_reset_or_error`
  - Aggregation: `occurrence`
  - Direction: `down` (`expected_direction: "not_increase"`)
  - Trigger: User triggers "Reset Workspace" after viewing starter clutter OR hits an unhandled schema/runtime execution error.
- **Identity & "Delete Flagsmith Test" Compliance**:
  - Each browser session persists a deterministic visitor UUID in `localStorage` (`statguard_visitor_id`) and supports switching/resetting identity in a transparent demo debug drawer for live testing.
  - Evaluating `useExperiment('workspace_onboarding_mode')` happens directly at the workspace editor mount so `$flag_exposure` only fires when the user renders the onboarding mode.
  - If Flagsmith is unreachable, `defaultFlags` safely serves `blank_canvas` (`enabled: true`) and surfaces `source: DEFAULT_FLAGS` in the verification footer.
  - Removing Flagsmith collapses `app/` to a single static fallback mode, passing the "delete Flagsmith test".

---

## 4. StatGuard Agent & Skill Design (Track 02 & Track 04)

### StatGuard Statistical Decision Engine (`agent/`)

Given an experiment ID and environment key, StatGuard retrieves `GET /api/v1/environments/{env_key}/experiments/{id}/` and `GET .../results/` (calling `POST .../results/refresh/` first unless `--no-refresh` is set or `429` throttle is active):

1. **Gate 1 — Sample Ratio Mismatch (SRM)**:
   - If `srm_p_value is not None and srm_p_value < 0.001`: **BLOCK** (`BLOCKED_SRM`). Traffic assignment is skewed and inference cannot be trusted.
2. **Gate 2 — Minimum Data Floor**:
   - Inspect every arm (`control`, treatment variants) across attached metrics.
   - If `inference` for the candidate variant is `None`, or `n < 50`, or (for `occurrence` metrics) conversions `sum < 5`: **BLOCK** (`BLOCKED_COLLECTING_DATA`).
3. **Gate 3 — Primary Goal 95% Credible Interval (Bayesian Mirage Guard)**:
   - Require `inference.ci_low > 0` (for `increase` goal) AND `inference.chance_to_win >= 0.95`.
   - Explicitly catches the **Bayesian Mirage** (e.g., `chance_to_win = 0.84` with `lift = +0.149` and 95% CI `[-0.141, +0.440]` crossing zero).
   - Computes an analytical sample-size estimate (`additional_sessions_needed`) from the observed standard error to tell the engineer approximately how many more sessions per arm are required for the credible interval lower bound to clear zero.
4. **Gate 4 — Guardrail Regression Check**:
   - For any attached metric with `expected_direction == "not_increase"` (`direction == "down"`):
     - If guardrail `inference` shows credible harm (`ci_low > 0` or `chance_to_win < 0.05`, remembering `stats.py` sets `chance_to_win = 1 - P(lift > 0)` for `direction == "down"`): **BLOCK** (`BLOCKED_GUARDRAIL`).
     - Also emit a warning if guardrail sample counts are still collecting data (`n < 50`).
5. **Gate 5 — Interactive Human Approval Gate**:
   - Even when Gate 1–4 return `SHIP_READY`, StatGuard **never** mutates Flagsmith or opens a PR automatically.
   - Prints a structured terminal summary (metric rates, lift, 95% credible intervals, win probability, SRM p-value, guardrail verdict, target code diff summary).
   - Prompts: `Type APPROVE to complete experiment, archive flag, and open cleanup PR:` — any input other than exact `APPROVE` (or non-interactive EOF) aborts cleanly with zero mutations.
6. **Gate 6 — Winner Promotion & Dead-Code Janitor**:
   - Calls `POST /api/v1/environments/{env_key}/experiments/{id}/complete/` with `{"rollout_decision": "variant", "rollout_variant": <winning_option_id>}` (or `"control"` if control won).
   - Archives the retired feature flag via `flagsmith feature update workspace_onboarding_mode --archive` (or REST `PATCH /api/v1/projects/{project_id}/features/{feature_id}/` with `{"is_archived": true}`).
   - Scans `app/` with `rg` for `workspace_onboarding_mode` and removes the losing `blank_canvas` branch and Flagsmith experiment wrapper around the shipped `preloaded_starter` experience (preserving clean, valid TypeScript/JSX).
   - Runs `app/` build and tests (`npm run build` / `npm test`) to guarantee the cleaned codebase compiles and passes.
   - Creates branch `chore/retire-workspace-onboarding-mode`, commits changes, and executes `gh pr create` (with `--skip-pr` / `--dry-run` option for isolated test harnesses).

### Track 04 Agent Skill (`.claude/skills/flagsmith-statguard-ship/`)

- Strictly conforms to `agentskills.io` & `skills-ref==0.1.1`:
  - `SKILL.md` starts at byte 0 with `---`, uses only allowed frontmatter keys (`name`, `description`, `license`, `compatibility`, `allowed-tools`, `metadata`), `name` equals `flagsmith-statguard-ship`, body stays concise (`< 250` lines).
  - `scripts/` encapsulates deterministic `flagsmith api ... --jq ...` and `statguard` invocations so the coding agent avoids loading raw multi-page JSON responses into context.
  - `references/` holds compact JSON payload templates and decision threshold tables loaded on demand.

---

## 5. Setup & Provisioning Automation Plan (`scripts/setup/`)

To make onboarding zero-assumption and repeatable across both **Local Sandbox** and **Flagsmith Cloud**, `scripts/setup/` provides `setup.sh` and `provision_flagsmith.py`:

### Automated Setup Steps
1. **Verify / Install Tooling**:
   - Check `flagsmith --version`; if missing or `< v2.0.0`, install Flagsmith CLI v2.0.0 via `curl -fsSL https://get.flagsmith.com | sh -s -- --version v2.0.0 --no-modify-path` (fallback: `npm install -g @flagsmith/cli@2.0.0`).
   - Check `skills-ref --version`; if missing, install via `uv tool install skills-ref==0.1.1` (or validate via `uvx skills-ref validate`).
   - Install module dependencies cleanly (`app/`, `scripts/traffic/`, `agent/`, `sandbox/`, `tests/`).
2. **Generate Local `.env` (Never Tracked)**:
   - Copy `.env.example` to `.env` if absent (or update keys non-destructively), preserving local secrets (`FLAGSMITH_CLIENT_KEY`, `VITE_FLAGSMITH_ENV_KEY`, `FLAGSMITH_ENVIRONMENT_KEY`, `FLAGSMITH_API_KEY`) strictly inside gitignored `.env` without ever writing real secrets to `.env.example`, docs, `proof/`, or git history.
3. **Environment Lookup & Warehouse Check (Idempotent)**:
   - Resolve `project` ID automatically from `FLAGSMITH_ENVIRONMENT_KEY` via `GET /api/v1/environments/{env_key}/` (`flagsmith api api/v1/environments/<env_key>/ --jq .project`) so users only need their Environment Key and Organisation API Token (`FLAGSMITH_API_KEY`).
   - Verify warehouse exists: `GET /api/v1/environments/{env_key}/warehouse-connections/` (stop with instructions if empty on Cloud; auto-provisioned in Sandbox).
4. **Provision Flagsmith Entities & Start Experiment (Idempotent)**:
   - Create `workspace_onboarding_mode` (`--value blank_canvas --enabled` if missing) and add variant (`--value preloaded_starter --key preloaded_starter --weight 0` if missing).
   - Create occurrence metrics `first_run_completed` (`direction: "up"`) and `session_reset_or_error` (`direction: "down"`) if not already present.
   - Create the 50/50 experiment attaching `first_run_completed` (`expected_direction: "increase"`) and `session_reset_or_error` (`expected_direction: "not_increase"`), then call `POST .../experiments/{id}/start/` and verify `status === "running"`.
   - Record resolved non-secret IDs (`FLAGSMITH_PROJECT_ID`, `FLAGSMITH_EXPERIMENT_ID`) into local `.env` / stdout summary (redacting all tokens).

### Credential Boundaries (Cloud Client Key vs Cloud Admin Auth vs Sandbox)

| Capability | Cloud Client-Side Key Only (`VITE_FLAGSMITH_ENV_KEY`) | Cloud Admin Auth (`flagsmith login` or `FLAGSMITH_API_KEY` Org Token) | Local Sandbox (`STATGUARD_MODE=sandbox`) |
| :--- | :--- | :--- | :--- |
| `app/` live flag read & `defaultFlags` fallback | Works immediately | Works | Works immediately |
| SDK exposure & event emission (`$flag_exposure`, `trackEvent`) | Works once experiment & warehouse exist in Cloud | Required to provision experiment if not yet created | Works immediately (pre-seeded warehouse) |
| Warehouse check, feature/variant/metric/experiment creation & `start/` | Blocked (`401`/`403` — Admin API requires Org Token or OAuth) | Works via `flagsmith api` / `provision_flagsmith.py` | Works immediately with local sandbox admin token |
| `results/refresh/`, `results/`, `complete/`, `--archive` | Blocked (Admin API only) | Works via `flagsmith` CLI v2+ & StatGuard | Works immediately with local sandbox admin token |
| Node/Python `enableLocalEvaluation: true` | Requires Server-side Key (`ser.*`) | Generated via `flagsmith environment key create` | Optional (`ser.*` provided by sandbox; remote eval also works with client key) |

---

## 6. Build Sequence (Dependency-Ordered)

1. **Tier 0 — Scaffold & Contracts (Architect)**: `.gitignore`, `.env.example`, `IMPLEMENTATION_PLAN.md`, `docs/CONTRACTS.md`, clean `git` repo on `main`.
2. **Tier 1 — Foundation (`sandbox/` + `scripts/setup/`)**: Local Flagsmith Sandbox Server implementing SDK, Admin, Events, and exact Bayesian Stats endpoints + automated setup/provisioning scripts.
3. **Tier 2 — Parallel Product, Simulator, Agent & Skill Modules**:
   - `app/` (`web-app`): Workspace Sandbox React + Vite + TS playground using `@flagsmith/flagsmith@12.6.0`.
   - `scripts/traffic/` (`traffic-sim`): `@flagsmith/nodejs@9.5.0` simulator supporting `aa`, `mirage`, `guardrail`, and `converged` profiles.
   - `agent/` (`statguard-agent`): Bayesian Gatekeeper, Human Approval Gate, Dead-Code Janitor, and `gh` PR integration.
   - `.claude/skills/flagsmith-statguard-ship/` + `README.md` (`skill-docs`): Track 04 skill package + helper scripts + zero-assumption documentation.
4. **Tier 3 — Verification & Proof (`tests/` + `proof/`)**: Automated contract & E2E tests, browser screenshot capture, statistical scenario logs, `skills-ref validate`, token accounting, and git security audit.

---

## 7. Secret Redaction & Judge Proof Plan

### Strict Secret-Redaction Rules
- **Zero Secrets in Repo or Proof Artifacts**: `.env`, `.env.*` (except `.env.example`), `flagsmith.env`, and `flagsmith.json` remain strictly gitignored.
- **Automated Log Sanitization**: Any command output, HTTP trace, or summary saved to `proof/` or `README.md` MUST redact `FLAGSMITH_API_KEY`, `FLAGSMITH_SERVER_KEY` (`ser.*`), `Authorization: Api-Key ...`, `Authorization: Bearer ...`, and non-sandbox environment keys (`<REDACTED>`).
- **Cloud vs. Sandbox Proof Separation**: Live Flagsmith Cloud captures validate real Cloud provisioning, traffic ingestion, and dashboard/API results for the primary experiment, while Local Flagsmith Sandbox isolates destructive/negative test scenarios (A/A baseline, Bayesian Mirage block, Guardrail block, and Janitor PR dry-run) so live Cloud statistics stay uncontaminated.

Every claim in the repository `README.md` and demo video is backed by verifiable artifacts saved under `proof/` (free of secrets):

| Proof Artifact | Output Path (`proof/`) | Capture Method / Verification Gate |
| :--- | :--- | :--- |
| **1. App Screenshots & Fallback Proof** | `proof/screenshots/control-blank-canvas.png`<br>`proof/screenshots/treatment-preloaded-starter.png`<br>`proof/screenshots/offline-fallback.png` | Headless browser capture against running `app/` + `sandbox/` showing distinct onboarding UIs, visible variant footer (`workspace_onboarding_mode`, `variant`, `visitor_id`, `source`), and clean `DEFAULT_FLAGS` fallback when Flagsmith API is unreachable. |
| **2. A/A Baseline Sanity Logs** | `proof/aa-baseline.json`<br>`proof/aa-baseline.log` | Run `scripts/traffic/` in `--mode aa` (equal conversion/guardrail probabilities across arms) -> refresh results -> assert `srm_p_value >= 0.001`, roughly 50/50 exposures, and `BLOCKED_INCONCLUSIVE` (CI crosses 0). |
| **3. Bayesian Mirage Block Proof** | `proof/bayesian-mirage-block.json`<br>`proof/bayesian-mirage-block.log` | Seed/simulate 502 sessions (~247 control @ ~30.4%, ~255 variant @ ~34.9%, lift ~+14.9%, win prob ~84%, 95% CI spanning `[-14%, +44%]`) -> run `statguard evaluate` & `statguard ship` -> verify StatGuard exits non-zero (`BLOCKED_INCONCLUSIVE`) and prints required additional sessions. |
| **4. Guardrail Block Proof** | `proof/guardrail-block.json`<br>`proof/guardrail-block.log` | Seed/simulate sufficient sample where `first_run_completed` CI clears 0 positively (`chance_to_win >= 0.95`), while `session_reset_or_error` regresses (`ci_low > 0` / `chance_to_win < 0.05`) -> verify StatGuard exits non-zero (`BLOCKED_GUARDRAIL`) and blocks rollout. |
| **5. Converged Ship + Human Approval + Cleanup PR Proof** | `proof/converged-ship.log`<br>`proof/dead-code-cleanup.diff`<br>`proof/cleanup-pr.json` | Run converged traffic where `first_run_completed` 95% CI > 0 (`chance_to_win >= 0.95`), `srm_p_value >= 0.001`, and `session_reset_or_error` is flat -> run `statguard ship` -> capture interactive `APPROVE` prompt -> confirm experiment transitions to `completed`, flag is archived, `rg workspace_onboarding_mode app/` returns 0 hits, `app/` build + tests pass, and `gh pr create` / branch diff artifact is recorded. |
| **6. `skills-ref` Validation Proof** | `proof/skills-ref-validate.log` | Run `skills-ref validate .claude/skills/flagsmith-statguard-ship` and `skills-ref read-properties .claude/skills/flagsmith-statguard-ship` -> assert exit code `0` and zero warnings/errors. |
| **7. Track 04 Token-Efficiency Logs** | `proof/token-usage.json`<br>`proof/token-usage.md` | Measure and log exact input/output/total tokens (using `cl100k_base`/tokenizer counts + CLI payload byte counts) comparing unassisted multi-endpoint Flagsmith API discovery vs `flagsmith-statguard-ship` (`--json --jq` scripts), mirrored into `README.md`. |
| **8. Git Security Audit** | `proof/git-security-audit.log` | Verify `.gitignore` tracks zero `.env`, `flagsmith.env`, or `flagsmith.json`; scan full `git log -p` and working tree for Flagsmith keys (`ser.`, `fs_`, live client/org tokens) and confirm zero matches. |
