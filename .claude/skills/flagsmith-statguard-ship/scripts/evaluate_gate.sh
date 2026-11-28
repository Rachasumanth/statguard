#!/usr/bin/env bash
# Evaluate StatGuard Bayesian credible interval, SRM, minimum data floor, and guardrail gates.
# Preserves exact StatGuard exit codes: 0 (SHIP_READY), 2 (BLOCKED_*), 1 (error).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_env.sh
source "${SCRIPT_DIR}/_env.sh"

usage() {
  cat <<'EOF'
Usage: evaluate_gate.sh [OPTIONS]

Run StatGuard release gates on a Flagsmith experiment.

Options:
  --experiment-id ID   Experiment ID (default: $FLAGSMITH_EXPERIMENT_ID or 1)
  --env-key KEY        Flagsmith environment key (default: $FLAGSMITH_ENVIRONMENT_KEY)
  --mode MODE          sandbox | cloud (default: $STATGUARD_MODE or sandbox)
  --repo-root PATH     Repository root for loading .env/.env.sandbox
  --no-refresh         Skip POST .../results/refresh/ and read cached results
  --json               Emit compact machine-readable JSON verdict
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

statguard_init_env "${MODE_ARG:-${STATGUARD_MODE:-sandbox}}" "${REPO_ROOT}"
EXP_ID="${EXP_ID:-${FLAGSMITH_EXPERIMENT_ID:-1}}"
ENV_KEY="$(statguard_resolve_env_key "${ENV_KEY_ARG}")"

ARGS=(
  evaluate
  --mode "${STATGUARD_MODE}"
  --experiment-id "${EXP_ID}"
  --env-key "${ENV_KEY}"
)
[[ "${NO_REFRESH}" == "true" ]] && ARGS+=(--no-refresh)
[[ "${AS_JSON}" == "true" ]] && ARGS+=(--json)

exec_rc=0
statguard_run_cli "${REPO_ROOT}" "${ARGS[@]}" || exec_rc=$?
exit "${exec_rc}"
