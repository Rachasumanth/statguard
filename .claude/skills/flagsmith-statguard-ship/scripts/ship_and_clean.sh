#!/usr/bin/env bash
# Gated Flagsmith experiment completion, flag archival, optional dead-code cleanup, and PR creation.
# Uses official `flagsmith` CLI (`--json --jq`), enforces --allow-prod + pre-write snapshots + APPROVE.
# Exit codes: 0 (success/dry-run), 2 (gate blocked), 3 (human aborted), 1 (error/prod guard).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_env.sh
source "${SCRIPT_DIR}/_env.sh"

usage() {
  cat <<'EOF'
Usage: ship_and_clean.sh [OPTIONS]

Evaluate Flagsmith gates, pause for human APPROVE, save pre-write snapshot + rollback cmd,
complete winner via `flagsmith api`, archive + verify flag, and optionally clean dead code.

Options:
  --experiment-id ID       Experiment ID (default: $FLAGSMITH_EXPERIMENT_ID or 1)
  --repo-root PATH         Repository root (default: detected repo root)
  --app-dir PATH           Optional app/source directory to scan/clean (default: <repo-root>/app if present)
  --env-key KEY            Flagsmith environment key (default: $FLAGSMITH_ENVIRONMENT_KEY)
  --mode MODE              cloud | oss | sandbox (auto-detected when unset)
  --flag NAME              Feature flag name for --scan-only (default: workspace_onboarding_mode)
  --scan-only              Scan target directory for flag references without mutating anything
  --no-refresh             Skip POST .../results/refresh/ and read cached results
  --skip-pr                Commit cleanup locally without calling `gh pr create`
  --dry-run                Preview planned mutations in compact JSON/text without mutating anything
  --allow-prod             Explicit opt-in required when environment matches prod/production/live
  --confirm-approve TOKEN  Explicit human confirmation token (must equal exact "APPROVE")
  --base-branch BRANCH     Base branch for PR (default: main)
  --json                   Emit compact single-line JSON output
  --help                   Show this help message
EOF
}

EXP_ID=""
ENV_KEY_ARG=""
MODE_ARG=""
REPO_ROOT="$(statguard_find_repo_root)"
APP_DIR_ARG=""
FLAG_NAME="workspace_onboarding_mode"
SCAN_ONLY="false"
NO_REFRESH="false"
SKIP_PR="false"
DRY_RUN="false"
ALLOW_PROD="false"
CONFIRM_APPROVE=""
CONFIRM_SET="false"
BASE_BRANCH="main"
AS_JSON="false"

case "${STATGUARD_ALLOW_PROD:-}" in
  1|true|TRUE|yes|YES) ALLOW_PROD="true" ;;
esac

while [[ $# -gt 0 ]]; do
  case "$1" in
    --experiment-id) EXP_ID="$2"; shift 2 ;;
    --repo-root) REPO_ROOT="$2"; shift 2 ;;
    --app-dir|--path) APP_DIR_ARG="$2"; shift 2 ;;
    --env-key) ENV_KEY_ARG="$2"; shift 2 ;;
    --mode) MODE_ARG="$2"; shift 2 ;;
    --flag) FLAG_NAME="$2"; shift 2 ;;
    --scan-only) SCAN_ONLY="true"; shift ;;
    --no-refresh) NO_REFRESH="true"; shift ;;
    --skip-pr) SKIP_PR="true"; shift ;;
    --dry-run) DRY_RUN="true"; shift ;;
    --allow-prod) ALLOW_PROD="true"; shift ;;
    --confirm-approve) CONFIRM_APPROVE="$2"; CONFIRM_SET="true"; shift 2 ;;
    --base-branch) BASE_BRANCH="$2"; shift 2 ;;
    --json) AS_JSON="true"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 1 ;;
  esac
done

statguard_init_env "${MODE_ARG}" "${REPO_ROOT}"
APP_DIR="$(statguard_resolve_app_dir "${REPO_ROOT}" "${APP_DIR_ARG}")"

if [[ "${SCAN_ONLY}" == "true" ]]; then
  SCAN_TARGET="${APP_DIR:-${REPO_ROOT}}"
  if statguard_has_cli "${REPO_ROOT}"; then
    if [[ "${AS_JSON}" == "true" ]]; then
      statguard_run_cli "${REPO_ROOT}" scan-dead-code --flag "${FLAG_NAME}" --path "${SCAN_TARGET}" --json | jq -c .
    else
      statguard_run_cli "${REPO_ROOT}" scan-dead-code --flag "${FLAG_NAME}" --path "${SCAN_TARGET}"
    fi
  else
    SCAN_OUT="$(python3 "${SCRIPT_DIR}/_statguard_lib.py" standalone-scan "${FLAG_NAME}" "${SCAN_TARGET}" "")"
    if [[ "${AS_JSON}" == "true" ]]; then
      printf '%s\n' "${SCAN_OUT}"
    else
      python3 - "${FLAG_NAME}" "${SCAN_TARGET}" "${SCAN_OUT}" <<'PY'
import json, sys
flag, target, data = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
print(f"Dead-code scan for '{flag}' in {target}: {data['remaining']} hit(s) (mode={data['cleanup_mode']})")
for h in data.get("hits") or []:
    print(f"  {h['file']}:{h['line']}")
PY
    fi
  fi
  exit $?
fi

EXP_ID="${EXP_ID:-${FLAGSMITH_EXPERIMENT_ID:-1}}"
ENV_KEY="$(statguard_resolve_env_key "${ENV_KEY_ARG}")"

# 1. Always enforce statistical gates first (cannot be bypassed by APPROVE or --allow-prod)
EVAL_ARGS=(
  --experiment-id "${EXP_ID}"
  --env-key "${ENV_KEY}"
  --mode "${STATGUARD_MODE}"
  --repo-root "${REPO_ROOT}"
  --json
)
[[ "${NO_REFRESH}" == "true" ]] && EVAL_ARGS+=(--no-refresh)

set +e
EVAL_JSON="$("${SCRIPT_DIR}/evaluate_gate.sh" "${EVAL_ARGS[@]}")"
EVAL_RC=$?
set -e

if [[ ${EVAL_RC} -ne 0 ]]; then
  if [[ "${AS_JSON}" == "true" ]]; then
    printf '%s\n' "${EVAL_JSON}"
  else
    HUMAN_ARGS=(--experiment-id "${EXP_ID}" --env-key "${ENV_KEY}" --mode "${STATGUARD_MODE}" --repo-root "${REPO_ROOT}" --no-refresh)
    "${SCRIPT_DIR}/evaluate_gate.sh" "${HUMAN_ARGS[@]}" || true
  fi
  exit "${EVAL_RC}"
fi

# 2. Extract winning variant & environment metadata
FEATURE_NAME="$(python3 -c 'import json,sys; print((json.loads(sys.argv[1]) or {}).get("feature_name") or "")' "${EVAL_JSON}")"
WINNER="$(python3 -c 'import json,sys; print((json.loads(sys.argv[1]) or {}).get("winning_variant") or "")' "${EVAL_JSON}")"
WINNER_ID="$(python3 -c 'import json,sys; v=(json.loads(sys.argv[1]) or {}).get("winning_variant_id"); print("" if v is None else v)' "${EVAL_JSON}")"

if [[ -z "${WINNER}" ]]; then
  echo "Error: experiment is SHIP_READY but no winning variant could be resolved." >&2
  exit 1
fi

ENV_PROJ_JSON="$(statguard_exec_flagsmith api "api/v1/environments/${ENV_KEY}/" --json --jq '{id, name, project: (.project.id? // .project)}')"
ENV_NAME="$(python3 -c 'import json,sys; print((json.loads(sys.argv[1]) or {}).get("name") or "")' "${ENV_PROJ_JSON}")"
PROD_REQUIRED="$(python3 "${SCRIPT_DIR}/_statguard_lib.py" is-prod "${ENV_NAME}")"

UI_FD=1
[[ "${AS_JSON}" == "true" ]] && UI_FD=2

# 3. Preview optional dead-code cleanup plan (honest standalone fallback when agent isn't installed)
CLEANUP_MODE="manual_diff_only"
CLEANUP_HITS=0
DIFF_PREVIEW=""
PLANNED_BRANCH=""
if [[ -n "${APP_DIR}" && -d "${APP_DIR}" ]]; then
  SCAN_JSON="$(python3 - "${REPO_ROOT}" "${APP_DIR}" "${FEATURE_NAME}" "${WINNER}" "${SCRIPT_DIR}" <<'PY'
import json, os, sys
repo_root, app_dir, flag, winner, script_dir = sys.argv[1:6]
agent_dir = os.path.join(repo_root, "agent")
if os.path.isdir(os.path.join(agent_dir, "statguard_agent")) and agent_dir not in sys.path:
    sys.path.insert(0, agent_dir)
try:
    from pathlib import Path
    from statguard_agent.janitor import plan_dead_code_cleanup, verify_plan_clears_references
    plan = plan_dead_code_cleanup(Path(app_dir), flag, winner)
    verify_plan_clears_references(plan)
    mod = sorted(plan.modified_files)
    dele = sorted(plan.deleted_files)
    print(json.dumps({
        "cleanup_mode": "statguard_janitor",
        "cleanup_hits": len(mod) + len(dele),
        "modified": mod,
        "deleted": dele,
        "diff": plan.diff_preview,
        "planned_branch": f"chore/retire-{flag.replace('_', '-')}",
    }))
except ImportError:
    sys.path.insert(0, script_dir)
    import _statguard_lib as sg
    sys.argv = ["_statguard_lib.py", "standalone-scan", flag, app_dir, winner]
    sg._cmd_standalone_scan()
PY
)"
  CLEANUP_MODE="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("cleanup_mode") or "manual_diff_only")' "${SCAN_JSON}")"
  CLEANUP_HITS="$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print(int(d.get("cleanup_hits") if d.get("cleanup_hits") is not None else d.get("remaining", 0)))' "${SCAN_JSON}")"
  DIFF_PREVIEW="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("diff") or "")' "${SCAN_JSON}")"
  PLANNED_BRANCH="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("planned_branch") or "")' "${SCAN_JSON}")"
fi

# 4. --dry-run exits cleanly with compact preview and zero mutations (never fabricates branch/PR)
if [[ "${DRY_RUN}" == "true" ]]; then
  APPROVED_DRY="false"
  [[ "${CONFIRM_SET}" == "true" && "${CONFIRM_APPROVE}" == "APPROVE" ]] && APPROVED_DRY="true"
  if [[ "${AS_JSON}" == "true" ]]; then
    python3 -c 'import json,sys; print(json.dumps({"experiment_id":int(sys.argv[1]),"feature":sys.argv[2],"verdict":"SHIP_READY","dry_run":True,"approval_required":not (sys.argv[6]=="true"),"prod_guard_required":sys.argv[7]=="true","winner":sys.argv[3],"cleanup_mode":sys.argv[5],"cleanup_hits":int(sys.argv[4]),"branch":None,"pr_url":None}, separators=(",",":")))' \
      "${EXP_ID}" "${FEATURE_NAME}" "${WINNER}" "${CLEANUP_HITS}" "${CLEANUP_MODE}" "${APPROVED_DRY}" "${PROD_REQUIRED}"
  else
    echo "[dry-run] SHIP_READY: exp=#${EXP_ID} flag=${FEATURE_NAME} winner=${WINNER} cleanup_mode=${CLEANUP_MODE} cleanup_hits=${CLEANUP_HITS} prod_guard=${PROD_REQUIRED} (approval required before live mutation)"
  fi
  exit 0
fi

# 5. Production Environment Guard (must opt in with --allow-prod or STATGUARD_ALLOW_PROD=1)
# WHY: Prevents accidental live-flag mutations on prod/production/live environments even if gated.
if [[ "${PROD_REQUIRED}" == "true" && "${ALLOW_PROD}" != "true" ]]; then
  if [[ "${AS_JSON}" == "true" ]]; then
    python3 -c 'import json,sys; print(json.dumps({"experiment_id":int(sys.argv[1]),"feature":sys.argv[2],"verdict":"SHIP_READY","error":"prod_guard_blocked","environment":sys.argv[3],"hint":"Pass --allow-prod or set STATGUARD_ALLOW_PROD=1"}, separators=(",",":")))' \
      "${EXP_ID}" "${FEATURE_NAME}" "${ENV_NAME}"
  else
    echo "Refused: environment '${ENV_NAME}' matches production guard. Re-run with --allow-prod or STATGUARD_ALLOW_PROD=1." >&${UI_FD}
  fi
  exit 1
fi

# 6. Hard Human-Approval Pause (interactive "APPROVE" or explicit --confirm-approve APPROVE)
# WHY: Agents may evaluate and preview diffs, but shipping/archiving flags requires explicit human sign-off.
if [[ "${CONFIRM_SET}" == "true" ]]; then
  if [[ "${CONFIRM_APPROVE}" != "APPROVE" ]]; then
    if [[ "${AS_JSON}" == "true" ]]; then
      python3 -c 'import json,sys; print(json.dumps({"experiment_id":int(sys.argv[1]),"feature":sys.argv[2],"verdict":"SHIP_READY","approved":False,"winner":sys.argv[3]}, separators=(",",":")))' \
        "${EXP_ID}" "${FEATURE_NAME}" "${WINNER}"
    else
      echo "Aborted (expected exact 'APPROVE'). Zero changes applied." >&${UI_FD}
    fi
    exit 3
  fi
else
  {
    HUMAN_ARGS=(--experiment-id "${EXP_ID}" --env-key "${ENV_KEY}" --mode "${STATGUARD_MODE}" --repo-root "${REPO_ROOT}" --no-refresh)
    "${SCRIPT_DIR}/evaluate_gate.sh" "${HUMAN_ARGS[@]}" || true
    echo ""
    echo "Planned Ship & Cleanup:"
    echo "  Experiment #${EXP_ID} (${FEATURE_NAME}) -> promote '${WINNER}', archive flag, cleanup=${CLEANUP_MODE}${PLANNED_BRANCH:+ (branch '${PLANNED_BRANCH}')}"
    if [[ -n "${DIFF_PREVIEW}" ]]; then
      echo ""
      echo "${DIFF_PREVIEW}"
    fi
    echo ""
    printf 'Type APPROVE to ship winner and clean up flag: '
  } >&${UI_FD}

  IFS= read -r CONFIRM_INPUT || CONFIRM_INPUT=""
  CONFIRM_INPUT="${CONFIRM_INPUT%$'\r'}"
  if [[ "${CONFIRM_INPUT}" != "APPROVE" ]]; then
    if [[ "${AS_JSON}" == "true" ]]; then
      python3 -c 'import json,sys; print(json.dumps({"experiment_id":int(sys.argv[1]),"feature":sys.argv[2],"verdict":"SHIP_READY","approved":False,"winner":sys.argv[3]}, separators=(",",":")))' \
        "${EXP_ID}" "${FEATURE_NAME}" "${WINNER}"
    else
      echo "Aborted by operator (expected exact 'APPROVE'). Zero changes applied." >&${UI_FD}
    fi
    exit 3
  fi
fi

# 7. Capture Pre-Write Snapshot & Print 1-Line Rollback Command BEFORE any mutation
# WHY: If complete/ or --archive fails mid-flight or the rollout must be reverted later, the
# operator has an exact pre-mutation Flagsmith state snapshot (no secrets) and a 1-line CLI undo.
EXP_DETAIL_JSON="$(statguard_exec_flagsmith api "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/" --json)"
PROJECT_ID="$(python3 -c 'import json,os,sys; env=json.loads(sys.argv[1]) or {}; exp=json.loads(sys.argv[2]) or {}; print(env.get("project") or exp.get("project") or os.environ.get("FLAGSMITH_PROJECT_ID") or "")' "${ENV_PROJ_JSON}" "${EXP_DETAIL_JSON}")"
FEATURE_ID="$(python3 -c 'import json,sys; f=(json.loads(sys.argv[1]) or {}).get("feature"); print(f.get("id") if isinstance(f, dict) else (f if isinstance(f, int) else ""))' "${EXP_DETAIL_JSON}")"

FEATURE_DETAIL_JSON="{}"
FEATURE_CLI_GET=""
if [[ -n "${PROJECT_ID}" && -n "${FEATURE_ID}" ]]; then
  set +e
  FEATURE_DETAIL_JSON="$(statguard_exec_flagsmith api "api/v1/projects/${PROJECT_ID}/features/${FEATURE_ID}/" --json 2>/dev/null)"
  [[ $? -ne 0 || -z "${FEATURE_DETAIL_JSON}" ]] && FEATURE_DETAIL_JSON="{}"
  FEATURE_CLI_GET="$(statguard_exec_flagsmith feature get "${FEATURE_NAME}" -p "${PROJECT_ID}" --json 2>/dev/null)"
  [[ $? -ne 0 ]] && FEATURE_CLI_GET=""
  set -e
fi

SNAP_DIR="${STATGUARD_SNAPSHOT_DIR:-${REPO_ROOT}/.statguard/snapshots}"
SNAP_META="$(python3 "${SCRIPT_DIR}/_statguard_lib.py" write-snapshot \
  "${SNAP_DIR}" "${EXP_ID}" "${FEATURE_NAME}" "${PROJECT_ID}" "${FLAGSMITH_ADMIN_API_URL}" \
  "${ENV_PROJ_JSON}" "${EXP_DETAIL_JSON}" "${FEATURE_DETAIL_JSON}" "${FEATURE_CLI_GET}")"
SNAPSHOT_PATH="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["snapshot_path"])' "${SNAP_META}")"
ROLLBACK_CMD="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["rollback_command"])' "${SNAP_META}")"

{
  echo "Pre-write snapshot: ${SNAPSHOT_PATH}"
  echo "Rollback command:   ${ROLLBACK_CMD}"
} >&${UI_FD}

# 8. Execute Flagsmith mutations strictly via official `flagsmith` CLI (`--json --jq`)
if [[ "${WINNER}" != "control" && -z "${WINNER_ID}" ]]; then
  echo "Error: cannot resolve rollout_variant ID for winning variant '${WINNER}'." >&2
  exit 1
fi

COMPLETE_BODY="$(python3 -c 'import json,sys; wid=sys.argv[1]; b={"rollout_decision":"variant","rollout_variant":int(wid)} if wid else {"rollout_decision":"control"}; print(json.dumps(b))' "${WINNER_ID}")"
COMPLETE_RES="$(printf '%s' "${COMPLETE_BODY}" | statguard_exec_flagsmith api \
  "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/complete/" \
  -X POST --input - --json --jq '{id,status,rollout_decision,rollout_variant}')"

# WHY: `flagsmith v2.0.0 feature update --archive --json` writes `✓ Updated feature ...` to stderr
# and returns `"is_archived": null` in stdout, so we isolate stderr, check exit code, and verify
# `is_archived == true` via feature API readback (falling back to explicit PATCH if needed).
ARCHIVE_METHOD="cli"
ARCHIVE_VERIFIED="false"
ARCH_TMP_OUT="$(mktemp)"
ARCH_TMP_ERR="$(mktemp)"
trap 'rm -f "${ARCH_TMP_OUT}" "${ARCH_TMP_ERR}"' EXIT

set +e
ARCHIVE_ARGS=(feature update "${FEATURE_NAME}" --archive --yes --json)
[[ -n "${PROJECT_ID}" ]] && ARCHIVE_ARGS+=(-p "${PROJECT_ID}")
statguard_exec_flagsmith "${ARCHIVE_ARGS[@]}" >"${ARCH_TMP_OUT}" 2>"${ARCH_TMP_ERR}"
ARCHIVE_RC=$?
set -e

ARCHIVE_OUT="$(cat "${ARCH_TMP_OUT}")"
ARCHIVE_ERR="$(cat "${ARCH_TMP_ERR}")"
rm -f "${ARCH_TMP_OUT}" "${ARCH_TMP_ERR}"

if [[ ${ARCHIVE_RC} -eq 0 && "${ARCHIVE_ERR}" != *"Error:"* ]]; then
  if [[ -n "${PROJECT_ID}" && -n "${FEATURE_ID}" ]]; then
    set +e
    READBACK_JSON="$(statguard_exec_flagsmith api "api/v1/projects/${PROJECT_ID}/features/${FEATURE_ID}/" --json --jq '{id,name,is_archived}' 2>/dev/null)"
    READBACK_RC=$?
    set -e
    if [[ ${READBACK_RC} -eq 0 ]]; then
      IS_ARCHIVED="$(python3 -c 'import json,sys; print("true" if json.loads(sys.argv[1]).get("is_archived") is True else "false")' "${READBACK_JSON}" 2>/dev/null || echo "false")"
      [[ "${IS_ARCHIVED}" == "true" ]] && ARCHIVE_VERIFIED="true"
    fi
  else
    # Without feature ID readback, rely on CLI exit code 0 without Error: stderr
    ARCHIVE_VERIFIED="false"
  fi
fi

if [[ "${ARCHIVE_RC}" -ne 0 || "${ARCHIVE_ERR}" == *"Error:"* || ( -n "${PROJECT_ID}" && -n "${FEATURE_ID}" && "${ARCHIVE_VERIFIED}" != "true" ) ]]; then
  if [[ -n "${PROJECT_ID}" && -n "${FEATURE_ID}" ]]; then
    PATCH_RES="$(printf '{"is_archived":true}' | statguard_exec_flagsmith api \
      "api/v1/projects/${PROJECT_ID}/features/${FEATURE_ID}/" \
      -X PATCH --input - --json --jq '{id,name,is_archived}')"
    IS_ARCHIVED="$(python3 -c 'import json,sys; print("true" if json.loads(sys.argv[1]).get("is_archived") is True else "false")' "${PATCH_RES}" 2>/dev/null || echo "false")"
    if [[ "${IS_ARCHIVED}" != "true" ]]; then
      READBACK_JSON="$(statguard_exec_flagsmith api "api/v1/projects/${PROJECT_ID}/features/${FEATURE_ID}/" --json --jq '{id,name,is_archived}')"
      IS_ARCHIVED="$(python3 -c 'import json,sys; print("true" if json.loads(sys.argv[1]).get("is_archived") is True else "false")' "${READBACK_JSON}" 2>/dev/null || echo "false")"
    fi
    if [[ "${IS_ARCHIVED}" != "true" ]]; then
      echo "Error: feature '${FEATURE_NAME}' readback shows is_archived != true after archive attempt." >&2
      exit 1
    fi
    ARCHIVE_METHOD="cli_api_patch"
    ARCHIVE_VERIFIED="true"
  else
    echo "Error: failed to archive feature '${FEATURE_NAME}' via Flagsmith CLI: ${ARCHIVE_ERR}" >&2
    exit 1
  fi
fi

# 9. Optional Dead-Code Cleanup + Build/Test + Git Branch/PR (NEVER lie about branch/PR in standalone mode)
CLEANUP_STATUS="skipped_no_app_dir"
CLEANUP_MODE="manual_diff_only"
BRANCH_NAME=""
COMMIT_SHA=""
PR_URL=""
REMAINING_REFS=0

if [[ -n "${APP_DIR}" && -d "${APP_DIR}" ]]; then
  CLEANUP_OUT="$(python3 - "${REPO_ROOT}" "${APP_DIR}" "${EXP_ID}" "${FEATURE_NAME}" "${WINNER}" "${WINNER_ID}" "${EVAL_JSON}" "${BASE_BRANCH}" "${SKIP_PR}" "${SCRIPT_DIR}" <<'PY'
import json, os, sys
repo_root, app_dir, exp_id, flag, winner, winner_id_s, eval_json_s, base_branch, skip_pr_s, script_dir = sys.argv[1:11]
skip_pr = skip_pr_s == "true"
winner_id = int(winner_id_s) if winner_id_s else None
eval_data = json.loads(eval_json_s)

agent_dir = os.path.join(repo_root, "agent")
if os.path.isdir(os.path.join(agent_dir, "statguard_agent")) and agent_dir not in sys.path:
    sys.path.insert(0, agent_dir)

try:
    from pathlib import Path
    from statguard_agent.janitor import (
        apply_dead_code_cleanup,
        create_cleanup_branch_and_pr,
        plan_dead_code_cleanup,
        run_app_build_and_tests,
        verify_plan_clears_references,
    )
    from statguard_agent.models import EvaluationReport, MetricEvaluation, Verdict

    def _to_metrics(items):
        out = []
        for m in items:
            out.append(MetricEvaluation(
                metric_id=int(m.get("metric_id") or 0),
                name=m["name"],
                control_n=int(m["control_n"]),
                control_rate=float(m.get("control_rate") or 0.0),
                variant_n=int(m["variant_n"]),
                variant_rate=float(m.get("variant_rate") or 0.0),
                lift=m.get("lift"),
                ci_low=m.get("ci_low"),
                ci_high=m.get("ci_high"),
                chance_to_win=m.get("chance_to_win"),
                additional_sessions_needed_per_arm=m.get("additional_sessions_needed_per_arm"),
            ))
        return out

    report = EvaluationReport(
        experiment_id=int(exp_id),
        feature_name=flag,
        verdict=Verdict(eval_data["verdict"]),
        srm_p_value=eval_data.get("srm_p_value"),
        winning_variant=winner,
        winning_variant_id=winner_id,
        goal_metrics=_to_metrics(eval_data.get("goal_metrics") or []),
        guardrail_metrics=_to_metrics(eval_data.get("guardrail_metrics") or []),
        reasons=list(eval_data.get("reasons") or []),
    )
    plan = plan_dead_code_cleanup(Path(app_dir), flag, winner)
    verify_plan_clears_references(plan)
    remaining = apply_dead_code_cleanup(plan)
    build_ok, tests_ok = run_app_build_and_tests(Path(app_dir))
    branch_name, commit_sha, pr_url, _ = create_cleanup_branch_and_pr(
        repo_root=Path(repo_root),
        report=report,
        plan=plan,
        base_branch=base_branch,
        skip_pr=skip_pr,
        dry_run=False,
    )
    print(json.dumps({
        "status": "cleaned",
        "cleanup_mode": "statguard_janitor",
        "remaining": remaining,
        "build_ok": build_ok,
        "tests_ok": tests_ok,
        "branch": branch_name or None,
        "commit_sha": commit_sha or None,
        "pr_url": pr_url or None,
    }))
except ImportError:
    sys.path.insert(0, script_dir)
    import _statguard_lib as sg
    sys.argv = ["_statguard_lib.py", "standalone-scan", flag, app_dir, winner]
    sg._cmd_standalone_scan()
PY
)"
  CLEANUP_STATUS="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["status"])' "${CLEANUP_OUT}")"
  CLEANUP_MODE="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("cleanup_mode") or "manual_diff_only")' "${CLEANUP_OUT}")"
  REMAINING_REFS="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["remaining"])' "${CLEANUP_OUT}")"
  BRANCH_NAME="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("branch") or "")' "${CLEANUP_OUT}")"
  COMMIT_SHA="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("commit_sha") or "")' "${CLEANUP_OUT}")"
  PR_URL="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("pr_url") or "")' "${CLEANUP_OUT}")"

  # Verify reported git branch actually exists in repo_root when claimed
  if [[ -n "${BRANCH_NAME}" ]]; then
    if ! git -C "${REPO_ROOT}" rev-parse --verify "${BRANCH_NAME}" >/dev/null 2>&1; then
      BRANCH_NAME=""
      COMMIT_SHA=""
    fi
  fi
fi

if [[ "${AS_JSON}" == "true" ]]; then
  python3 -c 'import json,sys; print(json.dumps({"experiment_id":int(sys.argv[1]),"feature":sys.argv[2],"verdict":"SHIP_READY","approved":True,"prod_guard_required":sys.argv[10]=="true","allow_prod":sys.argv[11]=="true","snapshot_path":sys.argv[12],"rollback_command":sys.argv[13],"winner":sys.argv[3],"completed":True,"archived":True,"archive_verified":sys.argv[14]=="true","archive_method":sys.argv[4],"cleanup_mode":sys.argv[15],"cleanup_status":sys.argv[5],"remaining_refs":int(sys.argv[6]),"branch":sys.argv[7] or None,"commit_sha":sys.argv[8] or None,"pr_url":sys.argv[9] or None}, separators=(",",":")))' \
    "${EXP_ID}" "${FEATURE_NAME}" "${WINNER}" "${ARCHIVE_METHOD}" "${CLEANUP_STATUS}" "${REMAINING_REFS}" "${BRANCH_NAME}" "${COMMIT_SHA}" "${PR_URL}" "${PROD_REQUIRED}" "${ALLOW_PROD}" "${SNAPSHOT_PATH}" "${ROLLBACK_CMD}" "${ARCHIVE_VERIFIED}" "${CLEANUP_MODE}"
else
  echo "Shipped '${WINNER}' (experiment #${EXP_ID} completed, flag '${FEATURE_NAME}' archived via ${ARCHIVE_METHOD}, verified=${ARCHIVE_VERIFIED}, cleanup_mode=${CLEANUP_MODE}, status=${CLEANUP_STATUS}, branch='${BRANCH_NAME:-none}')."
  if [[ -n "${PR_URL}" ]]; then
    echo "Created PR: ${PR_URL}"
  fi
fi
