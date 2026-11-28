# Flagsmith API & CLI v2+ Contracts (On-Demand Reference)

## 1. Dual-Mode Endpoints & Host-Scoped Auth

| Variable | Sandbox (`STATGUARD_MODE=sandbox`) | Cloud (`STATGUARD_MODE=cloud`) | Notes |
| :--- | :--- | :--- | :--- |
| `FLAGSMITH_ADMIN_API_URL` | `http://127.0.0.1:8000` | `https://api.flagsmith.com` | Origin only (no `/api/v1`) for `flagsmith` CLI v2+ |
| `FLAGSMITH_API_URL` (SDKs) | `http://127.0.0.1:8000/api/v1/` | `https://edge.api.flagsmith.com/api/v1/` | SDKs expect trailing `/api/v1/` |
| `FLAGSMITH_EVENTS_URL` (SDKs) | `http://127.0.0.1:8000/api/` | `https://events.api.flagsmith.com/` | SDKs append `v1/events` |
| `FLAGSMITH_API_KEY` | Unused by CLI on non-default host | `<org_api_token>` | Master API key (`{prefix}.{secret}`) for `https://api.flagsmith.com` |
| `FLAGSMITH_API_KEY_<host>_<port>` | Master key (`{prefix}.{secret}`) | N/A | Required by CLI v2+ for Master API keys when host != `api.flagsmith.com` (`.`/`:` -> `_`, `-` -> `__`) |
| `FLAGSMITH_ACCESS_TOKEN_<host>_<port>` | `fs_sandbox_admin_token` | N/A | Required by CLI v2+ for non-dotted/OAuth tokens (e.g. sandbox) when host != `api.flagsmith.com` |

## 2. Token-Efficient `flagsmith api` Calls

Always pass `--json --jq '<filter>'` so timeseries arrays and verbose metadata stay out of agent context.

### Environment & Project Lookup
```bash
flagsmith api "api/v1/environments/${FLAGSMITH_ENVIRONMENT_KEY}/" \
  --api-url "${FLAGSMITH_ADMIN_API_URL}" \
  --json --jq '{id, name, api_key, project}'
```

### Experiment Metadata
```bash
flagsmith api "api/v1/environments/${FLAGSMITH_ENVIRONMENT_KEY}/experiments/${EXP_ID}/" \
  --api-url "${FLAGSMITH_ADMIN_API_URL}" \
  --json --jq '{id, name, status, feature, rollout_decision, rollout_variant, metrics: [.metrics[] | {id, metric, expected_direction}]}'
```

### Refresh Results (5-Minute Rate Limit)
```bash
flagsmith api "api/v1/environments/${FLAGSMITH_ENVIRONMENT_KEY}/experiments/${EXP_ID}/results/refresh/" \
  -X POST --api-url "${FLAGSMITH_ADMIN_API_URL}" --no-input
```
- Returns `202 Accepted` or `429 Too Many Requests` (`Retry-After`). Treat `429` as non-fatal and read cached `results/`.

### Projected Results Payload
```bash
flagsmith api "api/v1/environments/${FLAGSMITH_ENVIRONMENT_KEY}/experiments/${EXP_ID}/results/" \
  --api-url "${FLAGSMITH_ADMIN_API_URL}" --no-input --json --jq '{
    as_of: .results.as_of,
    is_final: .results.is_final,
    srm_p_value: .results.payload.srm_p_value,
    metrics: [
      .results.payload.metrics[] | {
        metric_id,
        variants: (.variants | with_entries(.value |= {n, sum})),
        inference
      }
    ]
  }'
```

### Complete Experiment & Archive Flag
```bash
flagsmith api "api/v1/environments/${FLAGSMITH_ENVIRONMENT_KEY}/experiments/${EXP_ID}/complete/" \
  -X POST --api-url "${FLAGSMITH_ADMIN_API_URL}" --no-input \
  --input - <<< '{"rollout_decision":"variant","rollout_variant":21}'

flagsmith feature update workspace_onboarding_mode --archive --api-url "${FLAGSMITH_ADMIN_API_URL}" --no-input
```

## 3. Multivariate Creation & MCP Guardrails

- **Never** pass `--variants` during `flagsmith feature create`; it omits `key` and breaks `$flag_exposure` attribution.
  1. `flagsmith feature create workspace_onboarding_mode --value blank_canvas --enabled`
  2. `flagsmith feature variant add workspace_onboarding_mode --value preloaded_starter --key preloaded_starter --weight 0`
- **Never** use Flagsmith MCP to run/start experiments; use `POST /api/v1/environments/{env_key}/experiments/{id}/start/`.
