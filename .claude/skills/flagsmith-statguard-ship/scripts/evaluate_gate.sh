#!/usr/bin/env bash
# Evaluate Bayesian credible interval, SRM, minimum data floor, and guardrail gates
# using official `flagsmith api ... --json --jq` + portable Python stdlib math.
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
  --mode MODE          cloud | sandbox (auto-detected when unset)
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
    status,
    feature: (.feature.id? // .feature),
    feature_name: (.feature.name? // .feature_name),
    rollout_variant,
    experiment_rollout,
    metrics: [.metrics[]? | {metric, expected_direction}]
  }')"

METRICS_JSON="$(statguard_exec_flagsmith api \
  "api/v1/environments/${ENV_KEY}/experiment-metrics/" \
  --json --jq '(.results // .) | [.[]? | {id, name, aggregation, direction, event: .definition.event}]')"

PROJECT_ID="$(python3 -c 'import json,os,sys; e=json.loads(sys.argv[1]); env=json.loads(sys.argv[2]); print(e.get("project") or os.environ.get("FLAGSMITH_PROJECT_ID") or "")' "${ENV_JSON}" "${EXP_JSON}")"
FEATURE_ID="$(python3 -c 'import json,sys; e=json.loads(sys.argv[1]); f=e.get("feature"); print(f if isinstance(f, int) else "")' "${EXP_JSON}")"

FEATURE_JSON="{}"
MV_JSON="[]"
if [[ -n "${PROJECT_ID}" && -n "${FEATURE_ID}" ]]; then
  set +e
  FEATURE_JSON="$(statguard_exec_flagsmith api \
    "api/v1/projects/${PROJECT_ID}/features/${FEATURE_ID}/" \
    --json --jq '{id, name, multivariate_options: [.multivariate_options[]? | {id, key, string_value, value}]}' 2>/dev/null)"
  [[ $? -ne 0 || -z "${FEATURE_JSON}" ]] && FEATURE_JSON="{}"
  HAS_MV="$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print("1" if d.get("multivariate_options") else "0")' "${FEATURE_JSON}" 2>/dev/null || echo "0")"
  if [[ "${HAS_MV}" == "0" ]]; then
    MV_JSON="$(statguard_exec_flagsmith api \
      "api/v1/projects/${PROJECT_ID}/features/${FEATURE_ID}/mv-options/" \
      --json --jq '(.results // .) | [.[]? | {id, key, string_value, value}]' 2>/dev/null || echo "[]")"
    [[ -z "${MV_JSON}" ]] && MV_JSON="[]"
  fi
  set -e
fi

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
    srm_p_value: .results.payload.srm_p_value,
    metrics: [
      .results.payload.metrics[]? | {
        metric_id,
        variants: ((.variants // {}) | with_entries(.value |= {n, sum})),
        inference: ((.inference // {}) | with_entries(.value |= {lift, ci_low, ci_high, chance_to_win}))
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
python3 - <<'PY'
import json
import math
import os
import sys
from statistics import NormalDist

Z_95 = 1.959963984540054
MIN_ID = int(os.environ.get("STATGUARD_MIN_IDENTITIES", "50"))
MIN_CONV = int(os.environ.get("STATGUARD_MIN_CONVERSIONS", "5"))
MIN_CTW = float(os.environ.get("STATGUARD_MIN_CHANCE_TO_WIN", "0.95"))
SRM_ALPHA = float(os.environ.get("STATGUARD_SRM_ALPHA", "0.001"))
STD_NORM = NormalDist()

exp = json.loads(os.environ["STATGUARD_EVAL_EXP"])
catalog = json.loads(os.environ["STATGUARD_EVAL_METRICS"])
feat = json.loads(os.environ["STATGUARD_EVAL_FEATURE"] or "{}")
mv_opts = json.loads(os.environ["STATGUARD_EVAL_MV"] or "[]")
res = json.loads(os.environ["STATGUARD_EVAL_RESULTS"])
rate_limited = os.environ.get("STATGUARD_EVAL_RATE_LIMITED") == "1"
as_json = os.environ.get("STATGUARD_EVAL_AS_JSON") == "true"

def r3(v):
    return None if v is None else round(float(v), 3)

def est_addl(c_n, c_rate, v_n, v_rate, lift, ci_low, ci_high, ctw):
    if lift is None or c_n <= 0 or v_n <= 0:
        return None
    if ci_low is not None and ci_low > 0 and ctw is not None and ctw >= MIN_CTW:
        return 0
    if lift <= 0:
        return None
    se_obs = None
    if ci_low is not None and ci_high is not None and ci_high > ci_low:
        se_obs = (ci_high - ci_low) / (2.0 * Z_95)
    elif c_rate > 0:
        ratio = v_rate / c_rate
        var_t = v_rate * max(0.0, 1.0 - v_rate) / v_n
        var_c = (ratio ** 2) * c_rate * max(0.0, 1.0 - c_rate) / c_n
        se_obs = math.sqrt((var_t + var_c) / (c_rate ** 2))
    if not se_obs or se_obs <= 0:
        return None
    z_req = max(Z_95, STD_NORM.inv_cdf(MIN_CTW))
    se_tgt = lift / z_req
    if se_tgt <= 0 or se_obs <= se_tgt:
        return 0
    scale = (se_obs / se_tgt) ** 2
    return max(1, int(math.ceil(((c_n + v_n) / 2.0) * (scale - 1.0))))

def norm_dir(exp_dir, met_dir):
    raw = (exp_dir or met_dir or "increase").strip().lower()
    return "not_increase" if raw in ("not_increase", "down", "decrease") else "increase"

variant_ids = {}
options = list(feat.get("multivariate_options") or []) + list(mv_opts or [])
rollout = exp.get("experiment_rollout") or {}
for item in rollout.get("multivariate_feature_state_values") or []:
    opt = item.get("multivariate_feature_option")
    if isinstance(opt, dict):
        options.append(opt)
for opt in options:
    oid = opt.get("id")
    if isinstance(oid, int):
        for k in ("key", "string_value", "value"):
            val = opt.get(k)
            if isinstance(val, str) and val:
                variant_ids.setdefault(val, oid)

cat_by_id = {m["id"]: m for m in catalog if isinstance(m.get("id"), int)}
specs = []
for item in exp.get("metrics") or []:
    raw_m = item.get("metric")
    if isinstance(raw_m, dict):
        mid = int(raw_m["id"])
        cat_by_id.setdefault(mid, raw_m)
    else:
        mid = int(raw_m)
    mdef = cat_by_id.get(mid, {})
    name = mdef.get("event") or (mdef.get("definition") or {}).get("event") or mdef.get("name") or f"metric_{mid}"
    agg = (mdef.get("aggregation") or "occurrence").lower()
    specs.append((mid, name, norm_dir(item.get("expected_direction"), mdef.get("direction")), agg))

raw_metrics = res.get("metrics") or []
res_by_id = {int(m["metric_id"]): m for m in raw_metrics if m.get("metric_id") is not None}
if not specs and raw_metrics:
    for m in raw_metrics:
        mid = int(m["metric_id"])
        mdef = cat_by_id.get(mid, {})
        name = mdef.get("event") or (mdef.get("definition") or {}).get("event") or mdef.get("name") or f"metric_{mid}"
        agg = (mdef.get("aggregation") or "occurrence").lower()
        specs.append((mid, name, norm_dir(None, mdef.get("direction")), agg))

goal_ids = {mid for mid, _, d, _ in specs if d == "increase"}
candidates = set()
cand = None
best_score = (-math.inf, -math.inf)
for m in raw_metrics:
    mid = m.get("metric_id")
    for vk in (m.get("variants") or {}):
        if vk != "control":
            candidates.add(vk)
    if not goal_ids or mid in goal_ids:
        for vk, inf in (m.get("inference") or {}).items():
            if vk == "control" or not isinstance(inf, dict):
                continue
            ctw = float(inf["chance_to_win"]) if inf.get("chance_to_win") is not None else -1.0
            lft = float(inf["lift"]) if inf.get("lift") is not None else -1.0
            if (ctw, lft) > best_score:
                best_score = (ctw, lft)
                cand = vk
if cand is None:
    cand = sorted(candidates)[0] if candidates else (next(iter(variant_ids)) if variant_ids else None)

cand_id = variant_ids.get(cand) if cand else None
srm_p = res.get("srm_p_value")
feature_name = feat.get("name") or exp.get("feature_name") or "unknown_feature"

goals, guardrails = [], []
collecting, guard_reasons, inconc, warnings = [], [], [], []
if rate_limited:
    warnings.append("refresh_429_cached")
if not specs:
    collecting.append("no_metrics")

for mid, mname, d, agg in specs:
    mr = res_by_id.get(mid, {})
    vs = mr.get("variants") or {}
    infs = mr.get("inference") or {}
    cs = vs.get("control") or {}
    c_n, c_sum = int(cs.get("n") or 0), float(cs.get("sum") or 0.0)
    c_rate = (c_sum / c_n) if c_n > 0 else 0.0
    tv = (vs.get(cand) if cand else None) or {}
    v_n, v_sum = int(tv.get("n") or 0), float(tv.get("sum") or 0.0)
    v_rate = (v_sum / v_n) if v_n > 0 else 0.0
    inf = infs.get(cand) if cand else None
    if isinstance(inf, dict):
        lift = float(inf["lift"]) if inf.get("lift") is not None else None
        ci_lo = float(inf["ci_low"]) if inf.get("ci_low") is not None else None
        ci_hi = float(inf["ci_high"]) if inf.get("ci_high") is not None else None
        ctw = float(inf["chance_to_win"]) if inf.get("chance_to_win") is not None else None
    else:
        lift = ci_lo = ci_hi = ctw = None

    addl = est_addl(c_n, c_rate, v_n, v_rate, lift, ci_lo, ci_hi, ctw) if d == "increase" else None
    entry = {
        "name": mname,
        "control_n": c_n,
        "variant_n": v_n,
        "lift": r3(lift),
        "ci_low": r3(ci_lo),
        "ci_high": r3(ci_hi),
        "chance_to_win": r3(ctw),
    }
    if addl is not None and addl > 0:
        entry["additional_sessions_needed_per_arm"] = addl

    low = []
    if c_n < MIN_ID or v_n < MIN_ID:
        low.append(f"n={c_n}/{v_n}<{MIN_ID}")
    if agg == "occurrence" and (c_sum < MIN_CONV or v_sum < MIN_CONV):
        low.append(f"conv={int(c_sum)}/{int(v_sum)}<{MIN_CONV}")
    if inf is None or ci_lo is None or ctw is None:
        low.append("inf=null")
    if low:
        collecting.append(f"{mname}: {','.join(low)}")

    if d == "increase":
        goals.append((entry, c_rate, v_rate, addl))
        if not low and (ci_lo <= 0 or ctw < MIN_CTW):
            hint = f"; +{addl}/arm" if addl else ""
            inconc.append(f"{mname} CI [{ci_lo*100:+.1f}%,{ci_hi*100:+.1f}%] win={ctw*100:.1f}%{hint}")
    else:
        guardrails.append((entry, c_rate, v_rate, addl))
        if not low:
            alpha = round(1.0 - MIN_CTW, 6)
            if ci_lo > 0 or ctw < alpha:
                guard_reasons.append(f"{mname} regressed: lift={lift*100:+.1f}% CI [{ci_lo*100:+.1f}%,{ci_hi*100:+.1f}%] win={ctw*100:.1f}%")

if srm_p is not None and float(srm_p) < SRM_ALPHA:
    verdict = "BLOCKED_SRM"
    reasons = [f"srm_p={float(srm_p):.4g}<{SRM_ALPHA}"] + guard_reasons + inconc
elif collecting:
    verdict = "BLOCKED_COLLECTING_DATA"
    reasons = collecting
elif guard_reasons:
    verdict = "BLOCKED_GUARDRAIL"
    reasons = guard_reasons + inconc
elif inconc or not goals:
    verdict = "BLOCKED_INCONCLUSIVE"
    reasons = inconc or ["no_goal_metrics"]
else:
    verdict = "SHIP_READY"
    reasons = ["all_gates_passed"]

exit_code = 0 if verdict == "SHIP_READY" else 2

if as_json:
    out = {
        "experiment_id": int(exp["id"]),
        "feature_name": feature_name,
        "verdict": verdict,
        "srm_p_value": r3(srm_p),
        "winning_variant": cand,
        "winning_variant_id": cand_id,
        "goal_metrics": [g[0] for g in goals],
        "guardrail_metrics": [g[0] for g in guardrails],
        "reasons": reasons,
    }
    if warnings:
        out["warnings"] = warnings
    print(json.dumps(out, separators=(",", ":")))
else:
    def pct(v, signed=False):
        return "n/a" if v is None else (f"{v*100:+.1f}%" if signed else f"{v*100:.1f}%")
    lines = [
        f"=== StatGuard Evaluation: Experiment #{exp['id']} ({feature_name}) ===",
        f"Verdict:          {verdict}",
        f"Candidate/Winner: {cand or 'n/a'} (option_id={cand_id})",
        f"SRM p-value:      {r3(srm_p) if srm_p is not None else 'n/a'}",
        "",
        "Metrics:",
    ]
    for label, group in (("GOAL", goals), ("GUARDRAIL", guardrails)):
        for entry, c_r, v_r, addl in group:
            ci_s = f"[{pct(entry['ci_low'], True)}, {pct(entry['ci_high'], True)}]" if entry["ci_low"] is not None else "[n/a]"
            extra = f", +{addl} sessions/arm needed" if addl else ""
            lines.append(
                f"  - [{label}] {entry['name']}: control={pct(c_r)} (n={entry['control_n']}), "
                f"variant={pct(v_r)} (n={entry['variant_n']}), lift={pct(entry['lift'], True)}, "
                f"95% CI={ci_s}, win_prob={pct(entry['chance_to_win'])}{extra}"
            )
    if reasons:
        lines.extend(["", "Decision Reasons:", *[f"  * {r}" for r in reasons]])
    if warnings:
        lines.extend(["", "Warnings:", *[f"  ! {w}" for w in warnings]])
    print("\n".join(lines))

sys.exit(exit_code)
PY
rc=$?
set -e
exit "${rc}"
