#!/usr/bin/env bash
# Gated Flagsmith experiment completion, flag archival, optional dead-code cleanup, and PR creation.
# Uses official `flagsmith` CLI (`--json --jq`) and strictly requires human APPROVE before any mutation.
# Exit codes: 0 (success/dry-run), 2 (gate blocked), 3 (human aborted), 1 (error).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_env.sh
source "${SCRIPT_DIR}/_env.sh"

usage() {
  cat <<'EOF'
Usage: ship_and_clean.sh [OPTIONS]

Evaluate Flagsmith gates, pause for human APPROVE, complete winner via `flagsmith api`,
archive flag via `flagsmith feature update --archive`, and optionally clean dead code / open PR.

Options:
  --experiment-id ID       Experiment ID (default: $FLAGSMITH_EXPERIMENT_ID or 1)
  --repo-root PATH         Repository root (default: detected repo root)
  --app-dir PATH           Optional app/source directory to scan/clean (default: <repo-root>/app if present)
  --env-key KEY            Flagsmith environment key (default: $FLAGSMITH_ENVIRONMENT_KEY)
  --mode MODE              cloud | sandbox (auto-detected when unset)
  --flag NAME              Feature flag name for --scan-only (default: workspace_onboarding_mode)
  --scan-only              Scan target directory for flag references without mutating anything
  --no-refresh             Skip POST .../results/refresh/ and read cached results
  --skip-pr                Commit cleanup locally without calling `gh pr create`
  --dry-run                Preview planned mutations in compact JSON/text without mutating anything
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
CONFIRM_APPROVE=""
CONFIRM_SET="false"
BASE_BRANCH="main"
AS_JSON="false"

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
    python3 - "${FLAG_NAME}" "${SCAN_TARGET}" "${AS_JSON}" <<'PY'
import json, os, sys
flag, target, as_json = sys.argv[1], sys.argv[2], sys.argv[3] == "true"
hits = []
skip = {"node_modules", "dist", "build", ".git", ".venv", "__pycache__", ".pytest_cache"}
for root, dirs, files in os.walk(target):
    dirs[:] = sorted(d for d in dirs if d not in skip)
    for fn in sorted(files):
        p = os.path.join(root, fn)
        try:
            with open(p, encoding="utf-8", errors="ignore") as f:
                for i, ln in enumerate(f, 1):
                    if flag in ln:
                        hits.append({"file": os.path.relpath(p, target), "line": i})
        except OSError:
            pass
if as_json:
    print(json.dumps({"flag_name": flag, "search_path": target, "total_hits": len(hits), "hits": hits[:20]}, separators=(",", ":")))
else:
    print(f"Dead-code scan for '{flag}' in {target}: {len(hits)} hit(s)")
    for h in hits[:20]:
        print(f"  {h['file']}:{h['line']}")
PY
  fi
  exit $?
fi

EXP_ID="${EXP_ID:-${FLAGSMITH_EXPERIMENT_ID:-1}}"
ENV_KEY="$(statguard_resolve_env_key "${ENV_KEY_ARG}")"

# 1. Always enforce statistical gates first (cannot be bypassed by APPROVE)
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

# 2. Extract winning variant, feature name, project/feature IDs via Flagsmith CLI --json --jq
FEATURE_NAME="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["feature_name"])' "${EVAL_JSON}")"
WINNER="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1]).get("winning_variant") or "")' "${EVAL_JSON}")"
WINNER_ID="$(python3 -c 'import json,sys; v=json.loads(sys.argv[1]).get("winning_variant_id"); print("" if v is None else v)' "${EVAL_JSON}")"
BRANCH_NAME="chore/retire-${FEATURE_NAME//_/-}"

if [[ -z "${WINNER}" ]]; then
  echo "Error: experiment is SHIP_READY but no winning variant could be resolved." >&2
  exit 1
fi

# 3. Preview optional dead-code cleanup plan
CLEANUP_HITS=0
MODIFIED_FILES="[]"
DELETED_FILES="[]"
DIFF_PREVIEW=""
if [[ -n "${APP_DIR}" && -d "${APP_DIR}" ]]; then
  SCAN_JSON="$(python3 - "${REPO_ROOT}" "${APP_DIR}" "${FEATURE_NAME}" "${WINNER}" <<'PY'
import json, os, sys
repo_root, app_dir, flag, winner = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
agent_dir = os.path.join(repo_root, "agent")
if os.path.isdir(os.path.join(agent_dir, "statguard_agent")) and agent_dir not in sys.path:
    sys.path.insert(0, agent_dir)
try:
    from statguard_agent.janitor import plan_dead_code_cleanup, verify_plan_clears_references
    plan = plan_dead_code_cleanup(app_dir, flag, winner)
    verify_plan_clears_references(plan)
    mod = sorted(plan.modified_files)
    dele = sorted(plan.deleted_files)
    print(json.dumps({"hits": len(mod) + len(dele), "modified": mod, "deleted": dele, "diff": plan.diff_preview}))
except Exception:
    skip = {"node_modules", "dist", "build", ".git", ".venv", "__pycache__", ".pytest_cache"}
    files_hit = set()
    hits = 0
    for root, dirs, files in os.walk(app_dir):
        dirs[:] = sorted(d for d in dirs if d not in skip)
        for fn in sorted(files):
            p = os.path.join(root, fn)
            try:
                with open(p, encoding="utf-8", errors="ignore") as f:
                    for ln in f:
                        if flag in ln:
                            hits += 1
                            files_hit.add(os.path.relpath(p, app_dir))
            except OSError:
                pass
    print(json.dumps({"hits": hits, "modified": sorted(files_hit), "deleted": [], "diff": ""}))
PY
)"
  CLEANUP_HITS="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["hits"])' "${SCAN_JSON}")"
  MODIFIED_FILES="$(python3 -c 'import json,sys; print(json.dumps(json.loads(sys.argv[1])["modified"]))' "${SCAN_JSON}")"
  DELETED_FILES="$(python3 -c 'import json,sys; print(json.dumps(json.loads(sys.argv[1])["deleted"]))' "${SCAN_JSON}")"
  DIFF_PREVIEW="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["diff"])' "${SCAN_JSON}")"
fi

# 4. --dry-run exits cleanly with compact preview and zero mutations
if [[ "${DRY_RUN}" == "true" ]]; then
  APPROVED_DRY="false"
  [[ "${CONFIRM_SET}" == "true" && "${CONFIRM_APPROVE}" == "APPROVE" ]] && APPROVED_DRY="true"
  if [[ "${AS_JSON}" == "true" ]]; then
    python3 -c 'import json,sys; print(json.dumps({"experiment_id":int(sys.argv[1]),"feature":sys.argv[2],"verdict":"SHIP_READY","dry_run":True,"approval_required":not (sys.argv[6]=="true"),"winner":sys.argv[3],"cleanup_hits":int(sys.argv[4]),"branch":sys.argv[5]}, separators=(",",":")))' \
      "${EXP_ID}" "${FEATURE_NAME}" "${WINNER}" "${CLEANUP_HITS}" "${BRANCH_NAME}" "${APPROVED_DRY}"
  else
    echo "[dry-run] SHIP_READY: exp=#${EXP_ID} flag=${FEATURE_NAME} winner=${WINNER} cleanup_hits=${CLEANUP_HITS} branch=${BRANCH_NAME} (approval required before live mutation)"
  fi
  exit 0
fi

# 5. Hard Human-Approval Pause (interactive "APPROVE" or explicit --confirm-approve APPROVE)
UI_FD=1
[[ "${AS_JSON}" == "true" ]] && UI_FD=2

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
    echo "  Experiment #${EXP_ID} (${FEATURE_NAME}) -> promote '${WINNER}', archive flag, branch '${BRANCH_NAME}'"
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

# 6. Execute Flagsmith mutations strictly via official `flagsmith` CLI (`--json --jq`)
ENV_PROJ_JSON="$(statguard_exec_flagsmith api "api/v1/environments/${ENV_KEY}/" --json --jq '{project: (.project.id? // .project)}')"
EXP_FEAT_JSON="$(statguard_exec_flagsmith api "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/" --json --jq '{feature: (.feature.id? // .feature)}')"
PROJECT_ID="$(python3 -c 'import json,os,sys; print(json.loads(sys.argv[1]).get("project") or os.environ.get("FLAGSMITH_PROJECT_ID") or "")' "${ENV_PROJ_JSON}")"
FEATURE_ID="$(python3 -c 'import json,sys; f=json.loads(sys.argv[1]).get("feature"); print(f if isinstance(f, int) else "")' "${EXP_FEAT_JSON}")"

COMPLETE_BODY="$(python3 -c 'import json,sys; wid=sys.argv[1]; b={"rollout_decision":"variant","rollout_variant":int(wid)} if wid else {"rollout_decision":"control"}; print(json.dumps(b))' "${WINNER_ID}")"
COMPLETE_RES="$(printf '%s' "${COMPLETE_BODY}" | statguard_exec_flagsmith api \
  "api/v1/environments/${ENV_KEY}/experiments/${EXP_ID}/complete/" \
  -X POST --input - --json --jq '{id,status,rollout_decision,rollout_variant}')"

ARCHIVE_METHOD="cli"
set +e
ARCHIVE_ARGS=(feature update "${FEATURE_NAME}" --archive --yes --json --jq '{id,name,is_archived}')
[[ -n "${PROJECT_ID}" ]] && ARCHIVE_ARGS+=(-p "${PROJECT_ID}")
ARCHIVE_RES="$(statguard_exec_flagsmith "${ARCHIVE_ARGS[@]}" 2>/dev/null)"
ARCHIVE_RC=$?
set -e

if [[ ${ARCHIVE_RC} -ne 0 ]]; then
  if [[ -n "${PROJECT_ID}" && -n "${FEATURE_ID}" ]]; then
    ARCHIVE_RES="$(printf '{"is_archived":true}' | statguard_exec_flagsmith api \
      "api/v1/projects/${PROJECT_ID}/features/${FEATURE_ID}/" \
      -X PATCH --input - --json --jq '{id,name,is_archived}')"
    ARCHIVE_METHOD="cli_api_patch"
  else
    echo "Error: failed to archive feature '${FEATURE_NAME}' via Flagsmith CLI." >&2
    exit 1
  fi
fi

# 7. Optional Dead-Code Cleanup + Build/Test + Git Branch/PR
CLEANUP_STATUS="skipped_no_app_dir"
COMMIT_SHA=""
PR_URL=""
REMAINING_REFS=0
if [[ -n "${APP_DIR}" && -d "${APP_DIR}" ]]; then
  CLEANUP_OUT="$(python3 - "${REPO_ROOT}" "${APP_DIR}" "${EXP_ID}" "${FEATURE_NAME}" "${WINNER}" "${WINNER_ID}" "${EVAL_JSON}" "${BASE_BRANCH}" "${SKIP_PR}" <<'PY'
import json, os, shutil, subprocess, sys
repo_root, app_dir, exp_id, flag, winner, winner_id_s, eval_json_s, base_branch, skip_pr_s = sys.argv[1:10]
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
        "remaining": remaining,
        "build_ok": build_ok,
        "tests_ok": tests_ok,
        "branch": branch_name,
        "commit_sha": commit_sha or "",
        "pr_url": pr_url or "",
    }))
except ImportError:
    # Portable fallback without statguard_agent installed: verify package.json if present & report scan
    remaining = 0
    skip_dirs = {"node_modules", "dist", "build", ".git", ".venv", "__pycache__"}
    for root, dirs, files in os.walk(app_dir):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs)
        for fn in sorted(files):
            p = os.path.join(root, fn)
            try:
                with open(p, encoding="utf-8", errors="ignore") as f:
                    for ln in f:
                        if flag in ln:
                            remaining += 1
            except OSError:
                pass
    print(json.dumps({
        "status": "scanned_portable",
        "remaining": remaining,
        "build_ok": None,
        "tests_ok": None,
        "branch": f"chore/retire-{flag.replace('_', '-')}",
        "commit_sha": "",
        "pr_url": "",
    }))
PY
)"
  CLEANUP_STATUS="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["status"])' "${CLEANUP_OUT}")"
  REMAINING_REFS="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["remaining"])' "${CLEANUP_OUT}")"
  COMMIT_SHA="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["commit_sha"])' "${CLEANUP_OUT}")"
  PR_URL="$(python3 -c 'import json,sys; print(json.loads(sys.argv[1])["pr_url"])' "${CLEANUP_OUT}")"
fi

if [[ "${AS_JSON}" == "true" ]]; then
  python3 -c 'import json,sys; print(json.dumps({"experiment_id":int(sys.argv[1]),"feature":sys.argv[2],"verdict":"SHIP_READY","approved":True,"winner":sys.argv[3],"completed":True,"archived":True,"archive_method":sys.argv[4],"cleanup_status":sys.argv[5],"remaining_refs":int(sys.argv[6]),"branch":sys.argv[7],"commit_sha":sys.argv[8] or None,"pr_url":sys.argv[9] or None}, separators=(",",":")))' \
    "${EXP_ID}" "${FEATURE_NAME}" "${WINNER}" "${ARCHIVE_METHOD}" "${CLEANUP_STATUS}" "${REMAINING_REFS}" "${BRANCH_NAME}" "${COMMIT_SHA}" "${PR_URL}"
else
  echo "Shipped '${WINNER}' (experiment #${EXP_ID} completed, flag '${FEATURE_NAME}' archived via ${ARCHIVE_METHOD}, cleanup=${CLEANUP_STATUS}, branch='${BRANCH_NAME}')."
  if [[ -n "${PR_URL}" ]]; then
    echo "Created PR: ${PR_URL}"
  fi
fi
