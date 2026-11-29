#!/usr/bin/env bash
# Preflight Experiment Doctor via official `flagsmith api ... --json --jq`.
# Catches silent Flagsmith setup failures: missing multivariate variations, missing variant keys,
# 0% control weight, missing primary/guardrail metrics, and OSS `inference: null` fallback readiness.
# Exit codes: 0 (pass/warn), 2 (critical setup failure), 1 (config/API error).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_env.sh
source "${SCRIPT_DIR}/_env.sh"

usage() {
  cat <<'EOF'
Usage: doctor.sh [OPTIONS]

Run fast silent-failure preflight diagnostics on a Flagsmith experiment via `flagsmith api --json --jq`.

Options:
  --experiment-id ID   Experiment ID (default: $FLAGSMITH_EXPERIMENT_ID or 1)
  --env-key KEY        Flagsmith environment key (default: $FLAGSMITH_ENVIRONMENT_KEY)
  --mode MODE          cloud | oss | sandbox (auto-detected when unset)
  --repo-root PATH     Repository root for optional .env/.env.sandbox
  --strict             Treat warnings (e.g., missing guardrail) as exit 2 failures
  --json               Emit compact single-line JSON diagnostic report
  --help               Show this help message
EOF
}

EXP_ID=""
ENV_KEY_ARG=""
MODE_ARG=""
REPO_ROOT="$(statguard_find_repo_root)"
STRICT="false"
AS_JSON="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --experiment-id) EXP_ID="$2"; shift 2 ;;
    --env-key) ENV_KEY_ARG="$2"; shift 2 ;;
    --mode) MODE_ARG="$2"; shift 2 ;;
    --repo-root) REPO_ROOT="$2"; shift 2 ;;
    --strict) STRICT="true"; shift ;;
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
  --json --jq '{id, name, project: (.project.id? // .project)}')"

EXP_JSON="$(statguard_exec_flagsmith api \
  "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/" \
  --json --jq '{
    id,
    name,
    status,
    feature: (.feature.id? // .feature),
    feature_name: (.feature.name? // .feature_name),
    experiment_rollout,
    metrics: [(.metrics // [])[]? | {metric, expected_direction}]
  }')"

# WHY: `gojq` inside `flagsmith v2.0.0 --json --jq` crashes with exit 1 on `(.results // .)` when an
# endpoint returns a bare JSON array `[...]`; `(if type == "object" then (.results // []) else . end)`
# handles both paginated `{results:[...]}` and bare `[...]` payloads safely.
METRICS_JSON="$(statguard_exec_flagsmith api \
  "api/v1/environments/${ENV_KEY}/experiment-metrics/" \
  --json --jq '(if type == "object" then (.results // []) else . end) | [.[]? | {id, name, aggregation, direction, event: (.definition.event? // null)}]')"

set +e
WH_JSON="$(statguard_exec_flagsmith api \
  "api/v1/environments/${ENV_KEY}/warehouse-connections/" \
  --json --jq '(if type == "object" then (.results // []) else . end) | [.[]? | {id, warehouse_type, status, name}]' 2>/dev/null)"
[[ $? -ne 0 || -z "${WH_JSON}" || "${WH_JSON}" == "null" ]] && WH_JSON="[]"
set -e

PROJECT_ID="$(python3 -c 'import json,os,sys; env=json.loads(sys.argv[1]) or {}; exp=json.loads(sys.argv[2]) or {}; print(env.get("project") or exp.get("project") or os.environ.get("FLAGSMITH_PROJECT_ID") or "")' "${ENV_JSON}" "${EXP_JSON}")"
FEATURE_ID="$(python3 -c 'import json,sys; e=json.loads(sys.argv[1]) or {}; f=e.get("feature"); print(f if isinstance(f, int) else "")' "${EXP_JSON}")"

# Query both feature detail and /mv-options/ because some Flagsmith deployments omit inline options.
FEATURE_JSON="{}"
MV_JSON="[]"
if [[ -n "${PROJECT_ID}" && -n "${FEATURE_ID}" ]]; then
  set +e
  FEATURE_JSON="$(statguard_exec_flagsmith api \
    "api/v1/projects/${PROJECT_ID}/features/${FEATURE_ID}/" \
    --json --jq '{id, name, type, is_archived, multivariate_options: [(.multivariate_options // [])[]? | {id, key, string_value, value, default_percentage_allocation}]}' 2>/dev/null)"
  [[ $? -ne 0 || -z "${FEATURE_JSON}" || "${FEATURE_JSON}" == "null" ]] && FEATURE_JSON="{}"
  MV_JSON="$(statguard_exec_flagsmith api \
    "api/v1/projects/${PROJECT_ID}/features/${FEATURE_ID}/mv-options/" \
    --json --jq '(if type == "object" then (.results // []) else . end) | [.[]? | {id, key, string_value, value, default_percentage_allocation}]' 2>/dev/null || echo "[]")"
  [[ -z "${MV_JSON}" || "${MV_JSON}" == "null" ]] && MV_JSON="[]"
  set -e
fi

set +e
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
  }' 2>/dev/null)"
[[ $? -ne 0 || -z "${RESULTS_JSON}" || "${RESULTS_JSON}" == "null" ]] && RESULTS_JSON='{"srm_p_value":null,"metrics":[]}'
set -e

export STATGUARD_DOC_ENV="${ENV_JSON}"
export STATGUARD_DOC_EXP="${EXP_JSON}"
export STATGUARD_DOC_METRICS="${METRICS_JSON}"
export STATGUARD_DOC_FEATURE="${FEATURE_JSON}"
export STATGUARD_DOC_MV="${MV_JSON}"
export STATGUARD_DOC_WH="${WH_JSON}"
export STATGUARD_DOC_RESULTS="${RESULTS_JSON}"
export STATGUARD_DOC_AS_JSON="${AS_JSON}"
export STATGUARD_DOC_STRICT="${STRICT}"

set +e
python3 "${SCRIPT_DIR}/_statguard_lib.py" doctor
rc=$?
set -e
exit "${rc}"
