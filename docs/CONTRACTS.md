# StatGuard + Workspace Sandbox — Engineering Contracts

This document is the single source of truth for directory ownership, identifiers, Flagsmith JSON schemas, dual-mode routing, and module interfaces. Builders MUST NOT modify files outside their owned directories or alter shared contracts without coordinator/architect sign-off.

---

## 1. Non-Overlapping Directory Ownership

| Agent Role | Owned Paths (Exclusive Write Access) | Read-Only Dependencies |
| :--- | :--- | :--- |
| `architect` | `.gitignore`, `.env.example`, `IMPLEMENTATION_PLAN.md`, `docs/CONTRACTS.md` | Strategy doc |
| `sandbox` | `sandbox/**`, `scripts/setup/**`, `deploy/**` | `docs/CONTRACTS.md` |
| `web-app` | `app/**` | `docs/CONTRACTS.md` |
| `traffic-sim` | `scripts/traffic/**` | `docs/CONTRACTS.md` |
| `statguard-agent` | `agent/**` | `docs/CONTRACTS.md`, `app/**` (ONLY during Janitor execution/test on isolated temp/branch copies, never during agent build) |
| `skill-docs` | `.claude/skills/flagsmith-statguard-ship/**`, `README.md`, `docs/DEMO_SCRIPT.md` | `docs/CONTRACTS.md`, `agent/**` CLI interface, `scripts/setup/**` |
| `verifier` | `tests/**`, `proof/**`, `.github/**` | All modules (read + execute; reports defects to owners, does not rewrite feature source files) |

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

## 3. Tri-Mode Environment & URL Contract (`cloud` | `oss` | `sandbox`)

Every component supports `STATGUARD_MODE=cloud` (Flagsmith Cloud), `STATGUARD_MODE=oss` (Self-Hosted OSS Flagsmith via `deploy/docker-compose.oss.yml`), and `STATGUARD_MODE=sandbox` (offline deterministic CI test double) via environment variables only — zero hardcoded mode branches in business logic.

- **Env File Precedence**:
  - `.env` (gitignored): holds **Live Flagsmith Cloud** (or custom OSS) credentials (`STATGUARD_MODE=cloud|oss`, `VITE_FLAGSMITH_ENV_KEY`, `FLAGSMITH_ENVIRONMENT_KEY`, `FLAGSMITH_API_KEY`). Checked **before** `.env.sandbox` fallback whenever `STATGUARD_MODE` is not explicitly set in the shell.
  - `.env.oss` (gitignored via `.env.*`): holds **Self-Hosted OSS Flagsmith** Compose credentials (`STATGUARD_MODE=oss`, `FLAGSMITH_AUTH_SCHEME=api-key`, `http://127.0.0.1:8000/...`), generated automatically by `scripts/setup/setup_oss.sh`.
  - `.env.sandbox` (gitignored via `.env.*`): holds **isolated Local Flagsmith Sandbox** credentials (`STATGUARD_MODE=sandbox`, `http://127.0.0.1:8000/...`, `FLAGSMITH_API_KEY_127_0_0_1_8000`) so local/CI tests and negative proof runs never mix with or overwrite Cloud credentials.

| Variable | Cloud Value | OSS Compose Value | Sandbox Value | Consumer |
| :--- | :--- | :--- | :--- | :--- |
| `STATGUARD_MODE` | `cloud` | `oss` | `sandbox` | All |
| `FLAGSMITH_AUTH_SCHEME` | `auto` (`Api-Key` / `Bearer`) | `auto` / `api-key` (supports non-dotted OSS `Api-Key`) | `auto` | `agent/`, `scripts/setup/`, `.claude/skills/` |
| `STATGUARD_ALLOW_PROD` | `false` (explicit `--allow-prod` or `true` required for `prod`/`production`/`live` envs) | `false` | `false` | `agent/`, `.claude/skills/` |
| `VITE_FLAGSMITH_ENV_KEY` / `FLAGSMITH_CLIENT_KEY` / `FLAGSMITH_ENVIRONMENT_KEY` | `<cloud_client_key>` | `<oss_client_key>` | `<sandbox_client_key>` | `app/`, `scripts/traffic/`, `scripts/setup/`, `agent/` |
| `VITE_FLAGSMITH_FLAG_NAME` | `workspace_onboarding_mode` | `workspace_onboarding_mode` | `workspace_onboarding_mode` | `app/`, `scripts/traffic/` |
| `VITE_FLAGSMITH_API_URL` / `FLAGSMITH_API_URL` | `https://edge.api.flagsmith.com/api/v1/` | `http://127.0.0.1:8000/api/v1/` | `http://127.0.0.1:8000/api/v1/` | SDKs (`app/`, `scripts/traffic/`) |
| `VITE_FLAGSMITH_EVENTS_URL` / `FLAGSMITH_EVENTS_URL` | `https://events.api.flagsmith.com/` | `http://127.0.0.1:8000/api/` | `http://127.0.0.1:8000/api/` | SDKs (`eventsApiUrl`) — SDK appends `v1/events` |
| `FLAGSMITH_ADMIN_API_URL` | `https://api.flagsmith.com` | `http://127.0.0.1:8000` | `http://127.0.0.1:8000` | `agent/`, `scripts/setup/`, Flagsmith CLI (`--api-url` / `FLAGSMITH_API_URL` without `/api/v1`) |
| `FLAGSMITH_API_KEY` | `<org_api_token>` | `<oss_master_api_key>` | (unused by CLI on non-default host) | `agent/`, `scripts/setup/`, CLI (`Authorization: Api-Key <token>`) |
| `FLAGSMITH_API_KEY_127_0_0_1_8000` | N/A | `<oss_master_api_key>` | `fs_sandbox_admin_token` | Flagsmith CLI v2+ when pointing at `http://127.0.0.1:8000` |
| `FLAGSMITH_API_KEY_localhost_8000` | N/A | `<oss_master_api_key>` | `fs_sandbox_admin_token` | Flagsmith CLI v2+ when pointing at `http://localhost:8000` |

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
    - `defaultFlags`: `{ [ACTIVE_FLAG_NAME]: { enabled: true, value: 'blank_canvas' } }` (where `ACTIVE_FLAG_NAME = import.meta.env.VITE_FLAGSMITH_FLAG_NAME?.trim() || 'workspace_onboarding_mode'`)
  - Call `useExperiment(flagName)` inside `ActiveExperimentExposure` only when live mode is active (no preview override), and use `useFlags` in `OnboardingWorkspace` without recreating `FlagsmithProvider` `options` on `rotateVisitorId()`.
  - Support real HTTP contract probing (`executeLiveHttpProbe` via `fetch()` + `performance.now()`) alongside deterministic offline schema checks (`runSchemaDryRun` labeled `"Schema Dry-Run"`).
  - Fire `flagsmith.trackEvent('first_run_completed')` once per session upon first valid spec execution, and immediately call `await flagsmith.flushEvents()`.
  - Fire `flagsmith.trackEvent('session_reset_or_error')` (deduped per distinct failure signature) when the user resets the workspace or triggers a schema/runtime execution error, and call `await flagsmith.flushEvents()`.
  - Flush on `beforeunload` / `pagehide`.
  - Render both:
    - Collapsible **Live Flagsmith Telemetry HUD** (`app/src/components/TelemetryHUD.tsx`, `data-testid="flagsmith-telemetry-hud"`) displaying connection badge (`Cloud edge.api.flagsmith.com` / `OSS Flagsmith` / `Fallback Default`), Flag key, Variation, Evaluation Source, active `visitorId`, chronological event stream (`Pending` / `Flushed` / `Preview Only` via `createObservedFetch`), and non-tracking 1-click `?variant=` preview controls (`PREVIEW OVERRIDE (non-tracking)`).
    - Verification footer (`data-testid="flagsmith-status-footer"`) showing: `Flag: workspace_onboarding_mode`, `Value`, `Variant`, `Source` (`SERVER`/`CACHE`/`DEFAULT_FLAGS`), Target, `Visitor ID`, and **New Visitor ID** rotation button.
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

### 5.2 `deploy/`, `sandbox/` & `scripts/setup/`
- **Self-Hosted OSS Flagsmith Compose (`deploy/docker-compose.oss.yml`)**:
  - Pins `flagsmith/flagsmith:2.295.2` + `postgres:15-alpine` with healthchecks (`pg_isready`, `flagsmith healthcheck http`), `EXPERIMENTATION_ENABLED="true"`, `USE_POSTGRES_FOR_ANALYTICS="true"`, `TASK_RUN_METHOD=TASK_PROCESSOR`, and clean port `${FLAGSMITH_OSS_PORT:-8000}:8000` (zero committed credentials).
  - `scripts/setup/setup_oss.sh`: 1-command bootstrap writing gitignored `.env.oss`, bringing up Compose, registering/logging in admin user, creating Org/Project/Env + Flagsmith Postgres Warehouse (`config: {"source": "flagsmith_database"}`) + Master API key, and calling `provision_flagsmith.py --mode oss`.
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
  - `scripts/setup/setup_oss.sh`: 1-command self-hosted OSS Flagsmith bootstrap & experiment seeder (`deploy/docker-compose.oss.yml` -> `.env.oss` -> `provision_flagsmith.py --mode oss`).
  - `scripts/setup/provision_flagsmith.py`: supports `--mode cloud|oss|sandbox` (`.env` takes precedence over `.env.sandbox` fallback when `--mode` is omitted), handles `FLAGSMITH_AUTH_SCHEME` (`auto|api-key|bearer`) including non-dotted OSS `Api-Key` headers, resolves `project` ID automatically from `FLAGSMITH_ENVIRONMENT_KEY`, checks/creates warehouse connection (`postgres` `flagsmith_database` in `oss`), idempotently provisions `workspace_onboarding_mode` (`--value blank_canvas --enabled`) + `preloaded_starter` variant (`--key preloaded_starter --weight 0`), `first_run_completed` (`direction: "up"`), `session_reset_or_error` (`direction: "down"`), and starts the 50/50 experiment. Never prints `FLAGSMITH_API_KEY` or raw secrets.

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
  - Calls `await flagsmith.getExperimentFlag(flagName, id)` (respecting `VITE_FLAGSMITH_FLAG_NAME`) for each simulated user.
  - Fires `flagsmith.trackEvent('first_run_completed', { identifier: id })` and/or `flagsmith.trackEvent('session_reset_or_error', { identifier: id })` according to mode rates:
    - `aa`: identical conversion (`~30%`) and guardrail (`~8%`) probabilities across control and treatment.
    - `mirage`: `502` visitors (`control` `259` @ `31.27%`, `preloaded_starter` `243` @ `34.98%`, guardrail `8.88%` vs `5.35%`) reproducing the `79.7%`-win-probability / `[-16.1%, +39.7%]` CI-crosses-zero trap (`1141` additional sessions/arm).
    - `guardrail`: `800` visitors where `first_run_completed` lifts strongly (`30.2% -> 44.1%`) **and** `session_reset_or_error` regresses sharply (`9.0% -> 21.5%`).
    - `converged`: `800` visitors where `first_run_completed` lifts cleanly (`30.1% -> 46.7%`) while `session_reset_or_error` stays flat/lower (`9.2% -> 7.2%`).
    - `smoke`: `20` visitors validating exposure & both event metrics round-trip.
  - Always executes `await flagsmith.flushEvents()` and `await flagsmith.close()` inside a `try/finally` block before exit.
  - Prints a JSON summary to stdout (`total_sessions`, `variant_counts`, `conversions`, `guardrail_events`, `mode`, `seed`).

### 5.4 `agent/` (`statguard-agent`)
- **Stack**: Python `>= 3.11` package `statguard_agent` (`agent/pyproject.toml`).
- **Core Modules**:
  - `stats.py`: canonical `1/(n-1)` sample variance, Welch/delta-method 95% credible intervals (`crosses_zero`), SRM chi-squared (`erfc` + series + Wilson-Hilferty), `estimate_additional_sessions_per_arm`, and **OSS `inference: null` local fallback** (`inference_source: "local_oss_fallback"` vs `"flagsmith_warehouse"`).
  - `security.py`: `fence_untrusted_text` (strips control/`Cf`/BiDi/Unicode tags, wraps Flagsmith metadata in `<untrusted_flagsmith_data>` boundaries), HMAC challenge-response approval ledger (`.statguard/pending_approvals.json`), pre-write Flagsmith JSON snapshot + 1-line `flagsmith` CLI rollback command (`.statguard/snapshots/<exp>-<ts>.json`), and `PROD_PATTERN` (`prod|production|live`) opt-in guard (`--allow-prod` / `STATGUARD_ALLOW_PROD`).
- **CLI Contract (`python -m statguard_agent` or `statguard`)**:
  - `statguard [--mode cloud|oss|sandbox] evaluate --experiment-id <id> [--env-key <key>] [--repo-root <path>] [--no-refresh] [--json]`
    - Exit codes: `0` when verdict is `SHIP_READY`; `2` when blocked (`BLOCKED_COLLECTING_DATA`, `BLOCKED_INCONCLUSIVE`, `BLOCKED_GUARDRAIL`, `BLOCKED_SRM`); `1` on API/configuration error.
    - JSON output contract:
      ```json
      {
        "experiment_id": 1,
        "feature_name": "workspace_onboarding_mode",
        "verdict": "BLOCKED_INCONCLUSIVE",
        "srm_p_value": 0.475156,
        "winning_variant": "preloaded_starter",
        "winning_variant_id": 1,
        "inference_source": "flagsmith_warehouse",
        "goal_metrics": [
          {
            "metric_id": 1,
            "name": "first_run_completed",
            "control_n": 259,
            "control_rate": 0.312741,
            "variant_n": 243,
            "variant_rate": 0.349794,
            "lift": 0.118478,
            "ci_low": -0.160529,
            "ci_high": 0.397485,
            "crosses_zero": true,
            "chance_to_win": 0.797375,
            "additional_sessions_needed_per_arm": 1141,
            "inference_source": "flagsmith_warehouse"
          }
        ],
        "guardrail_metrics": [...],
        "reasons": ["95% credible interval [-16.1%, +39.7%] for 'first_run_completed' fails superiority check (<= 0 or win prob 79.7% < 95%); ~1141 additional sessions/arm needed"]
      }
      ```
  - `statguard [--mode cloud|oss|sandbox] doctor [--experiment-id <id>] [--env-key <key>] [--repo-root <path>] [--json]`
    - Runs 7 preflight checks (`multivariate_options`, `control_baseline_weight`, `goal_and_guardrail_metrics`, `inference_or_raw_stats`, `client_sdk_flags`, `gojq_cli_compatibility`, `warehouse_status`) with actionable fixes (`exit 0` healthy/warn, `exit 2` critical fail).
  - `statguard confirm <challenge_id> [--repo-root <path>] [--json]`
    - Interactive TTY-enforced `APPROVE` verifier consuming/confirming an HMAC-signed challenge issued by `statguard_evaluate_gate` / `statguard_promote_winner` (`exit 3` if declined).
  - `statguard [--mode cloud|oss|sandbox] ship --experiment-id <id> --repo-root <path> [--app-dir <path>] [--env-key <key>] [--no-refresh] [--skip-pr] [--dry-run] [--allow-prod] [--json]`
    - Runs `evaluate`. Refuses immediately (exit code `2`) if verdict is not `SHIP_READY`.
    - Enforces `PROD_PATTERN` unless `--allow-prod` or `STATGUARD_ALLOW_PROD=true` is set.
    - Prints full statistical scorecard + planned code removal diff preview.
    - Prompts interactively on terminal: `Type APPROVE to ship winner and clean up flag: `. Aborts with exit code `3` if input != `"APPROVE"` or stdin is not approved.
    - On `APPROVE`:
      1. Saves pre-write Flagsmith JSON snapshot under `.statguard/snapshots/` and emits a 1-line `flagsmith` CLI rollback command.
      2. Completes experiment (`POST .../experiments/{id}/complete/` via `flagsmith api` or Management API client).
      3. Archives feature (`flagsmith feature update workspace_onboarding_mode --archive` + readback / PATCH fallback).
      4. Runs Dead-Code Janitor on `--app-dir` (default `<repo-root>/app`, dynamically resolving relative path) using the standardized Section 5.1 markers to remove `active` + losing branch/files, verify `rg workspace_onboarding_mode <app_dir>` returns 0 hits, and run `npm run build && npm test`.
      5. Creates git branch `chore/retire-workspace-onboarding-mode`, commits cleanup, and opens PR via `gh pr create` (skipped only when `--skip-pr` or `--dry-run` is explicitly passed).
  - `statguard scan-dead-code --flag <name> --path <dir> [--json]`
- **MCP Server (`statguard-mcp`, JSON-RPC 2.0 stdio)**:
  - Exposes 5 hardened tools: `statguard_inspect_experiment`, `statguard_evaluate_gate` (issues HMAC `challenge_id` when `READY_FOR_APPROVAL`), `statguard_promote_winner` (requires live `SHIP_READY` + human-confirmed `challenge_id` + `allow_prod` on prod + pre-write snapshot), `statguard_cleanup_flag_debt` (uses real `EvaluationReport`; `apply=true` requires `completed` + `is_archived` + confirmed `challenge_id`), and `statguard_doctor`.

### 5.5 `.claude/skills/flagsmith-statguard-ship/` + `README.md` (`skill-docs`)
- **Skill Folder Structure**:
  - `.claude/skills/flagsmith-statguard-ship/SKILL.md` (`v2.1.0`)
  - `.claude/skills/flagsmith-statguard-ship/scripts/` (`_env.sh`, `_statguard_lib.py`, `doctor.sh`, `check_experiment.sh`, `evaluate_gate.sh`, `ship_and_clean.sh`)
  - `.claude/skills/flagsmith-statguard-ship/references/` (`api-contracts.md`, `decision-rules.md`)
- **Strict `skills-ref==0.1.1` Compliance**:
  - Byte 0 of `SKILL.md` MUST be `---`.
  - Allowed frontmatter keys ONLY: `name`, `description`, `license`, `allowed-tools`, `metadata`, `compatibility`.
  - `name` MUST be `flagsmith-statguard-ship`.
  - `description` non-empty, `<= 1024` characters.
  - Markdown body `< 300` lines and `< 5,000` tokens.
  - `skills-ref validate .claude/skills/flagsmith-statguard-ship` MUST exit `0`.
- **Token-Efficiency & CLI v2.0.0 Safety Requirements (Track 04)**:
  - All `--jq` filters handle both paginated `{"results": [...]}` and bare JSON array `[...]` payloads via `(if type == "object" then (.results // []) else . end)` (preventing `gojq` crashes).
  - `ship_and_clean.sh` isolates CLI stderr from JSON stdout, verifies `is_archived == true` via readback, writes `.statguard/snapshots/` pre-write backups + 1-line rollback command, enforces `--allow-prod` / `STATGUARD_ALLOW_PROD`, supports OSS `inference: null` local fallback, and emits `"cleanup_mode": "manual_diff_only"` (`branch: null, pr_url: null`) in standalone mode without `statguard_agent`.
  - `README.md` must include zero-assumption setup instructions, env var table, Cloud + OSS Compose + Sandbox quickstarts, Track 01/02/03/04 coverage, challenge-response MCP/CLI flow, and measured Track 04 token counts.

### 5.6 `tests/` + `proof/` (`verifier`)
- **Automated Verification Suite (`tests/`)**:
  - Contract & unit tests for `sandbox/` (exact Bayesian math parity with Flagsmith `stats.py`, deterministic identity bucketing, event deduplication/quarantine).
  - End-to-end integration tests running `sandbox/` + `scripts/setup/provision_flagsmith.py` + `scripts/traffic/simulate.mjs` + `agent/` across all 4 required statistical gates (`aa`, `mirage`, `guardrail`, `converged`), plus `app/` build/render verification (both variants + offline fallback) and Janitor cleanup verification on a temporary git worktree/copy (so `main` stays clean).
  - `skills-ref validate` execution check and git secret-leak scan (`git log -p`).
- **Proof Directory (`proof/`) & Secret-Redaction Contract**:
  - Stores reproducible non-secret verification outputs (JSON snapshots, sanitized terminal logs, screenshots, token usage report, security audit report) mapped 1-to-1 to Section 7 of [IMPLEMENTATION_PLAN.md](../IMPLEMENTATION_PLAN.md).
  - Every script writing to `proof/` MUST pass text output through a redaction filter stripping `FLAGSMITH_API_KEY`, `ser.*`, `Authorization` header values, and live Cloud keys, and `tests/` MUST assert zero secret matches in `proof/**`, `README.md`, and `git log -p`.
