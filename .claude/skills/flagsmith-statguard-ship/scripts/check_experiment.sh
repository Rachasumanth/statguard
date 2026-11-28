#!/usr/bin/env bash
# Token-efficient inspection of a Flagsmith experiment and projected Bayesian results.
# Uses `flagsmith api ... --json --jq` so bloated timeseries and audit metadata never enter context.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_env.sh
source "${SCRIPT_DIR}/_env.sh"

usage() {
  cat <<'EOF'
Usage: check_experiment.sh [OPTIONS]

Fetch a compact Flagsmith experiment + projected results summary using CLI v2+ --jq filters.

Options:
  --experiment-id ID   Experiment ID (default: $FLAGSMITH_EXPERIMENT_ID or 1)
  --env-key KEY        Flagsmith environment key (default: $FLAGSMITH_ENVIRONMENT_KEY)
  --mode MODE          sandbox | cloud (default: $STATGUARD_MODE or sandbox)
  --repo-root PATH     Repository root for loading .env/.env.sandbox
  --refresh            Invoke POST .../results/refresh/ first (handles 429 rate limit)
  --help               Show this help message
EOF
}

EXP_ID=""
ENV_KEY_ARG=""
MODE_ARG=""
REPO_ROOT="$(statguard_find_repo_root)"
DO_REFRESH="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --experiment-id) EXP_ID="$2"; shift 2 ;;
    --env-key) ENV_KEY_ARG="$2"; shift 2 ;;
    --mode) MODE_ARG="$2"; shift 2 ;;
    --repo-root) REPO_ROOT="$2"; shift 2 ;;
    --refresh) DO_REFRESH="true"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 1 ;;
  esac
done

statguard_init_env "${MODE_ARG:-${STATGUARD_MODE:-sandbox}}" "${REPO_ROOT}"
EXP_ID="${EXP_ID:-${FLAGSMITH_EXPERIMENT_ID:-1}}"
ENV_KEY="$(statguard_resolve_env_key "${ENV_KEY_ARG}")"

if ! command -v jq >/dev/null 2>&1; then
  echo "Error: jq is required for token-efficient JSON projection." >&2
  exit 1
fi

REFRESH_STATUS="skipped"
if [[ "${DO_REFRESH}" == "true" ]]; then
  set +e
  REFRESH_ERR="$(statguard_exec_flagsmith api \
    "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/results/refresh/" \
    -X POST 2>&1)"
  REFRESH_RC=$?
  set -e
  if [[ ${REFRESH_RC} -eq 0 ]]; then
    REFRESH_STATUS="refreshed"
  elif [[ "${REFRESH_ERR}" == *"429"* || "${REFRESH_ERR}" == *"Too Many Requests"* || "${REFRESH_ERR}" == *"rate"* ]]; then
    REFRESH_STATUS="rate_limited_cached_fallback"
  else
    echo "Warning: results/refresh returned exit ${REFRESH_RC}; reading cached results." >&2
    REFRESH_STATUS="fallback_cached"
  fi
fi

EXP_JQ='{
  id,
  name,
  status,
  feature,
  rollout_decision,
  rollout_variant,
  metrics: [.metrics[]? | {id, metric, expected_direction}]
}'

RESULTS_JQ='{
  as_of: .results.as_of,
  is_final: .results.is_final,
  srm_p_value: .results.payload.srm_p_value,
  metrics: [
    .results.payload.metrics[]? | {
      metric_id,
      variants: ((.variants // {}) | with_entries(.value |= {n, sum})),
      inference: (.inference // {})
    }
  ]
}'

EXP_JSON="$(statguard_exec_flagsmith api \
  "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/" \
  --json --jq "${EXP_JQ}")"

RESULTS_JSON="$(statguard_exec_flagsmith api \
  "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/results/" \
  --json --jq "${RESULTS_JQ}")"

jq -n \
  --arg mode "${STATGUARD_MODE}" \
  --arg refresh_status "${REFRESH_STATUS}" \
  --argjson experiment "${EXP_JSON}" \
  --argjson results "${RESULTS_JSON}" \
  '{
    mode: $mode,
    refresh_status: $refresh_status,
    experiment: $experiment,
    results: $results
  }'
