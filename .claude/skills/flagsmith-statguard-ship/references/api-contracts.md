# Flagsmith API, CLI v2.0.0 & Script Reference (On-Demand)

## 1. Portability, Mode Detection & Auth Scheme

The skill runs standalone using only `flagsmith` CLI v2+, `jq`, and Python 3.11+ stdlib (`app/` and `statguard` CLI are optional):
- **Mode precedence**: explicit `--mode` / shell `STATGUARD_MODE` -> `.env` `STATGUARD_MODE` -> non-placeholder Cloud/OSS keys/URLs in `.env` -> `.env.sandbox` -> `cloud`. (Fixes `.env.sandbox` silently overriding `.env` Cloud/OSS credentials.)
- **Supported modes**: `cloud` (`https://api.flagsmith.com`), `oss` (`http://localhost:8000` or custom `FLAGSMITH_ADMIN_API_URL`), `sandbox` (`http://127.0.0.1:8000`).
- **Auth scheme (`FLAGSMITH_AUTH_SCHEME=auto|api-key|bearer`)**:
  - Dotted Master API keys (`{prefix}.{secret}`) map to `FLAGSMITH_API_KEY[_<host>_<port>]` (`Authorization: Api-Key ...`).
  - OAuth / Bearer tokens map to `FLAGSMITH_ACCESS_TOKEN[_<host>_<port>]` (`Authorization: Bearer ...`), and empty env tokens fall back to `flagsmith login` stored sessions.
  - Non-dotted self-hosted OSS `Api-Key` tokens (`FLAGSMITH_AUTH_SCHEME=api-key` or OSS `FLAGSMITH_API_KEY` without `.`) automatically route `api` requests over stdlib HTTP + `jq` with `Authorization: Api-Key` (because `flagsmith v2.0.0` rejects non-dotted `FLAGSMITH_API_KEY`).
- **Optional `--app-dir PATH`**: Defaults to `<repo-root>/app` if present. Without `statguard_agent`, `ship_and_clean.sh` emits `"cleanup_mode":"manual_diff_only","branch":null,"pr_url":null` and never fabricates a branch or PR.

| Variable | Cloud (`--mode cloud`) | Self-Hosted OSS (`--mode oss`) | Sandbox (`--mode sandbox`) |
| :--- | :--- | :--- | :--- |
| `FLAGSMITH_ADMIN_API_URL` | `https://api.flagsmith.com` | `http://localhost:8000` | `http://127.0.0.1:8000` |
| `FLAGSMITH_ENVIRONMENT_KEY` | `<env_client_key>` | `<oss_env_client_key>` | `fs_sandbox_client_key` |
| `FLAGSMITH_API_KEY` | `<org_prefix>.<secret>` | `<org_prefix>.<secret>` or non-dotted OSS key | Host-scoped token |
| `FLAGSMITH_AUTH_SCHEME` | `auto` | `auto` \| `api-key` \| `bearer` | `auto` |
| `STATGUARD_ALLOW_PROD` | `false` (require `--allow-prod` on prod/live) | `false` (require `--allow-prod` on prod/live) | `false` |

## 2. Script Flags & Exit Codes

- `scripts/doctor.sh [--experiment-id ID] [--env-key KEY] [--mode cloud|oss|sandbox] [--repo-root PATH] [--strict] [--json]`
  - Preflight diagnostics via `flagsmith api ... --json --jq`: catches missing multivariate variations, missing variant `key`, 0% control/treatment weight, missing primary/guardrail metrics, prod environment warning, and OSS `inference: null` fallback readiness.
  - Exit codes: `0` (`pass`/`warn`), `2` (critical setup `fail`, or `warn` with `--strict`), `1` (config/API error).
- `scripts/check_experiment.sh [--experiment-id ID] [--env-key KEY] [--mode cloud|oss|sandbox] [--repo-root PATH] [--refresh]`
  - Emits compact single-line JSON: `{id, status, srm_p, m:[{id, dir, v:{var:[exposures,conversions]}, inf:{var:{lift, ci:[lo,hi], win_p}}}]}`. Computes local Bayesian fallback when `inference: null`.
- `scripts/evaluate_gate.sh [--experiment-id ID] [--env-key KEY] [--mode cloud|oss|sandbox] [--repo-root PATH] [--no-refresh] [--json]`
  - Evaluates Gates 1–4 using Flagsmith warehouse inference or `local_oss_fallback` (`1/(n-1)` sample variance), sanitizes/fences untrusted Flagsmith names, and emits `agent/`-consistent JSON (`experiment_id`, `feature_name`, `verdict`, `srm_p_value`, `winning_variant`, `winning_variant_id`, `inference_source`, `goal_metrics`, `guardrail_metrics`, `reasons`).
  - Exit codes: `0` (`SHIP_READY`), `2` (`BLOCKED_*`), `1` (error).
- `scripts/ship_and_clean.sh [--experiment-id ID] [--repo-root PATH] [--app-dir PATH] [--env-key KEY] [--mode cloud|oss|sandbox] [--flag NAME] [--scan-only] [--no-refresh] [--skip-pr] [--dry-run] [--allow-prod] [--confirm-approve APPROVE] [--base-branch main] [--json]`
  - Exit codes: `0` (shipped or `--dry-run`), `2` (gate blocked — cannot be bypassed), `3` (aborted without exact `APPROVE`), `1` (error or prod environment without `--allow-prod`).

## 3. Official Flagsmith CLI v2.0.0 `--json --jq` Quirks & Fixes

1. **`gojq` Bare-Array Safety**: Flagsmith endpoints (`/experiment-metrics/`, `/mv-options/`, `/warehouse-connections/`) may return either `{"results":[...]}` or a bare array `[...]`. In `flagsmith v2.0.0`, `(.results // .)` exits `1` on arrays (`Error: expected an object but got: array`). Always use:
   ```jq
   (if type == "object" then (.results // []) else . end)
   ```
2. **`feature update --archive` Output & Stderr**: `flagsmith v2.0.0` prints `✓ Updated feature ...` to stderr even with `--json`, and emits `"is_archived": null` in JSON stdout. Capture stdout/stderr separately, check exit code + `"Error:"`, and verify `"is_archived": true` via `api/v1/projects/${PROJECT_ID}/features/${FEATURE_ID}/` readback (with `PATCH` fallback).
3. **Multivariate Creation**: **Never** pass `--variants` during `flagsmith feature create`; add variants explicitly with `--key <key>` so `$flag_exposure` attribution works.
4. **Starting Experiments**: **Never** use Flagsmith MCP to start experiments; use `POST /api/v1/environments/{env_key}/experiments/{id}/start/`.
