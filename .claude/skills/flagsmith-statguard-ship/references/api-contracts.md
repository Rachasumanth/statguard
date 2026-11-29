# Flagsmith API, CLI v2+ & Script Reference (On-Demand)

## 1. Portability & Dual-Mode Defaults

The skill runs standalone using only `flagsmith` CLI v2+, `jq`, and Python 3.11+ stdlib (`app/` and `statguard` CLI are optional):
- **Default mode**: `cloud` (`https://api.flagsmith.com`) unless `STATGUARD_MODE=sandbox` or `.env.sandbox` is present without `.env`.
- **Optional `--app-dir PATH`**: Defaults to `<repo-root>/app` if present; if absent, `ship_and_clean.sh` completes the Flagsmith experiment, archives the flag, and cleanly skips app cleanup (`cleanup_status: "skipped_no_app_dir"`).

| Variable | Cloud (`--mode cloud`) | Sandbox (`--mode sandbox`) | Notes |
| :--- | :--- | :--- | :--- |
| `FLAGSMITH_ADMIN_API_URL` | `https://api.flagsmith.com` | `http://127.0.0.1:8000` | Origin only (no `/api/v1`) for `flagsmith` CLI v2+ |
| `FLAGSMITH_ENVIRONMENT_KEY` | `<env_client_key>` | `fs_sandbox_client_key` | Also reads `FLAGSMITH_CLIENT_KEY`, `VITE_FLAGSMITH_ENV_KEY`, `flagsmith.json` |
| `FLAGSMITH_API_KEY` | `<org_api_token>` | Unused on non-default host | Master API key (`{prefix}.{secret}`) for Cloud |
| `FLAGSMITH_API_KEY_<host>_<port>` | N/A | Master key (`{prefix}.{secret}`) | Host-scoped key when host != `api.flagsmith.com` (`.`/`:` -> `_`, `-` -> `__`) |
| `FLAGSMITH_ACCESS_TOKEN_<host>_<port>` | N/A | `fs_sandbox_admin_token` | Host-scoped access token when token has no `.` |

## 2. Script Flags & Exit Codes

- `scripts/check_experiment.sh [--experiment-id ID] [--env-key KEY] [--mode cloud|sandbox] [--repo-root PATH] [--refresh]`
  - Emits compact single-line JSON: `{id, status, srm_p, m:[{id, dir, v:{var:[exposures,conversions]}, inf:{var:{lift, ci:[lo,hi], win_p}}}]}`.
- `scripts/evaluate_gate.sh [--experiment-id ID] [--env-key KEY] [--mode cloud|sandbox] [--repo-root PATH] [--no-refresh] [--json]`
  - Fetches & strips Flagsmith payloads via `flagsmith api ... --json --jq` and evaluates Gates 1–4 in Python stdlib.
  - Exit codes: `0` (`SHIP_READY`), `2` (`BLOCKED_*`), `1` (error).
- `scripts/ship_and_clean.sh [--experiment-id ID] [--repo-root PATH] [--app-dir PATH] [--env-key KEY] [--mode cloud|sandbox] [--flag NAME] [--scan-only] [--no-refresh] [--skip-pr] [--dry-run] [--confirm-approve APPROVE] [--base-branch main] [--json]`
  - Exit codes: `0` (shipped or `--dry-run`), `2` (gate blocked — cannot be bypassed), `3` (aborted without exact `APPROVE`), `1` (error).

## 3. Official Flagsmith CLI `--json --jq` Calls Used

```bash
# 1. Environment project lookup
flagsmith api "api/v1/environments/${ENV_KEY}/" --json --jq '{project: (.project.id? // .project)}'

# 2. Experiment metadata & metric directions
flagsmith api "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/" \
  --json --jq '{id, status, feature: (.feature.id? // .feature), rollout_variant, metrics: [.metrics[]? | {metric, expected_direction}]}'

# 3. Results refresh (5-minute rate limit; 429 falls back cleanly to cached results)
flagsmith api "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/results/refresh/" -X POST

# 4. Stripped Bayesian results
flagsmith api "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/results/" \
  --json --jq '{srm_p_value: .results.payload.srm_p_value, metrics: [.results.payload.metrics[]? | {metric_id, variants: ((.variants // {}) | with_entries(.value |= {n, sum})), inference: ((.inference // {}) | with_entries(.value |= {lift, ci_low, ci_high, chance_to_win}))}]}'

# 5. Complete winning variant & archive retired flag (only after gate pass + human APPROVE)
flagsmith api "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/complete/" \
  -X POST --input - --json --jq '{id,status,rollout_decision,rollout_variant}'

flagsmith feature update "${FEATURE_NAME}" --archive -p "${PROJECT_ID}" --yes --json --jq '{id,name,is_archived}'
```

### Multivariate Creation Guardrails
- **Never** pass `--variants` during `flagsmith feature create`; it omits `key` and breaks `$flag_exposure` attribution. Add variants explicitly with `--key <key>`.
- **Never** use Flagsmith MCP to start experiments; use `POST /api/v1/environments/{env_key}/experiments/{id}/start/`.
