#!/usr/bin/env bash
# Execute StatGuard gated rollout, human APPROVE prompt, flag archival, dead-code removal, and PR creation.
# NEVER pipes or fakes APPROVE on stdin; requires live human confirmation unless aborted cleanly (exit 3).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_env.sh
source "${SCRIPT_DIR}/_env.sh"

usage() {
  cat <<'EOF'
Usage: ship_and_clean.sh [OPTIONS]

Run the gated Flagsmith experiment completion, flag archival, app dead-code cleanup,
build/test verification, and GitHub cleanup PR workflow.

Options:
  --experiment-id ID   Experiment ID (default: $FLAGSMITH_EXPERIMENT_ID or 1)
  --repo-root PATH     Repository root containing app/ (default: detected repo root)
  --env-key KEY        Flagsmith environment key (default: $FLAGSMITH_ENVIRONMENT_KEY)
  --mode MODE          sandbox | cloud (default: $STATGUARD_MODE or sandbox)
  --flag NAME          Feature flag name for --scan-only audit (default: workspace_onboarding_mode)
  --scan-only          Only scan app/ for dead-code references without mutating Flagsmith or git
  --no-refresh         Skip POST .../results/refresh/ and read cached results
  --skip-pr            Complete cleanup on branch locally without calling gh pr create
  --dry-run            Preview mutations without modifying Flagsmith or pushing git branches
  --json               Emit structured JSON output
  --help               Show this help message
EOF
}

EXP_ID=""
ENV_KEY_ARG=""
MODE_ARG=""
REPO_ROOT="$(statguard_find_repo_root)"
FLAG_NAME="workspace_onboarding_mode"
SCAN_ONLY="false"
NO_REFRESH="false"
SKIP_PR="false"
DRY_RUN="false"
AS_JSON="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --experiment-id) EXP_ID="$2"; shift 2 ;;
    --repo-root) REPO_ROOT="$2"; shift 2 ;;
    --env-key) ENV_KEY_ARG="$2"; shift 2 ;;
    --mode) MODE_ARG="$2"; shift 2 ;;
    --flag) FLAG_NAME="$2"; shift 2 ;;
    --scan-only) SCAN_ONLY="true"; shift ;;
    --no-refresh) NO_REFRESH="true"; shift ;;
    --skip-pr) SKIP_PR="true"; shift ;;
    --dry-run) DRY_RUN="true"; shift ;;
    --json) AS_JSON="true"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 1 ;;
  esac
done

statguard_init_env "${MODE_ARG:-${STATGUARD_MODE:-sandbox}}" "${REPO_ROOT}"

if [[ "${SCAN_ONLY}" == "true" ]]; then
  SCAN_ARGS=(scan-dead-code --flag "${FLAG_NAME}" --path "${REPO_ROOT}/app")
  [[ "${AS_JSON}" == "true" ]] && SCAN_ARGS+=(--json)
  statguard_run_cli "${REPO_ROOT}" "${SCAN_ARGS[@]}"
  exit $?
fi

EXP_ID="${EXP_ID:-${FLAGSMITH_EXPERIMENT_ID:-1}}"
ENV_KEY="$(statguard_resolve_env_key "${ENV_KEY_ARG}")"

SHIP_ARGS=(
  ship
  --mode "${STATGUARD_MODE}"
  --experiment-id "${EXP_ID}"
  --repo-root "${REPO_ROOT}"
  --env-key "${ENV_KEY}"
)
[[ "${NO_REFRESH}" == "true" ]] && SHIP_ARGS+=(--no-refresh)
[[ "${SKIP_PR}" == "true" ]] && SHIP_ARGS+=(--skip-pr)
[[ "${DRY_RUN}" == "true" ]] && SHIP_ARGS+=(--dry-run)
[[ "${AS_JSON}" == "true" ]] && SHIP_ARGS+=(--json)

rc=0
statguard_run_cli "${REPO_ROOT}" "${SHIP_ARGS[@]}" || rc=$?
exit "${rc}"
