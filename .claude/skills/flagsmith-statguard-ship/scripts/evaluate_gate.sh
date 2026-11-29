#!/usr/bin/env bash
# Evaluate Bayesian credible interval, SRM, minimum data floor, and guardrail gates
# using official `flagsmith api ... --json --jq` + portable Python stdlib math (with OSS fallback).
# Exit codes: 0 (SHIP_READY), 2 (BLOCKED_*), 1 (config/API error).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_env.sh
source "${SCRIPT_DIR}/_env.sh"

usage() {
  cat <<'EOF'
Usage: evaluate_gate.sh [OPTIONS]

Run StatGuard release gates on a Flagsmith experiment via official `flagsmith api --json --jq`.

Options:
  --experiment-id ID   Experiment ID (default: $FLAGSMITH_EXPERIMENT_ID or 1)
  --env-key KEY        Flagsmith environment key (default: $FLAGSMITH_ENVIRONMENT_KEY)
  --mode MODE          cloud | oss | sandbox (auto-detected when unset)
  --repo-root PATH     Repository root for optional .env/.env.sandbox
  --no-refresh         Skip POST .../results/refresh/ and read cached results
  --json               Emit compact single-line machine-readable JSON verdict
  --help               Show this help message
EOF
}

EXP_ID=""
ENV_KEY_ARG=""
MODE_ARG=""
REPO_ROOT="$(statguard_find_repo_root)"
NO_REFRESH="false"
AS_JSON="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --experiment-id) EXP_ID="$2"; shift 2 ;;
    --env-key) ENV_KEY_ARG="$2"; shift 2 ;;
    --mode) MODE_ARG="$2"; shift 2 ;;
    --repo-root) REPO_ROOT="$2"; shift 2 ;;
    --no-refresh) NO_REFRESH="true"; shift ;;
    --json) AS_JSON="true"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 1 ;;
  esac
done

statguard_init_env "${MODE_ARG}" "${REPO_ROOT}"
EXP_ID="${EXP_ID:-${FLAGSMITH_EXPERIMENT_ID:-1}}"
ENV_KEY="$(statguard_resolve_env_key "${ENV_KEY_ARG}")"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 is required." >&2
  exit 1
fi

ENV_JSON="$(statguard_exec_flagsmith api \
  "api/v1/environments/${ENV_KEY}/" \
  --json --jq '{project: (.project.id? // .project)}')"

EXP_JSON="$(statguard_exec_flagsmith api \
  "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/" \
  --json --jq '{
    id,
    name,
    hypothesis,
    status,
    feature: (.feature.id? // .feature),
    feature_name: (.feature.name? // .feature_name),
    rollout_variant,
    experiment_rollout,
    metrics: [(.metrics // [])[]? | {metric, expected_direction}]
  }')"

# WHY: `(if type == "object" then (.results // []) else . end)` avoids `gojq` crashes when
# Flagsmith endpoints return bare arrays `[...]` instead of paginated `{results: [...]}`.
METRICS_JSON="$(statguard_exec_flagsmith api \
  "api/v1/environments/${ENV_KEY}/experiment-metrics/" \
  --json --jq '(if type == "object" then (.results // []) else . end) | [.[]? | {id, name, aggregation, direction, event: (.definition.event? // null)}]')"

PROJECT_ID="$(python3 -c 'import json,os,sys; env=json.loads(sys.argv[1]) or {}; exp=json.loads(sys.argv[2]) or {}; print(env.get("project") or exp.get("project") or os.environ.get("FLAGSMITH_PROJECT_ID") or "")' "${ENV_JSON}" "${EXP_JSON}")"
FEATURE_ID="$(python3 -c 'import json,sys; e=json.loads(sys.argv[1]) or {}; f=e.get("feature"); print(f if isinstance(f, int) else "")' "${EXP_JSON}")"

# Resolve multivariate option IDs (needed for rollout_variant on complete/) with /mv-options/ fallback.
FEATURE_JSON="{}"
MV_JSON="[]"
if [[ -n "${PROJECT_ID}" && -n "${FEATURE_ID}" ]]; then
  set +e
  FEATURE_JSON="$(statguard_exec_flagsmith api \
    "api/v1/projects/${PROJECT_ID}/features/${FEATURE_ID}/" \
    --json --jq '{id, name, multivariate_options: [(.multivariate_options // [])[]? | {id, key, string_value, value, default_percentage_allocation}]}' 2>/dev/null)"
  [[ $? -ne 0 || -z "${FEATURE_JSON}" || "${FEATURE_JSON}" == "null" ]] && FEATURE_JSON="{}"
  HAS_MV="$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]) or {}; print("1" if d.get("multivariate_options") else "0")' "${FEATURE_JSON}" 2>/dev/null || echo "0")"
  if [[ "${HAS_MV}" == "0" ]]; then
    MV_JSON="$(statguard_exec_flagsmith api \
      "api/v1/projects/${PROJECT_ID}/features/${FEATURE_ID}/mv-options/" \
      --json --jq '(if type == "object" then (.results // []) else . end) | [.[]? | {id, key, string_value, value, default_percentage_allocation}]' 2>/dev/null || echo "[]")"
    [[ -z "${MV_JSON}" || "${MV_JSON}" == "null" ]] && MV_JSON="[]"
  fi
  set -e
fi

# Flagsmith rate-limits POST .../results/refresh/ (HTTP 429); proceed cleanly with cached results.
RATE_LIMITED="0"
if [[ "${NO_REFRESH}" != "true" ]]; then
  set +e
  REFRESH_ERR="$(statguard_exec_flagsmith api \
    "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/results/refresh/" \
    -X POST 2>&1)"
  REFRESH_RC=$?
  set -e
  if [[ ${REFRESH_RC} -ne 0 && ( "${REFRESH_ERR}" == *"429"* || "${REFRESH_ERR}" == *"Too Many Requests"* || "${REFRESH_ERR}" == *"rate"* ) ]]; then
    RATE_LIMITED="1"
  fi
fi

RESULTS_JSON="$(statguard_exec_flagsmith api \
  "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/results/" \
  --json --jq '{
    srm_p_value: (.results.payload.srm_p_value? // .payload.srm_p_value? // null),
    metrics: [
      ((.results.payload.metrics? // .payload.metrics? // [])[]?) | {
        metric_id,
        variants: ((.variants // {}) | with_entries(.value |= {n, sum, sum_squares: (.sum_squares? // null)})),
        inference: ((.inference // {}) | with_entries(.value |= (if . == null then null else {lift, ci_low, ci_high, chance_to_win} end)))
      }
    ]
  }')"

export STATGUARD_EVAL_EXP="${EXP_JSON}"
export STATGUARD_EVAL_METRICS="${METRICS_JSON}"
export STATGUARD_EVAL_FEATURE="${FEATURE_JSON}"
export STATGUARD_EVAL_MV="${MV_JSON}"
export STATGUARD_EVAL_RESULTS="${RESULTS_JSON}"
export STATGUARD_EVAL_PROJECT_ID="${PROJECT_ID}"
export STATGUARD_EVAL_RATE_LIMITED="${RATE_LIMITED}"
export STATGUARD_EVAL_AS_JSON="${AS_JSON}"

set +e
python3 "${SCRIPT_DIR}/_statguard_lib.py" evaluate-gate
rc=$?
set -e
exit "${rc}"
