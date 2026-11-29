#!/usr/bin/env bash
# Token-efficient inspection of a Flagsmith experiment via official `flagsmith api ... --json --jq`.
# Emits compact single-line JSON with only required decision fields.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_env.sh
source "${SCRIPT_DIR}/_env.sh"

usage() {
  cat <<'EOF'
Usage: check_experiment.sh [OPTIONS]

Fetch a compact Flagsmith experiment + projected results summary using CLI v2+ --json --jq.

Options:
  --experiment-id ID   Experiment ID (default: $FLAGSMITH_EXPERIMENT_ID or 1)
  --env-key KEY        Flagsmith environment key (default: $FLAGSMITH_ENVIRONMENT_KEY)
  --mode MODE          cloud | sandbox (auto-detected when unset)
  --repo-root PATH     Repository root for optional .env/.env.sandbox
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

statguard_init_env "${MODE_ARG}" "${REPO_ROOT}"
EXP_ID="${EXP_ID:-${FLAGSMITH_EXPERIMENT_ID:-1}}"
ENV_KEY="$(statguard_resolve_env_key "${ENV_KEY_ARG}")"

if ! command -v jq >/dev/null 2>&1; then
  echo "Error: jq is required." >&2
  exit 1
fi

if [[ "${DO_REFRESH}" == "true" ]]; then
  set +e
  REFRESH_ERR="$(statguard_exec_flagsmith api \
    "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/results/refresh/" \
    -X POST 2>&1)"
  REFRESH_RC=$?
  set -e
  if [[ ${REFRESH_RC} -ne 0 && "${REFRESH_ERR}" != *"429"* && "${REFRESH_ERR}" != *"Too Many Requests"* && "${REFRESH_ERR}" != *"rate"* ]]; then
    echo "Warning: results/refresh returned exit ${REFRESH_RC}; reading cached results." >&2
  fi
fi

EXP_JQ='{
  id,
  status,
  metrics: [.metrics[]? | {
    id: (.metric.id? // .metric),
    dir: (if (.expected_direction // "increase") == "not_increase" or (.expected_direction // "") == "down" or (.expected_direction // "") == "decrease" then "down" else "up" end)
  }]
}'

RESULTS_JQ='{
  srm_p: .results.payload.srm_p_value,
  metrics: [
    .results.payload.metrics[]? | {
      id: .metric_id,
      v: ((.variants // {}) | with_entries(.value |= [(.n // 0), (.sum // 0)])),
      inf: ((.inference // {}) | with_entries(.value |= {lift, ci_low, ci_high, win_p: .chance_to_win}))
    }
  ]
}'

EXP_JSON="$(statguard_exec_flagsmith api \
  "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/" \
  --json --jq "${EXP_JQ}")"

RESULTS_JSON="$(statguard_exec_flagsmith api \
  "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/results/" \
  --json --jq "${RESULTS_JQ}")"

jq -cn \
  --argjson exp "${EXP_JSON}" \
  --argjson res "${RESULTS_JSON}" \
  'def r3: if . == null then null else ((. * 1000) | round / 1000) end;
   ($exp.metrics | map({(.id | tostring): .dir}) | add // {}) as $dirs |
   {
     id: $exp.id,
     status: $exp.status,
     srm_p: ($res.srm_p | r3),
     m: [
       $res.metrics[]? | {
         id: .id,
         dir: ($dirs[(.id | tostring)] // "up"),
         v: .v,
         inf: (.inf | with_entries(.value |= {
           lift: (.lift | r3),
           ci: [(.ci_low | r3), (.ci_high | r3)],
           win_p: (.win_p | r3)
         }))
       }
     ]
   }'
