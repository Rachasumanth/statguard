# StatGuard + Workspace Sandbox — Engineering Contracts

This document is the single source of truth for directory ownership, identifiers, Flagsmith JSON schemas, dual-mode routing, and module interfaces. Builders MUST NOT modify files outside their owned directories or alter shared contracts without coordinator/architect sign-off.

---

## 1. Non-Overlapping Directory Ownership

| Agent Role | Owned Paths (Exclusive Write Access) | Read-Only Dependencies |
| :--- | :--- | :--- |
| `architect` | `.gitignore`, `.env.example`, `IMPLEMENTATION_PLAN.md`, `docs/CONTRACTS.md` | Strategy doc |
| `sandbox` | `sandbox/**`, `scripts/setup/**` | `docs/CONTRACTS.md` |
| `web-app` | `app/**` | `docs/CONTRACTS.md` |
| `traffic-sim` | `scripts/traffic/**` | `docs/CONTRACTS.md` |
| `statguard-agent` | `agent/**` | `docs/CONTRACTS.md`, `app/**` (ONLY during Janitor execution/test on isolated temp/branch copies, never during agent build) |
| `skill-docs` | `.claude/skills/flagsmith-statguard-ship/**`, `README.md` | `docs/CONTRACTS.md`, `agent/**` CLI interface, `scripts/setup/**` |
| `verifier` | `tests/**`, `proof/**` | All modules (read + execute; reports defects to owners, does not rewrite feature source files) |

**Dependency Isolation Rule**: Each component maintains its own dependency manifest (`app/package.json`, `scripts/traffic/package.json`, `sandbox/pyproject.toml`, `agent/pyproject.toml`, `tests/pyproject.toml`) — do **not** create a shared root `package.json` or shared root `pyproject.toml`.

---

## 2. Canonical Flag, Variant, Metric, and Identity Names

All modules MUST use these exact case-sensitive strings:

| Entity | Canonical Value | Notes |
| :--- | :--- | :--- |
| Experiment Feature Name | `workspace_onboarding_mode` | Multivariate (`MULTIVARIATE`), `default_enabled: true` |
| Control Base Value | `"blank_canvas"` | Set via `flagsmith feature create workspace_onboarding_mode --value blank_canvas --enabled`. Flagsmith assigns `variant: "control"` when identity falls in control remainder. |
| Treatment Variant Value | `"preloaded_starter"` | Added via `flagsmith feature variant add workspace_onboarding_mode --value preloaded_starter --key preloaded_starter --weight 0`. |
| Treatment Variant Key | `"preloaded_starter"` | Required `--key` so `$flag_exposure` attributes `value: "preloaded_starter"`. |
| Primary Goal Event / Metric | `first_run_completed` | Aggregation: `"occurrence"`, Metric `direction`: `"up"`, Experiment `expected_direction`: `"increase"`. |
| Guardrail Event / Metric | `session_reset_or_error` | Aggregation: `"occurrence"`, Metric `direction`: `"down"`, Experiment `expected_direction`: `"not_increase"`. |
| Browser Identity Storage Key | `statguard_visitor_id` | Persisted in browser `localStorage`; format `vis_<uuid_or_hex>`. |
| Exposure Event Name | `$flag_exposure` | Emitted automatically by SDK `getExperimentFlag` / `useExperiment` when `enableEvents` is true and `experiment.inExperiment` (or `in_experiment`) is true. |

### Control vs. Treatment Variant Representation
- When Flagsmith evaluates `workspace_onboarding_mode` for an enrolled identity:
  - **Control arm** (50%): `flag.value === "blank_canvas"`, `flag.variant === "control"`, `flag.experiment.inExperiment === true`.
  - **Treatment arm** (50%): `flag.value === "preloaded_starter"`, `flag.variant === "preloaded_starter"`, `flag.experiment.inExperiment === true`.
- In UI code (`app/`), branch strictly on `flag?.value === "preloaded_starter"` vs `"blank_canvas"` (treating unknown/fallback/control values safely as `"blank_canvas"`).
- In stats/results payloads (`results.payload.metrics[].variants`), Flagsmith always keys control as `"control"` and treatment as `"preloaded_starter"`.

---

## 3. Dual-Mode Environment & URL Contract

Every component supports `STATGUARD_MODE=sandbox` (default for local/CI) and `STATGUARD_MODE=cloud` via environment variables only — zero hardcoded mode branches in business logic.

- **Env File Convention**:
  - `.env` (gitignored): holds **Live Flagsmith Cloud** credentials (`STATGUARD_MODE=cloud`, Cloud `VITE_FLAGSMITH_ENV_KEY`, `FLAGSMITH_ENVIRONMENT_KEY`, `FLAGSMITH_API_KEY`).
  - `.env.sandbox` (gitignored via `.env.*`): holds **isolated Local Flagsmith Sandbox** credentials (`STATGUARD_MODE=sandbox`, `http://127.0.0.1:8000/...`, `FLAGSMITH_API_KEY_127_0_0_1_8000`) so local/CI tests and negative proof runs never mix with or overwrite Cloud credentials.

| Variable | Sandbox Value | Cloud Value | Consumer |
| :--- | :--- | :--- | :--- |
| `STATGUARD_MODE` | `sandbox` | `cloud` | All |
| `VITE_FLAGSMITH_ENV_KEY` / `FLAGSMITH_CLIENT_KEY` / `FLAGSMITH_ENVIRONMENT_KEY` | `<sandbox_client_key>` | `<cloud_client_key>` | `app/`, `scripts/traffic/`, `scripts/setup/`, `agent/` |
| `VITE_FLAGSMITH_API_URL` / `FLAGSMITH_API_URL` | `http://127.0.0.1:8000/api/v1/` | `https://edge.api.flagsmith.com/api/v1/` | SDKs (`app/`, `scripts/traffic/`) |
| `VITE_FLAGSMITH_EVENTS_URL` / `FLAGSMITH_EVENTS_URL` | `http://127.0.0.1:8000/api/` | `https://events.api.flagsmith.com/` | SDKs (`eventsApiUrl`) — SDK appends `v1/events` |
| `FLAGSMITH_ADMIN_API_URL` | `http://127.0.0.1:8000` | `https://api.flagsmith.com` | `agent/`, `scripts/setup/`, Flagsmith CLI (`--api-url` / `FLAGSMITH_API_URL` without `/api/v1`) |
| `FLAGSMITH_API_KEY` | (unused by CLI on non-default host) | `<org_api_token>` | `agent/`, `scripts/setup/`, CLI on Cloud (`Authorization: Api-Key <token>`) |
| `FLAGSMITH_API_KEY_127_0_0_1_8000` | `fs_sandbox_admin_token` | N/A | Flagsmith CLI v2+ when pointing at `http://127.0.0.1:8000` |
| `FLAGSMITH_API_KEY_localhost_8000` | `fs_sandbox_admin_token` | N/A | Flagsmith CLI v2+ when pointing at `http://localhost:8000` |

> **CLI URL Note**: `flagsmith` CLI v2+ takes `FLAGSMITH_API_URL` as the **origin** (e.g., `http://127.0.0.1:8000` or `https://api.flagsmith.com`) and prepends `/api/v1/...` internally, whereas Flagsmith SDKs (`@flagsmith/flagsmith`, `@flagsmith/nodejs`, Python `flagsmith`) expect `api` / `apiUrl` / `api_url` ending with `/api/v1/`.

---

## 4. Verified Shared Flagsmith JSON Schemas

All schemas below match Flagsmith v2+ CLI, Flagsmith Core backend (`api/experimentation/`), and SDKs (`@flagsmith/flagsmith@12.6.0`, `@flagsmith/nodejs@9.5.0`, `flagsmith==6.7.0`).

### 4.1 SDK Identity Flags (`GET /api/v1/identities/?identifier=<id>` and `POST /api/v1/identities/`)
Header: `X-Environment-Key: <client_or_server_key>`

```json
{
  "identifier": "vis_1234",
  "traits": [],
  "flags": [
    {
      "id": 1,
      "feature": {
        "id": 10,
        "name": "workspace_onboarding_mode",
        "type": "MULTIVARIATE"
      },
      "enabled": true,
      "feature_state_value": "preloaded_starter",
      "variant": "preloaded_starter",
      "reason": "SPLIT; weight=50.0",
      "metadata": {
        "experiment": {
          "id": 1,
          "name": "Workspace Onboarding Mode Test",
          "in_experiment": true
        }
      }
    }
  ]
}
```
- When assigned to control: `"feature_state_value": "blank_canvas"`, `"variant": "control"`, `"metadata": {"experiment": {"id": 1, "name": "...", "in_experiment": true}}`.
- When experiment is completed with `rollout_decision: "variant"`: `"feature_state_value": "preloaded_starter"`, `"variant": "preloaded_starter"`, and `metadata.experiment` is omitted (`null`).

### 4.2 SDK Events Batch (`POST <eventsApiUrl>v1/events`)
Header: `X-Environment-Key: <client_or_server_key>`

Request body:
```json
{
  "events": [
    {
      "event": "$flag_exposure",
      "feature_name": "workspace_onboarding_mode",
      "identifier": "vis_1234",
      "value": "preloaded_starter",
      "traits": null,
      "metadata": {
        "experiment_id": 1,
        "sdk_version": "12.6.0"
      },
      "timestamp": 1795872000000
    },
    {
      "event": "first_run_completed",
      "feature_name": null,
      "identifier": "vis_1234",
      "value": "1",
      "traits": null,
      "metadata": {
        "sdk_version": "12.6.0"
      },
      "timestamp": 1795872005000
    }
  ]
}
```
Response (`202 Accepted`):
```json
{
  "accepted": 2,
  "rejected": []
}
```

### 4.3 Warehouse Connections (`GET /api/v1/environments/{env_key}/warehouse-connections/`)
Response (`200 OK`):
```json
[
  {
    "id": 1,
    "warehouse_type": "flagsmith",
    "status": "connected",
    "status_detail": null,
    "name": "Flagsmith database - Production",
    "config": {"is_flagsmith_database": true},
    "created_at": "2026-11-28T00:00:00Z",
    "total_events_received": 0,
    "unique_events_count": 0,
    "last_event_received_at": null
  }
]
```

### 4.4 Experiment Metrics (`POST /api/v1/environments/{env_key}/experiment-metrics/`)
Request:
```json
{
  "name": "First Run Completed",
  "description": "Visitor executes their first valid spec run in Workspace Sandbox",
  "aggregation": "occurrence",
  "direction": "up",
  "definition": {
    "version": 1,
    "event": "first_run_completed"
  }
}
```
Guardrail Metric Request:
```json
{
  "name": "Session Reset or Error",
  "description": "Guardrail tracking workspace resets or validation/runtime errors",
  "aggregation": "occurrence",
  "direction": "down",
  "definition": {
    "version": 1,
    "event": "session_reset_or_error"
  }
}
```
Response (`201 Created`): includes `"id"` (integer), `"name"`, `"aggregation"`, `"direction"`, `"definition"`.

### 4.5 Experiment Create, Start, Refresh, Results, Complete

**Create** (`POST /api/v1/environments/{env_key}/experiments/`):
```json
{
  "feature": 10,
  "name": "Workspace Onboarding Mode Test",
  "hypothesis": "Preloaded starter spec increases first_run_completed without raising session_reset_or_error",
  "metrics": [
    {"metric": 1, "expected_direction": "increase"},
    {"metric": 2, "expected_direction": "not_increase"}
  ],
  "experiment_rollout": {
    "enabled": true,
    "rollout_percentage": 100,
    "feature_state_value": {"type": "string", "value": "blank_canvas"},
    "multivariate_feature_state_values": [
      {"multivariate_feature_option": 21, "percentage_allocation": 50}
    ]
  }
}
```

**Start** (`POST /api/v1/environments/{env_key}/experiments/{id}/start/`): returns `200 OK` with `"status": "running"`, `"started_at"`.

**Refresh Results** (`POST /api/v1/environments/{env_key}/experiments/{id}/results/refresh/`): returns `202 Accepted` (or `429` with `Retry-After` if called within 5 minutes).

**Get Results** (`GET /api/v1/environments/{env_key}/experiments/{id}/results/`):
```json
{
  "results": {
    "as_of": "2026-11-28T20:00:00Z",
    "last_error_at": null,
    "refresh_requested_at": "2026-11-28T20:00:00Z",
    "is_final": false,
    "payload": {
      "srm_p_value": 0.784,
      "metrics": [
        {
          "metric_id": 1,
          "variants": {
            "control": {"n": 400, "sum": 120.0, "sum_squares": 120.0},
            "preloaded_starter": {"n": 405, "sum": 182.0, "sum_squares": 182.0}
          },
          "inference": {
            "preloaded_starter": {
              "lift": 0.4979,
              "ci_low": 0.2286,
              "ci_high": 0.7673,
              "chance_to_win": 0.9998
            }
          },
          "conversions_timeseries": null
        },
        {
          "metric_id": 2,
          "variants": {
            "control": {"n": 400, "sum": 32.0, "sum_squares": 32.0},
            "preloaded_starter": {"n": 405, "sum": 31.0, "sum_squares": 31.0}
          },
          "inference": {
            "preloaded_starter": {
              "lift": -0.0432,
              "ci_low": -0.491,
              "ci_high": 0.404,
              "chance_to_win": 0.575
            }
          },
          "conversions_timeseries": null
        }
      ],
      "exposures_timeseries": {
        "granularity": "hour",
        "points": []
      }
    }
  }
}
```
Note: `inference[variant_key]` is `null` whenever `n < 50` or (for `occurrence`) `sum < 5` or `control.mean <= 0`.

**Complete** (`POST /api/v1/environments/{env_key}/experiments/{id}/complete/`):
```json
{
  "rollout_decision": "variant",
  "rollout_variant": 21
}
```
(`rollout_decision` is `"variant"` with `rollout_variant` ID, `"control"`, or `"disable"` without `rollout_variant`.)

---

## 5. Module Interface Contracts

### 5.1 `app/` (`web-app`)
- **Stack**: Vite + React + TypeScript + `@flagsmith/flagsmith@^12.6.0`.
- **Required Scripts (`app/package.json`)**: `dev`, `build`, `preview`, `test` (or `typecheck` + component tests).
- **Flagsmith Integration Rules**:
  - Initialize `flagsmith` in `FlagsmithProvider` with:
    - `environmentID`: `import.meta.env.VITE_FLAGSMITH_ENV_KEY`
    - `api`: `import.meta.env.VITE_FLAGSMITH_API_URL` (optional; defaults to Flagsmith Edge)
    - `enableEvents: true`
    - `eventProcessorConfig: import.meta.env.VITE_FLAGSMITH_EVENTS_URL ? { eventsApiUrl: import.meta.env.VITE_FLAGSMITH_EVENTS_URL } : undefined`
    - `identity`: persistent `localStorage` ID (`statguard_visitor_id`)
    - `defaultFlags`: `{ workspace_onboarding_mode: { enabled: true, value: 'blank_canvas' } }`
  - Call `useExperiment('workspace_onboarding_mode')` inside the workspace component that renders the onboarding UI (never evaluate early in an unrelated wrapper).
  - Fire `flagsmith.trackEvent('first_run_completed')` once per session upon first valid spec execution, and immediately call `await flagsmith.flushEvents()`.
  - Fire `flagsmith.trackEvent('session_reset_or_error')` when the user resets the workspace or triggers a schema/runtime execution error, and call `await flagsmith.flushEvents()`.
  - Flush on `beforeunload` / `pagehide`.
  - Render an unobtrusive verification footer (`data-testid="flagsmith-status-footer"`) showing: `Flag: workspace_onboarding_mode`, `Value`, `Variant`, `Source` (`SERVER`/`CACHE`/`DEFAULT_FLAGS`), and `Visitor ID`, plus a clearly labeled identity-switcher/new-visitor button for live demos.
- **Clean Dead-Code Removal Contract (Standardized Janitor Markers)**:
  - All flag-dependent code in `app/` MUST use the exact markers below so `agent/` Dead-Code Janitor can deterministically retire `workspace_onboarding_mode` for any winning variant (`preloaded_starter` or `blank_canvas`), leaving zero `workspace_onboarding_mode` matches (`rg workspace_onboarding_mode app/` == 0 hits) and passing `npm run build && npm test`:
    1. **Inline variant selection blocks**:
       ```tsx
       // @statguard-flag-select-start: workspace_onboarding_mode
       // @statguard-flag-variant: active
       const experimentFlag = useExperiment('workspace_onboarding_mode');
       // @statguard-flag-variant-end
       // @statguard-flag-variant: preloaded_starter
       // ...JSX/logic rendered when preloaded_starter is active or shipped...
       // @statguard-flag-variant-end
       // @statguard-flag-variant: blank_canvas
       // ...JSX/logic rendered when blank_canvas is active or shipped...
       // @statguard-flag-variant-end
       // @statguard-flag-select-end: workspace_onboarding_mode
       ```
       - When retiring the flag in favor of `<winner>` (`preloaded_starter` or `blank_canvas`), the Janitor deletes every `// @statguard-flag-variant: active` block and every losing `// @statguard-flag-variant: <loser>` block, unwraps the winning `// @statguard-flag-variant: <winner>` body verbatim (keeping code valid TypeScript/JSX), and removes the enclosing `select-start` / `select-end` marker lines.
       - Any `flagsmith` experiment-specific imports or `defaultFlags` config in `app/` tied only to `workspace_onboarding_mode` MUST either live inside an `// @statguard-flag-variant: active` block or be cleanly removed when zero flags remain.
    2. **Variant-only component files**:
       - Line 1 MUST be `// @statguard-flag-only-for: <variant_key>` (e.g., `// @statguard-flag-only-for: blank_canvas` or `// @statguard-flag-only-for: preloaded_starter`).
       - Janitor deletes files belonging to the losing variant and strips the marker comment from the winning variant's file.
    3. **Experiment-only test files**:
       - Line 1 MUST be `// @statguard-flag-only-during-experiment: workspace_onboarding_mode`.
       - Janitor deletes experiment-only test files (while core app tests without that marker remain and continue to pass `npm run build && npm test`).

### 5.2 `sandbox/` & `scripts/setup/` (`sandbox`)
- **Local Flagsmith Sandbox Server (`sandbox/`)**:
  - CLI entrypoint: `python -m sandbox.server --host 127.0.0.1 --port 8000` (with `--state-dir` optional; defaults to ephemeral in-memory or `sandbox/.state/`).
  - Pre-seeded on startup with:
    - Organisation (`id: 1`, `"StatGuard Org"`), Project (`id: 1`, `"Workspace Sandbox"`), Environment (`api_key: "fs_sandbox_client_key"`, `server_key: "ser.fs_sandbox_server_key"`), WarehouseConnection (`warehouse_type: "flagsmith"`, `status: "connected"`).
    - Optional `--preseed-experiment` flag (or auto-seeded via `scripts/setup/provision_flagsmith.py`) so raw CLI/API provisioning tests work from scratch AND pre-seeded E2E tests work in 1 command.
  - **Admin API Endpoints** (accepting `Authorization: Api-Key ...` or `Bearer ...`):
    - `GET /api/v1/auth/users/me/`
    - `GET /api/v1/organisations/`
    - `GET /api/v1/projects/`, `GET /api/v1/projects/{id}/`
    - `GET/POST /api/v1/projects/{id}/features/`, `GET/PATCH/DELETE /api/v1/projects/{id}/features/{fid}/`
    - `POST/PATCH/DELETE /api/v1/projects/{id}/features/{fid}/mv-options/`
    - `GET /api/v1/environments/?project={id}`, `GET /api/v1/environments/{env_key}/`, `GET /api/v1/environments/{env_key}/document/`
    - `GET /api/v1/environments/{env_key}/warehouse-connections/`
    - `GET/POST /api/v1/environments/{env_key}/experiment-metrics/`
    - `GET/POST /api/v1/environments/{env_key}/experiments/`, `GET/PATCH /api/v1/environments/{env_key}/experiments/{id}/`
    - `POST /api/v1/environments/{env_key}/experiments/{id}/start/`, `.../pause/`, `.../complete/`
    - `POST /api/v1/environments/{env_key}/experiments/{id}/results/refresh/`, `GET .../results/`
    - `POST /api/v1/environments/{env_key}/experiments/{id}/exposures/refresh/`, `GET .../exposures/`
  - **SDK & Events Endpoints** (accepting `X-Environment-Key`):
    - `GET /api/v1/flags/`
    - `GET/POST /api/v1/identities/` (deterministic SHA-256 percentage hashing by `(feature_id_or_name, identifier)` so repeated calls for the same ID always return the exact same variant!)
    - `POST /api/v1/events` and `POST /v1/events` (ingests `$flag_exposure` + custom events, deduplicates first exposure per `(feature_name, identifier)` and quarantines multi-variant identities, counts post-exposure conversions).
  - **Exact Stats Engine (`sandbox/stats.py`)**:
    - Implements Flagsmith's `VariantStats`, `compare_to_control`, `srm_p_value`, `RESULTS_MIN_IDENTITIES_PER_VARIANT = 50`, `RESULTS_MIN_CONVERSIONS_PER_VARIANT = 5`, `SRM_MIN_TOTAL_IDENTITIES = 100`.
  - **Sandbox Control Endpoints**:
    - `GET /health` -> `200 {"status": "ok"}`
    - `POST /_sandbox/reset` -> clears events and resets experiment state (optionally re-seeding).
    - `POST /_sandbox/seed-scenario` -> accepts `{"scenario": "aa"|"mirage"|"guardrail"|"converged"|"collecting"}` for instant deterministic state verification in tests alongside live SDK event ingestion.
- **Setup Scripts (`scripts/setup/`)**:
  - `scripts/setup/setup.sh`: verifies/installs Flagsmith CLI `v2.0.0`, `skills-ref==0.1.1`, installs workspace dependencies, initializes `.env` safely from `.env.example`.
  - `scripts/setup/provision_flagsmith.py`: resolves `project` ID automatically from `FLAGSMITH_ENVIRONMENT_KEY` (`GET /api/v1/environments/{env_key}/`), checks warehouse connection (`GET /api/v1/environments/{env_key}/warehouse-connections/`), idempotently provisions `workspace_onboarding_mode` (`--value blank_canvas --enabled`) + `preloaded_starter` variant (`--key preloaded_starter --weight 0`), `first_run_completed` (`direction: "up"`), `session_reset_or_error` (`direction: "down"`), and the 50/50 experiment, and starts it (`--mode sandbox|cloud`). Never prints `FLAGSMITH_API_KEY` or raw secrets; exits cleanly with explicit remediation message if Cloud Admin token (`FLAGSMITH_API_KEY` or `flagsmith login`) is missing.

### 5.3 `scripts/traffic/` (`traffic-sim`)
- **Stack**: Node.js 20 (`@flagsmith/nodejs@^9.5.0`, ESM `simulate.mjs` + `package.json`).
- **CLI Contract**:
  ```bash
  node scripts/traffic/simulate.mjs \
    --mode <aa|mirage|guardrail|converged|smoke> \
    --count <int> \
    --seed <int> \
    [--api-url <url>] \
    [--events-url <url>] \
    [--env-key <key>] \
    [--json]
  ```
- **Required Behavior**:
  - Initializes `new Flagsmith({ environmentKey, apiUrl, enableEvents: true, eventProcessorConfig: { eventsApiUrl, flushInterval: 0, maxBuffer: 50 } })`.
  - Generates deterministic unique visitor IDs (`sim_<mode>_<seed>_<idx>`).
  - Calls `await flagsmith.getExperimentFlag('workspace_onboarding_mode', id)` for each simulated user.
  - Fires `flagsmith.trackEvent('first_run_completed', { identifier: id })` and/or `flagsmith.trackEvent('session_reset_or_error', { identifier: id })` according to mode rates:
    - `aa`: identical conversion (`~30%`) and guardrail (`~8%`) probabilities across control and treatment.
    - `mirage`: `502` visitors (`control` ~`30.4%`, `preloaded_starter` ~`34.9%`, guardrail ~`8%` equal) reproducing the 84%-win-probability / CI-crosses-zero trap.
    - `guardrail`: `800` visitors where `first_run_completed` lifts strongly (`30% -> 46%`) **and** `session_reset_or_error` regresses sharply (`8% -> 22%`).
    - `converged`: `800` visitors where `first_run_completed` lifts cleanly (`30% -> 46%`) while `session_reset_or_error` stays flat/lower (`8% -> 7.5%`).
    - `smoke`: `20` visitors validating exposure & both event metrics round-trip.
  - Always executes `await flagsmith.flushEvents()` and `await flagsmith.close()` inside a `try/finally` block before exit.
  - Prints a JSON summary to stdout (`total_sessions`, `variant_counts`, `conversions`, `guardrail_events`, `mode`, `seed`).

### 5.4 `agent/` (`statguard-agent`)
- **Stack**: Python `>= 3.11` package `statguard_agent` (`agent/pyproject.toml`).
- **CLI Contract (`python -m statguard_agent` or `statguard`)**:
  - `statguard evaluate --experiment-id <id> [--env-key <key>] [--no-refresh] [--json]`
    - Exit codes: `0` when verdict is `SHIP_READY`; `2` when blocked (`BLOCKED_COLLECTING_DATA`, `BLOCKED_INCONCLUSIVE`, `BLOCKED_GUARDRAIL`, `BLOCKED_SRM`); `1` on API/configuration error.
    - JSON output contract:
      ```json
      {
        "experiment_id": 1,
        "feature_name": "workspace_onboarding_mode",
        "verdict": "BLOCKED_INCONCLUSIVE",
        "srm_p_value": 0.72,
        "winning_variant": "preloaded_starter",
        "winning_variant_id": 21,
        "goal_metrics": [
          {
            "metric_id": 1,
            "name": "first_run_completed",
            "control_n": 247,
            "control_rate": 0.3036,
            "variant_n": 255,
            "variant_rate": 0.349,
            "lift": 0.1494,
            "ci_low": -0.141,
            "ci_high": 0.44,
            "chance_to_win": 0.842,
            "additional_sessions_needed_per_arm": 520
          }
        ],
        "guardrail_metrics": [...],
        "reasons": ["95% credible interval [-14.1%, +44.0%] crosses zero despite 84.2% win probability"]
      }
      ```
  - `statguard ship --experiment-id <id> --repo-root <path> [--env-key <key>] [--no-refresh] [--skip-pr] [--dry-run] [--json]`
    - Runs `evaluate`. Refuses immediately (exit code `2`) if verdict is not `SHIP_READY`.
    - Prints full statistical scorecard + planned code removal diff preview.
    - Prompts interactively on terminal: `Type APPROVE to ship winner and clean up flag: `. Aborts with exit code `3` if input != `"APPROVE"` or stdin is not approved.
    - On `APPROVE`:
      1. Completes experiment (`POST .../experiments/{id}/complete/` via `flagsmith api` or Management API client).
      2. Archives feature (`flagsmith feature update workspace_onboarding_mode --archive`).
      3. Runs Dead-Code Janitor on `app/` using the standardized Section 5.1 markers (`// @statguard-flag-select-start: workspace_onboarding_mode`, `// @statguard-flag-variant: active|<variant_key>`, `// @statguard-flag-variant-end`, `// @statguard-flag-select-end: workspace_onboarding_mode`, line-1 `// @statguard-flag-only-for: <variant_key>`, and line-1 `// @statguard-flag-only-during-experiment: workspace_onboarding_mode`) to remove `active` + losing branch/files, verify `rg workspace_onboarding_mode app/` returns 0 hits, and run `npm run build && npm test` inside `app/`.
      4. Creates git branch `chore/retire-workspace-onboarding-mode`, commits cleanup, and opens PR via `gh pr create` (skipped only when `--skip-pr` or `--dry-run` is explicitly passed).
  - `statguard scan-dead-code --flag <name> --path <dir> [--json]`

### 5.5 `.claude/skills/flagsmith-statguard-ship/` + `README.md` (`skill-docs`)
- **Skill Folder Structure**:
  - `.claude/skills/flagsmith-statguard-ship/SKILL.md`
  - `.claude/skills/flagsmith-statguard-ship/scripts/` (`check_experiment.sh`, `evaluate_gate.sh`, `ship_and_clean.sh`)
  - `.claude/skills/flagsmith-statguard-ship/references/` (`api-contracts.md`, `decision-rules.md`)
- **Strict `skills-ref==0.1.1` Compliance**:
  - Byte 0 of `SKILL.md` MUST be `---`.
  - Allowed frontmatter keys ONLY: `name`, `description`, `license`, `allowed-tools`, `metadata`, `compatibility`.
  - `name` MUST be `flagsmith-statguard-ship`.
  - `description` non-empty, `<= 1024` characters.
  - Markdown body `< 300` lines and `< 5,000` tokens.
  - `skills-ref validate .claude/skills/flagsmith-statguard-ship` MUST exit `0`.
- **Token-Efficiency Requirement (Track 04)**:
  - Helper scripts use `flagsmith api ... --jq '...'` and `statguard evaluate --json` to extract minimal decision payloads instead of dumping raw unprojected responses into agent context.
  - `README.md` must include zero-assumption setup instructions, env var table, Cloud + Sandbox quickstart, Track 01 experiment metrics table, and measured Track 04 token counts.

### 5.6 `tests/` + `proof/` (`verifier`)
- **Automated Verification Suite (`tests/`)**:
  - Contract & unit tests for `sandbox/` (exact Bayesian math parity with Flagsmith `stats.py`, deterministic identity bucketing, event deduplication/quarantine).
  - End-to-end integration tests running `sandbox/` + `scripts/setup/provision_flagsmith.py` + `scripts/traffic/simulate.mjs` + `agent/` across all 4 required statistical gates (`aa`, `mirage`, `guardrail`, `converged`), plus `app/` build/render verification (both variants + offline fallback) and Janitor cleanup verification on a temporary git worktree/copy (so `main` stays clean).
  - `skills-ref validate` execution check and git secret-leak scan (`git log -p`).
- **Proof Directory (`proof/`) & Secret-Redaction Contract**:
  - Stores reproducible non-secret verification outputs (JSON snapshots, sanitized terminal logs, screenshots, token usage report, security audit report) mapped 1-to-1 to Section 7 of [IMPLEMENTATION_PLAN.md](../IMPLEMENTATION_PLAN.md).
  - Every script writing to `proof/` MUST pass text output through a redaction filter stripping `FLAGSMITH_API_KEY`, `ser.*`, `Authorization` header values, and live Cloud keys, and `tests/` MUST assert zero secret matches in `proof/**`, `README.md`, and `git log -p`.
