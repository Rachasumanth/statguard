#!/usr/bin/env python3
"""Portable stdlib-only helper library for Flagsmith StatGuard skill scripts.

Provides:
- Unicode sanitization/fencing for untrusted Flagsmith names/hypotheses
- Canonical sample-variance (1/(n-1)) Bayesian/Welch & SRM math (OSS inference: null fallback)
- Flagsmith API direct HTTP fallback for non-dotted OSS Api-Key tokens when CLI v2 rejects them
- Pre-write snapshot & rollback formatting, prod-env detection, and standalone manual cleanup scan
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from statistics import NormalDist
from typing import Any

Z_95 = 1.959963984540054
STD_NORM = NormalDist()
PROD_RE = re.compile(r"(?:^|[^a-z0-9])(prod|production|live)(?:$|[^a-z0-9])", re.IGNORECASE)
_AUTH_SECRET_RE = re.compile(r"((?:Api-Key|Bearer|Token)\s+)[^\s\"']+", re.IGNORECASE)


def sanitize_untrusted_text(value: Any, *, max_len: int = 200) -> str:
    """Strip invisible/BiDi/control Unicode chars (Cf/Cc except space) and bound length."""
    if value is None:
        return ""
    text = str(value)
    cleaned: list[str] = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat in ("Cf", "Cc", "Cs"):
            if ch in ("\t", "\n", "\r"):
                cleaned.append(" ")
            continue
        cleaned.append(ch)
    collapsed = " ".join("".join(cleaned).split())
    if len(collapsed) > max_len:
        collapsed = collapsed[: max_len - 3] + "..."
    return collapsed


def fence_untrusted_text(value: Any, label: str = "untrusted_flagsmith_text", *, max_len: int = 200) -> str:
    """Wrap sanitized external Flagsmith metadata in explicit boundary tags."""
    safe = sanitize_untrusted_text(value, max_len=max_len)
    safe = safe.replace("<", "&lt;").replace(">", "&gt;")
    return f"<{label}>{safe}</{label}>"


def is_prod_environment(env_name: str | None) -> bool:
    """Return True if environment name indicates production/live."""
    if not env_name:
        return False
    return bool(PROD_RE.search(sanitize_untrusted_text(env_name, max_len=120)))


def r3(val: float | None) -> float | None:
    return None if val is None else round(float(val), 3)


def r6(val: float | None) -> float | None:
    return None if val is None else round(float(val), 6)


def wilson_hilferty_p_value(statistic: float, degrees_of_freedom: int) -> float:
    """Wilson-Hilferty cube-root normal approximation for chi-squared survival (df > 100)."""
    if statistic <= 0.0 or degrees_of_freedom <= 0:
        return 1.0
    k = float(degrees_of_freedom)
    term = 2.0 / (9.0 * k)
    z = ((statistic / k) ** (1.0 / 3.0) - (1.0 - term)) / math.sqrt(term)
    return max(0.0, min(1.0, 1.0 - STD_NORM.cdf(z)))


def chi_squared_survival(statistic: float, degrees_of_freedom: int) -> float:
    """Exact chi-squared survival for integer df (erfc for df=1, series <=100, WH >100)."""
    if statistic <= 0.0 or degrees_of_freedom <= 0:
        return 1.0
    if degrees_of_freedom == 1:
        return max(0.0, min(1.0, math.erfc(math.sqrt(statistic / 2.0))))
    if degrees_of_freedom > 100:
        return wilson_hilferty_p_value(statistic, degrees_of_freedom)
    y = statistic / 2.0
    if degrees_of_freedom % 2:
        a = 0.5
        survival = math.erfc(math.sqrt(y))
    else:
        a = 1.0
        survival = math.exp(-y)
    while a + 1.0 <= degrees_of_freedom / 2.0:
        survival += math.exp(a * math.log(y) - y - math.lgamma(a + 1.0))
        a += 1.0
    return max(0.0, min(1.0, survival))


def compute_srm_p_value(observed: list[int], expected_shares: list[float]) -> float | None:
    """Chi-squared SRM p-value matching Flagsmith stats engine (min 100 total)."""
    total = sum(observed)
    if (
        total < 100
        or len(observed) < 2
        or len(observed) != len(expected_shares)
        or any(s <= 0 for s in expected_shares)
    ):
        return None
    share_sum = float(sum(expected_shares))
    if share_sum <= 0:
        return None
    # Normalize rollout weights so uneven percentages (e.g. 33/33/33) still form a valid distribution.
    norm_shares = (
        [float(s) / share_sum for s in expected_shares]
        if abs(share_sum - 1.0) > 1e-6
        else [float(s) for s in expected_shares]
    )
    stat = sum(
        (obs - total * share) ** 2 / (total * share)
        for obs, share in zip(observed, norm_shares)
    )
    return chi_squared_survival(stat, len(observed) - 1)


def _effective_sum_squares(n: int, total_sum: float, sum_sq: float | None, aggregation: str) -> float | None:
    """Return explicit sum_squares, or binary identity sum_squares == sum for occurrence metrics."""
    if sum_sq is not None:
        return float(sum_sq)
    if aggregation == "occurrence" and 0.0 <= total_sum <= float(n):
        return float(total_sum)
    return None


def compute_local_inference(
    *,
    c_n: int,
    c_sum: float,
    c_sum_sq: float | None,
    v_n: int,
    v_sum: float,
    v_sum_sq: float | None,
    aggregation: str,
    direction: str,
    min_identities: int = 50,
    min_conversions: int = 5,
) -> dict[str, float] | None:
    """Compute Bayesian delta-method relative lift, 95% CI, and chance_to_win using 1/(n-1).

    WHY: Self-hosted Flagsmith OSS without a managed warehouse returns `inference: null` (even when
    raw counts `n`, `sum`, `sum_squares` are present). This stdlib fallback reproduces Flagsmith's
    exact unbiased sample-variance math so OSS gating works with zero external dependencies.
    """
    agg_norm = aggregation.strip().lower()
    is_up = direction.strip().lower() not in ("down", "not_increase", "decrease")
    if c_n < max(2, min_identities) or v_n < max(2, min_identities):
        return None
    if agg_norm == "occurrence" and (c_sum < min_conversions or v_sum < min_conversions):
        return None

    c_mean = c_sum / c_n
    v_mean = v_sum / v_n
    if c_mean <= 0:
        return None

    c_ssq = _effective_sum_squares(c_n, c_sum, c_sum_sq, agg_norm)
    v_ssq = _effective_sum_squares(v_n, v_sum, v_sum_sq, agg_norm)
    if c_ssq is None or v_ssq is None:
        return None

    c_var = max(0.0, (c_ssq - (c_sum ** 2) / c_n) / (c_n - 1))
    v_var = max(0.0, (v_ssq - (v_sum ** 2) / v_n) / (v_n - 1))
    lift = (v_mean - c_mean) / c_mean
    se = math.sqrt((v_var / v_n) / (c_mean ** 2) + ((v_mean ** 2) * (c_var / c_n)) / (c_mean ** 4))

    if se <= 0:
        p_pos = 0.5 if lift == 0 else float(lift > 0)
        ctw = p_pos if is_up else (1.0 - p_pos)
        return {"lift": lift, "ci_low": lift, "ci_high": lift, "chance_to_win": ctw}

    ci_low = lift - Z_95 * se
    ci_high = lift + Z_95 * se
    p_pos = STD_NORM.cdf(lift / se)
    ctw = p_pos if is_up else (1.0 - p_pos)
    return {
        "lift": lift,
        "ci_low": ci_low,
        "ci_high": ci_high,
        "chance_to_win": ctw,
    }


def estimate_additional_sessions(
    *,
    c_n: int,
    c_rate: float,
    v_n: int,
    v_rate: float,
    lift: float | None,
    ci_low: float | None,
    ci_high: float | None,
    ctw: float | None,
    min_ctw: float = 0.95,
) -> int | None:
    """Estimate additional sessions per arm needed for 95% CI lower bound > 0 (unbiased n-1)."""
    if lift is None or c_n < 2 or v_n < 2:
        return None
    if ci_low is not None and ci_low > 0 and ctw is not None and ctw >= min_ctw:
        return 0
    if lift <= 0:
        return None
    se_obs = None
    if ci_low is not None and ci_high is not None and ci_high > ci_low:
        se_obs = (ci_high - ci_low) / (2.0 * Z_95)
    elif c_rate > 0:
        ratio = v_rate / c_rate
        var_t = v_rate * max(0.0, 1.0 - v_rate) / (v_n - 1)
        var_c = (ratio ** 2) * c_rate * max(0.0, 1.0 - c_rate) / (c_n - 1)
        se_obs = math.sqrt((var_t + var_c) / (c_rate ** 2))
    if not se_obs or se_obs <= 0:
        return None
    z_req = max(Z_95, STD_NORM.inv_cdf(min_ctw))
    se_tgt = lift / z_req
    if se_tgt <= 0 or se_obs <= se_tgt:
        return 0
    scale = (se_obs / se_tgt) ** 2
    return max(1, int(math.ceil(((c_n + v_n) / 2.0) * (scale - 1.0))))


def normalize_direction(exp_dir: str | None, met_dir: str | None) -> str:
    raw = (exp_dir or met_dir or "increase").strip().lower()
    return "not_increase" if raw in ("not_increase", "down", "decrease") else "increase"


def extract_variant_ids(
    exp: dict[str, Any],
    feat: dict[str, Any] | None = None,
    mv_opts: list[dict[str, Any]] | None = None,
) -> dict[str, int]:
    variant_ids: dict[str, int] = {}
    options: list[dict[str, Any]] = []
    if feat and isinstance(feat.get("multivariate_options"), list):
        options.extend(feat["multivariate_options"])
    if mv_opts:
        options.extend(mv_opts)
    rollout = exp.get("experiment_rollout") or {}
    for item in rollout.get("multivariate_feature_state_values") or []:
        if isinstance(item, dict):
            opt = item.get("multivariate_feature_option")
            if isinstance(opt, dict):
                options.append(opt)
    for opt in options:
        if not isinstance(opt, dict):
            continue
        oid = opt.get("id")
        if isinstance(oid, int):
            for k in ("key", "string_value", "value"):
                val = opt.get(k)
                if isinstance(val, str) and val:
                    variant_ids.setdefault(val, oid)
    return variant_ids


def expected_shares_from_rollout(
    exp: dict[str, Any],
    variant_ids: dict[str, int],
) -> dict[str, float]:
    rollout = exp.get("experiment_rollout") or {}
    mv_allocs = rollout.get("multivariate_feature_state_values") or []
    id_to_key = {oid: key for key, oid in variant_ids.items()}
    shares: dict[str, float] = {}
    allocated = 0.0
    for item in mv_allocs:
        if not isinstance(item, dict):
            continue
        pct = float(item.get("percentage_allocation") or 0.0)
        opt_ref = item.get("multivariate_feature_option")
        vkey = None
        if isinstance(opt_ref, int):
            vkey = id_to_key.get(opt_ref)
        elif isinstance(opt_ref, dict):
            oid = opt_ref.get("id")
            vkey = opt_ref.get("key") or opt_ref.get("string_value") or (id_to_key.get(oid) if isinstance(oid, int) else None)
        if vkey:
            shares[vkey] = pct / 100.0
            allocated += pct
    if shares and 0.0 < allocated <= 100.0:
        ctrl_pct = max(0.0, 100.0 - allocated)
        if ctrl_pct > 0.0:
            shares["control"] = ctrl_pct / 100.0
        return shares
    return {}


def _loads_dict(raw: str | None) -> dict[str, Any]:
    """Parse JSON safely as a dict even if the endpoint returned `null`, empty, or non-object."""
    if not raw or not raw.strip():
        return {}
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {}


def _loads_list(raw: str | None) -> list[Any]:
    """Parse JSON safely as a list even if the endpoint returned `null`, empty, or non-array."""
    if not raw or not raw.strip():
        return []
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, list) else []


def _cmd_http_api() -> int:
    """Direct HTTP fallback when FLAGSMITH_AUTH_SCHEME=api-key and token lacks '.' (rejected by CLI v2)."""
    import argparse

    p = argparse.ArgumentParser()
    p.add_argument("path")
    p.add_argument("-X", "--method", default="GET")
    p.add_argument("--input", dest="input_arg", default=None)
    p.add_argument("--jq", default=None)
    p.add_argument("--json", action="store_true")
    p.add_argument("--api-url", required=True)
    p.add_argument("--sdk", action="store_true")
    args, _ = p.parse_known_args(sys.argv[2:])

    base = args.api_url.rstrip("/")
    rel = args.path.lstrip("/")
    url = f"{base}/{rel}"
    data = None
    headers = {"Accept": "application/json"}
    if args.sdk:
        env_key = os.environ.get("_SG_ENV_KEY", "")
        if env_key:
            headers["X-Environment-Key"] = env_key
    else:
        token = os.environ.get("_SG_TOKEN", "")
        scheme = os.environ.get("_SG_SCHEME", "Api-Key")
        if token:
            headers["Authorization"] = f"{scheme} {token}"

    if args.input_arg is not None:
        raw_body = sys.stdin.read() if args.input_arg == "-" else Path(args.input_arg).read_text(encoding="utf-8")
        data = raw_body.encode("utf-8")
        headers["Content-Type"] = "application/json"
        if args.method == "GET":
            args.method = "POST"

    req = urllib.request.Request(url, data=data, headers=headers, method=args.method.upper())
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body_text = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        err_body = _AUTH_SECRET_RE.sub(r"\1<REDACTED>", err_body)
        sys.stderr.write(f"Error: HTTP {exc.code} on {args.method} {rel}: {err_body[:300]}\n")
        return 1
    except Exception as exc:
        sys.stderr.write(f"Error: request failed on {args.method} {rel}: {exc}\n")
        return 1

    if args.jq:
        if not body_text.strip():
            # Match `flagsmith v2.0.0 --json --jq` behavior on empty responses instead of returning "".
            sys.stderr.write("Error: response is not JSON, cannot apply --jq: unexpected end of JSON input\n")
            return 1
        jq_proc = subprocess.run(["jq", "-c", args.jq], input=body_text, text=True, capture_output=True)
        if jq_proc.returncode != 0:
            sys.stderr.write(jq_proc.stderr)
            return jq_proc.returncode
        sys.stdout.write(jq_proc.stdout)
        return 0
    if body_text:
        sys.stdout.write(body_text if body_text.endswith("\n") else body_text + "\n")
    return 0


def _cmd_check_json() -> int:
    """Normalize check_experiment output and fill OSS local inference if warehouse omitted it."""
    exp = _loads_dict(sys.argv[2])
    catalog = _loads_list(sys.argv[3])
    res = _loads_dict(sys.argv[4])

    cat_by_id = {m["id"]: m for m in catalog if isinstance(m, dict) and isinstance(m.get("id"), int)}
    dirs: dict[int, str] = {}
    aggs: dict[int, str] = {}
    for item in exp.get("metrics") or []:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        mid = int(item["id"])
        mdef = cat_by_id.get(mid, {})
        dirs[mid] = normalize_direction(item.get("dir"), mdef.get("direction"))
        aggs[mid] = (mdef.get("aggregation") or "occurrence").lower()

    srm_p = res.get("srm_p")
    out_metrics = []
    min_id = int(os.environ.get("STATGUARD_MIN_IDENTITIES", "50"))
    min_conv = int(os.environ.get("STATGUARD_MIN_CONVERSIONS", "5"))

    for mr in res.get("metrics") or []:
        if not isinstance(mr, dict) or mr.get("id") is None:
            continue
        mid = int(mr["id"])
        d = dirs.get(mid, "up")
        norm_d = "not_increase" if d in ("down", "not_increase") else "increase"
        short_d = "down" if norm_d == "not_increase" else "up"
        agg = aggs.get(mid, "occurrence")
        variants_raw = mr.get("v") or {}
        inf_raw = mr.get("inf") or {}
        compact_v = {vk: [int(vs.get("n") or 0), round(float(vs.get("sum") or 0), 3)] for vk, vs in variants_raw.items() if isinstance(vs, dict)}
        ctrl = variants_raw.get("control") or {}
        compact_inf: dict[str, Any] = {}
        for vk, vs in variants_raw.items():
            if vk == "control" or not isinstance(vs, dict):
                continue
            raw_i = inf_raw.get(vk)
            if isinstance(raw_i, dict) and raw_i.get("ci_low") is not None and raw_i.get("win_p") is not None:
                i_obj = raw_i
            else:
                local_i = compute_local_inference(
                    c_n=int(ctrl.get("n") or 0),
                    c_sum=float(ctrl.get("sum") or 0.0),
                    c_sum_sq=ctrl.get("sum_squares"),
                    v_n=int(vs.get("n") or 0),
                    v_sum=float(vs.get("sum") or 0.0),
                    v_sum_sq=vs.get("sum_squares"),
                    aggregation=agg,
                    direction=norm_d,
                    min_identities=min_id,
                    min_conversions=min_conv,
                )
                i_obj = {
                    "lift": local_i["lift"],
                    "ci_low": local_i["ci_low"],
                    "ci_high": local_i["ci_high"],
                    "win_p": local_i["chance_to_win"],
                } if local_i else None
            if i_obj is not None:
                compact_inf[vk] = {
                    "lift": r3(i_obj.get("lift")),
                    "ci": [r3(i_obj.get("ci_low")), r3(i_obj.get("ci_high"))],
                    "win_p": r3(i_obj.get("win_p")),
                }
        out_metrics.append({"id": mid, "dir": short_d, "v": compact_v, "inf": compact_inf})

    if srm_p is None and out_metrics:
        first_v = out_metrics[0]["v"]
        if "control" in first_v and len(first_v) >= 2:
            obs = [int(vals[0]) for vals in first_v.values()]
            shares = [1.0 / len(obs)] * len(obs)
            srm_p = compute_srm_p_value(obs, shares)

    payload = {
        "id": exp.get("id"),
        "status": sanitize_untrusted_text(exp.get("status"), max_len=40),
        "srm_p": r3(srm_p),
        "m": out_metrics,
    }
    print(json.dumps(payload, separators=(",", ":")))
    return 0


def _cmd_evaluate_gate() -> int:
    """Evaluate Gates 1-4 (SRM -> Data Floor -> Guardrail -> Superiority) with OSS fallback."""
    min_id = int(os.environ.get("STATGUARD_MIN_IDENTITIES", "50"))
    min_conv = int(os.environ.get("STATGUARD_MIN_CONVERSIONS", "5"))
    min_ctw = float(os.environ.get("STATGUARD_MIN_CHANCE_TO_WIN", "0.95"))
    srm_alpha = float(os.environ.get("STATGUARD_SRM_ALPHA", "0.001"))

    exp = _loads_dict(os.environ.get("STATGUARD_EVAL_EXP"))
    catalog = _loads_list(os.environ.get("STATGUARD_EVAL_METRICS"))
    feat = _loads_dict(os.environ.get("STATGUARD_EVAL_FEATURE"))
    mv_opts = _loads_list(os.environ.get("STATGUARD_EVAL_MV"))
    res = _loads_dict(os.environ.get("STATGUARD_EVAL_RESULTS"))
    rate_limited = os.environ.get("STATGUARD_EVAL_RATE_LIMITED") == "1"
    as_json = os.environ.get("STATGUARD_EVAL_AS_JSON") == "true"

    variant_ids = extract_variant_ids(exp, feat, mv_opts)
    cat_by_id = {m["id"]: m for m in catalog if isinstance(m, dict) and isinstance(m.get("id"), int)}

    specs: list[tuple[int, str, str, str]] = []
    for item in exp.get("metrics") or []:
        if not isinstance(item, dict):
            continue
        raw_m = item.get("metric")
        if raw_m is None:
            continue
        if isinstance(raw_m, dict):
            if raw_m.get("id") is None:
                continue
            mid = int(raw_m["id"])
            cat_by_id.setdefault(mid, raw_m)
        else:
            mid = int(raw_m)
        mdef = cat_by_id.get(mid, {})
        raw_name = mdef.get("event") or (mdef.get("definition") or {}).get("event") or mdef.get("name") or f"metric_{mid}"
        name = sanitize_untrusted_text(raw_name, max_len=120) or f"metric_{mid}"
        agg = (mdef.get("aggregation") or "occurrence").lower()
        specs.append((mid, name, normalize_direction(item.get("expected_direction"), mdef.get("direction")), agg))

    raw_metrics = res.get("metrics") or []
    res_by_id = {int(m["metric_id"]): m for m in raw_metrics if isinstance(m, dict) and m.get("metric_id") is not None}
    if not specs and raw_metrics:
        for m in raw_metrics:
            if not isinstance(m, dict) or m.get("metric_id") is None:
                continue
            mid = int(m["metric_id"])
            mdef = cat_by_id.get(mid, {})
            raw_name = mdef.get("event") or (mdef.get("definition") or {}).get("event") or mdef.get("name") or f"metric_{mid}"
            name = sanitize_untrusted_text(raw_name, max_len=120) or f"metric_{mid}"
            agg = (mdef.get("aggregation") or "occurrence").lower()
            specs.append((mid, name, normalize_direction(None, mdef.get("direction")), agg))

    # Resolve candidate variant across warehouse inference or local fallback
    goal_ids = {mid for mid, _, d, _ in specs if d == "increase"}
    agg_by_id = {mid: agg for mid, _, _, agg in specs}
    dir_by_id = {mid: d for mid, _, d, _ in specs}
    candidates: set[str] = set()
    cand = None
    best_score = (-math.inf, -math.inf)
    for m in raw_metrics:
        if not isinstance(m, dict):
            continue
        mid = m.get("metric_id")
        vs = m.get("variants") or {}
        infs = m.get("inference") or {}
        ctrl = vs.get("control") or {}
        for vk in vs:
            if vk != "control":
                candidates.add(vk)
        if not goal_ids or mid in goal_ids:
            for vk in vs:
                if vk == "control":
                    continue
                inf = infs.get(vk)
                if not isinstance(inf, dict) or inf.get("chance_to_win") is None:
                    v_stats = vs.get(vk) or {}
                    inf = compute_local_inference(
                        c_n=int(ctrl.get("n") or 0),
                        c_sum=float(ctrl.get("sum") or 0.0),
                        c_sum_sq=ctrl.get("sum_squares"),
                        v_n=int(v_stats.get("n") or 0),
                        v_sum=float(v_stats.get("sum") or 0.0),
                        v_sum_sq=v_stats.get("sum_squares"),
                        aggregation=agg_by_id.get(int(mid), "occurrence") if mid is not None else "occurrence",
                        direction=dir_by_id.get(int(mid), "increase") if mid is not None else "increase",
                        min_identities=min_id,
                        min_conversions=min_conv,
                    )
                if isinstance(inf, dict) and inf.get("chance_to_win") is not None:
                    ctw = float(inf["chance_to_win"])
                    lft = float(inf["lift"]) if inf.get("lift") is not None else -1.0
                    if (ctw, lft) > best_score:
                        best_score = (ctw, lft)
                        cand = vk
    if cand is None:
        cand = sorted(candidates)[0] if candidates else (next(iter(variant_ids)) if variant_ids else None)

    cand_id = variant_ids.get(cand) if cand else None
    raw_feat_name = feat.get("name") or exp.get("feature_name") or "unknown_feature"
    feature_name = sanitize_untrusted_text(raw_feat_name, max_len=120) or "unknown_feature"

    srm_p = res.get("srm_p_value")
    srm_source = "flagsmith_warehouse"
    if srm_p is None and raw_metrics and cand:
        first_vs = raw_metrics[0].get("variants") or {}
        shares = expected_shares_from_rollout(exp, variant_ids)
        if shares and all(k in first_vs for k in shares):
            srm_p = compute_srm_p_value([int((first_vs[k] or {}).get("n") or 0) for k in shares], list(shares.values()))
        elif "control" in first_vs and cand in first_vs:
            srm_p = compute_srm_p_value(
                [int((first_vs["control"] or {}).get("n") or 0), int((first_vs[cand] or {}).get("n") or 0)],
                [0.5, 0.5],
            )
        if srm_p is not None:
            srm_source = "local_oss_fallback"

    goals, guardrails = [], []
    collecting, guard_reasons, inconc, warnings = [], [], [], []
    sources_used: set[str] = set()
    if rate_limited:
        warnings.append("refresh_429_cached")
    if srm_source == "local_oss_fallback":
        warnings.append("srm_computed_locally_oss_fallback")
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
        metric_source = "flagsmith_warehouse"
        if isinstance(inf, dict) and inf.get("ci_low") is not None and inf.get("chance_to_win") is not None:
            lift = float(inf["lift"]) if inf.get("lift") is not None else None
            ci_lo = float(inf["ci_low"])
            ci_hi = float(inf["ci_high"]) if inf.get("ci_high") is not None else None
            ctw = float(inf["chance_to_win"])
            sources_used.add("flagsmith_warehouse")
        else:
            local_inf = (
                compute_local_inference(
                    c_n=c_n,
                    c_sum=c_sum,
                    c_sum_sq=cs.get("sum_squares"),
                    v_n=v_n,
                    v_sum=v_sum,
                    v_sum_sq=tv.get("sum_squares"),
                    aggregation=agg,
                    direction=d,
                    min_identities=min_id,
                    min_conversions=min_conv,
                )
                if cand
                else None
            )
            if local_inf is not None:
                lift = local_inf["lift"]
                ci_lo = local_inf["ci_low"]
                ci_hi = local_inf["ci_high"]
                ctw = local_inf["chance_to_win"]
                metric_source = "local_oss_fallback"
                sources_used.add("local_oss_fallback")
            else:
                lift = ci_lo = ci_hi = ctw = None

        addl = estimate_additional_sessions(
            c_n=c_n, c_rate=c_rate, v_n=v_n, v_rate=v_rate,
            lift=lift, ci_low=ci_lo, ci_high=ci_hi, ctw=ctw, min_ctw=min_ctw,
        ) if d == "increase" else None

        entry: dict[str, Any] = {
            "metric_id": mid,
            "name": mname,
            "control_n": c_n,
            "control_rate": r6(c_rate),
            "variant_n": v_n,
            "variant_rate": r6(v_rate),
            "lift": r6(lift),
            "ci_low": r6(ci_lo),
            "ci_high": r6(ci_hi),
            "chance_to_win": r6(ctw),
        }
        if addl is not None and addl > 0:
            entry["additional_sessions_needed_per_arm"] = addl

        low = []
        if c_n < min_id or v_n < min_id:
            low.append(f"n={c_n}/{v_n}<{min_id}")
        if agg == "occurrence" and (c_sum < min_conv or v_sum < min_conv):
            low.append(f"conv={int(c_sum)}/{int(v_sum)}<{min_conv}")
        if ci_lo is None or ctw is None:
            low.append("inf=null")
        if low:
            collecting.append(f"{mname}: {','.join(low)}")
            if d == "not_increase" and (c_n < min_id or v_n < min_id):
                warnings.append(f"guardrail_{mname}_below_floor")

        if d == "increase":
            goals.append((entry, c_rate, v_rate, addl))
            if not low and (ci_lo <= 0 or ctw < min_ctw):
                hint = f"; +{addl}/arm" if addl else ""
                inconc.append(f"{mname} CI [{ci_lo*100:+.1f}%,{ci_hi*100:+.1f}%] win={ctw*100:.1f}%{hint}")
        else:
            guardrails.append((entry, c_rate, v_rate, addl))
            if not low:
                alpha = round(1.0 - min_ctw, 6)
                if ci_lo > 0 or ctw < alpha:
                    guard_reasons.append(f"{mname} regressed: lift={lift*100:+.1f}% CI [{ci_lo*100:+.1f}%,{ci_hi*100:+.1f}%] win={ctw*100:.1f}%")

    if sources_used == {"local_oss_fallback"}:
        inference_source = "local_oss_fallback"
        warnings.append("inference_computed_locally_oss_fallback")
    elif "local_oss_fallback" in sources_used and "flagsmith_warehouse" in sources_used:
        inference_source = "hybrid_warehouse_and_local"
        warnings.append("inference_partially_local_oss_fallback")
    elif "flagsmith_warehouse" in sources_used:
        inference_source = "flagsmith_warehouse"
    else:
        inference_source = "unavailable"

    if srm_p is not None and float(srm_p) < srm_alpha:
        verdict = "BLOCKED_SRM"
        reasons = [f"srm_p={float(srm_p):.4g}<{srm_alpha}"] + guard_reasons + inconc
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
        out: dict[str, Any] = {
            "experiment_id": int(exp.get("id") or 0),
            "feature_name": feature_name,
            "verdict": verdict,
            "srm_p_value": r6(srm_p),
            "winning_variant": sanitize_untrusted_text(cand, max_len=80) if cand else None,
            "winning_variant_id": cand_id,
            "inference_source": inference_source,
            "goal_metrics": [g[0] for g in goals],
            "guardrail_metrics": [g[0] for g in guardrails],
            "reasons": reasons,
        }
        if warnings:
            out["warnings"] = warnings
        print(json.dumps(out, separators=(",", ":")))
    else:
        def pct(v: float | None, signed: bool = False) -> str:
            return "n/a" if v is None else (f"{v*100:+.1f}%" if signed else f"{v*100:.1f}%")
        hyp_fenced = fence_untrusted_text(exp.get("hypothesis") or "", "hypothesis") if exp.get("hypothesis") else ""
        lines = [
            f"=== StatGuard Evaluation: Experiment #{exp.get('id') or 0} ({feature_name}) ===",
            f"Verdict:          {verdict} (source={inference_source})",
            f"Candidate/Winner: {cand or 'n/a'} (option_id={cand_id})",
            f"SRM p-value:      {r6(srm_p) if srm_p is not None else 'n/a'}",
        ]
        if hyp_fenced:
            lines.append(f"Hypothesis:       {hyp_fenced}")
        lines.extend(["", "Metrics:"])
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

    return exit_code


def _cmd_doctor() -> int:
    """Run 7 preflight setup checks (variants, weights, metrics, warehouse, OSS fallback readiness)."""
    env_info = _loads_dict(os.environ.get("STATGUARD_DOC_ENV"))
    exp = _loads_dict(os.environ.get("STATGUARD_DOC_EXP"))
    catalog = _loads_list(os.environ.get("STATGUARD_DOC_METRICS"))
    feat = _loads_dict(os.environ.get("STATGUARD_DOC_FEATURE"))
    mv_opts = _loads_list(os.environ.get("STATGUARD_DOC_MV"))
    wh = _loads_list(os.environ.get("STATGUARD_DOC_WH"))
    res = _loads_dict(os.environ.get("STATGUARD_DOC_RESULTS"))
    as_json = os.environ.get("STATGUARD_DOC_AS_JSON") == "true"
    strict = os.environ.get("STATGUARD_DOC_STRICT") == "true"

    env_name = sanitize_untrusted_text(env_info.get("name") or "unknown", max_len=80)
    prod_guard = is_prod_environment(env_name)
    feature_name = sanitize_untrusted_text(feat.get("name") or exp.get("feature_name") or "unknown", max_len=120)
    exp_status = sanitize_untrusted_text(exp.get("status") or "unknown", max_len=40)

    errors: list[str] = []
    warnings: list[str] = []

    if feat.get("is_archived") is True:
        errors.append("feature_archived")

    options = list(feat.get("multivariate_options") or [])
    if not options and mv_opts:
        options = list(mv_opts)
    # Deduplicate options by id if present
    seen_oids: set[int] = set()
    uniq_opts: list[dict[str, Any]] = []
    for o in options:
        if isinstance(o, dict):
            oid = o.get("id")
            if isinstance(oid, int):
                if oid in seen_oids:
                    continue
                seen_oids.add(oid)
            uniq_opts.append(o)

    if len(uniq_opts) == 0:
        errors.append("missing_multivariate_variations")
    missing_keys = [o for o in uniq_opts if not (isinstance(o.get("key"), str) and o.get("key"))]
    if missing_keys:
        errors.append("missing_variant_keys_for_exposure_attribution")

    rollout = exp.get("experiment_rollout") or {}
    rollout_pct = float(rollout.get("rollout_percentage") if rollout.get("rollout_percentage") is not None else 0.0)
    mv_allocs = rollout.get("multivariate_feature_state_values") or []
    mv_alloc_sum = sum(float(item.get("percentage_allocation") or 0.0) for item in mv_allocs if isinstance(item, dict))
    control_weight = round(max(0.0, 100.0 - mv_alloc_sum), 3)

    if not rollout.get("enabled", True):
        errors.append("experiment_rollout_disabled")
    if rollout_pct <= 0:
        errors.append("zero_rollout_percentage")
    if mv_alloc_sum <= 0:
        errors.append("zero_treatment_weight")
    if mv_alloc_sum >= 100.0:
        errors.append("zero_control_weight")
    if mv_alloc_sum > 100.0:
        errors.append("variant_weights_exceed_100")

    cat_by_id = {m["id"]: m for m in catalog if isinstance(m, dict) and isinstance(m.get("id"), int)}
    goal_count = 0
    guard_count = 0
    for item in exp.get("metrics") or []:
        if not isinstance(item, dict):
            continue
        raw_m = item.get("metric")
        if raw_m is None:
            continue
        if isinstance(raw_m, dict):
            if raw_m.get("id") is None:
                continue
            mid = int(raw_m["id"])
        else:
            mid = int(raw_m)
        mdef = cat_by_id.get(mid, raw_m if isinstance(raw_m, dict) else {})
        d = normalize_direction(item.get("expected_direction"), mdef.get("direction"))
        if d == "increase":
            goal_count += 1
        else:
            guard_count += 1

    if goal_count == 0:
        errors.append("missing_primary_goal_metric")
    if guard_count == 0:
        warnings.append("missing_guardrail_metric")

    wh_statuses = [str(w.get("status") or "").lower() for w in wh if isinstance(w, dict)]
    wh_status = "connected" if "connected" in wh_statuses else (wh_statuses[0] if wh_statuses else "none")

    raw_metrics = res.get("metrics") or []
    has_warehouse_inf = False
    has_raw_counts = False
    has_local_math_ready = False
    for m in raw_metrics:
        vs = m.get("variants") or {}
        infs = m.get("inference") or {}
        if any(isinstance(v, dict) and v.get("ci_low") is not None for v in infs.values()):
            has_warehouse_inf = True
        ctrl = vs.get("control") or {}
        if int(ctrl.get("n") or 0) > 0 and any(vk != "control" and int((vv or {}).get("n") or 0) > 0 for vk, vv in vs.items()):
            has_raw_counts = True
            for vk, vv in vs.items():
                if vk == "control" or not isinstance(vv, dict):
                    continue
                if compute_local_inference(
                    c_n=int(ctrl.get("n") or 0),
                    c_sum=float(ctrl.get("sum") or 0.0),
                    c_sum_sq=ctrl.get("sum_squares"),
                    v_n=int(vv.get("n") or 0),
                    v_sum=float(vv.get("sum") or 0.0),
                    v_sum_sq=vv.get("sum_squares"),
                    aggregation="occurrence",
                    direction="increase",
                    min_identities=2,
                    min_conversions=0,
                ) is not None:
                    has_local_math_ready = True

    if has_warehouse_inf:
        inference_source = "flagsmith_warehouse"
        oss_fallback_ready = True
    elif has_raw_counts and has_local_math_ready:
        inference_source = "local_oss_fallback"
        oss_fallback_ready = True
        warnings.append("inference_null_oss_local_fallback_ready")
    elif not has_raw_counts and wh_status != "connected":
        inference_source = "unavailable"
        oss_fallback_ready = False
        warnings.append("inference_null_no_warehouse_no_counts")
    else:
        inference_source = "collecting"
        oss_fallback_ready = True

    if prod_guard:
        warnings.append("prod_env_requires_allow_prod")

    if errors or (strict and warnings):
        status = "fail"
        rc = 2
    elif warnings:
        status = "warn"
        rc = 0
    else:
        status = "pass"
        rc = 0

    report = {
        "experiment_id": int(exp.get("id") or 0),
        "feature_name": feature_name,
        "env": env_name,
        "prod_guard": prod_guard,
        "status": status,
        "exp_status": exp_status,
        "mv_options": len(uniq_opts),
        "control_weight": control_weight,
        "goal_metrics": goal_count,
        "guardrail_metrics": guard_count,
        "warehouse_status": wh_status,
        "inference_source": inference_source,
        "oss_fallback_ready": oss_fallback_ready,
        "errors": errors,
        "warnings": warnings,
    }
    if as_json:
        print(json.dumps(report, separators=(",", ":")))
    else:
        print(f"=== StatGuard Preflight Doctor: Experiment #{report['experiment_id']} ({feature_name}) ===")
        print(f"Status:        {status.upper()} (env={env_name}, prod_guard={prod_guard})")
        print(f"Experiment:    status={exp_status}, mv_options={len(uniq_opts)}, control_weight={control_weight}%")
        print(f"Metrics:       goal={goal_count}, guardrail={guard_count}")
        print(f"Inference:     warehouse={wh_status}, source={inference_source}, oss_fallback_ready={oss_fallback_ready}")
        if errors:
            print("Errors:")
            for e in errors:
                print(f"  [FAIL] {e}")
        if warnings:
            print("Warnings:")
            for w in warnings:
                print(f"  [WARN] {w}")
    return rc


def _cmd_write_snapshot() -> int:
    """Write pre-mutation Flagsmith snapshot (no secrets) and output snapshot_path + rollback_command."""
    snap_dir = Path(sys.argv[2])
    exp_id = sys.argv[3]
    feature_name = sanitize_untrusted_text(sys.argv[4], max_len=120)
    safe_feat = re.sub(r"[^A-Za-z0-9_.-]+", "_", feature_name) or "feature"
    project_id = sys.argv[5]
    admin_url = sys.argv[6]
    env_info = _loads_dict(sys.argv[7] if len(sys.argv) > 7 else "{}")
    exp_info = _loads_dict(sys.argv[8] if len(sys.argv) > 8 else "{}")
    feat_info = _loads_dict(sys.argv[9] if len(sys.argv) > 9 else "{}")
    cli_get_raw = sys.argv[10] if len(sys.argv) > 10 else ""
    try:
        cli_get = json.loads(cli_get_raw) if cli_get_raw.strip() else None
    except json.JSONDecodeError:
        cli_get = None

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    try:
        snap_dir.mkdir(parents=True, exist_ok=True)
        snap_path = snap_dir / f"exp-{exp_id}-{safe_feat}-{ts}.json"
    except OSError:
        fallback_dir = Path("/tmp/.statguard/snapshots")
        fallback_dir.mkdir(parents=True, exist_ok=True)
        snap_path = fallback_dir / f"exp-{exp_id}-{safe_feat}-{ts}.json"

    proj_flag = f" -p {project_id}" if project_id else ""
    rollback_cmd = f"flagsmith feature update {safe_feat} --unarchive{proj_flag} --api-url {admin_url} --yes"

    payload = {
        "captured_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "admin_api_url": admin_url,
        "experiment_id": int(exp_id),
        "project_id": int(project_id) if project_id.isdigit() else None,
        "environment": {"id": env_info.get("id"), "name": sanitize_untrusted_text(env_info.get("name"), max_len=80)},
        "experiment": exp_info,
        "feature": feat_info,
        "feature_cli_get": cli_get,
        "rollback_command": rollback_cmd,
    }
    snap_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"snapshot_path": str(snap_path), "rollback_command": rollback_cmd}, separators=(",", ":")))
    return 0


def _cmd_standalone_scan() -> int:
    """Scan app/target directory without modifying files or faking git branch/PR."""
    import difflib
    flag, target, winner = sys.argv[2], sys.argv[3], sys.argv[4]
    skip = {"node_modules", "dist", "build", ".git", ".venv", "__pycache__", ".pytest_cache", ".statguard"}
    hits: list[dict[str, Any]] = []
    files_with_hits: set[str] = set()
    diffs: list[str] = []

    for root, dirs, files in os.walk(target):
        dirs[:] = sorted(d for d in dirs if d not in skip)
        for fn in sorted(files):
            p = Path(root) / fn
            rel = os.path.relpath(p, target)
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            lines = text.splitlines(keepends=True)
            for idx, ln in enumerate(lines, 1):
                if flag in ln:
                    hits.append({"file": rel, "line": idx})
                    files_with_hits.add(rel)
            if f"@statguard-flag-select-start: {flag}" in text and winner:
                # Provide non-destructive manual diff preview for StatGuard blocks
                out_lines: list[str] = []
                in_block = False
                cur_variant: str | None = None
                for ln in lines:
                    if f"@statguard-flag-select-start: {flag}" in ln:
                        in_block = True
                        cur_variant = None
                        continue
                    if in_block and f"@statguard-flag-select-end: {flag}" in ln:
                        in_block = False
                        cur_variant = None
                        continue
                    if in_block and "@statguard-flag-variant:" in ln:
                        cur_variant = ln.split("@statguard-flag-variant:", 1)[1].strip().split()[0]
                        continue
                    if in_block and "@statguard-flag-variant-end" in ln:
                        cur_variant = None
                        continue
                    if in_block:
                        if cur_variant == winner:
                            out_lines.append(ln)
                    else:
                        out_lines.append(ln)
                diff = "".join(difflib.unified_diff(lines, out_lines, fromfile=f"a/{rel}", tofile=f"b/{rel}"))
                if diff:
                    diffs.append(diff)

    print(json.dumps({
        "status": "manual_diff_only",
        "cleanup_mode": "manual_diff_only",
        "cleanup_hits": len(hits),
        "remaining": len(hits),
        "modified": sorted(files_with_hits),
        "deleted": [],
        "hits": hits[:20],
        "diff": "\n".join(diffs),
        "branch": None,
        "commit_sha": None,
        "pr_url": None,
    }))
    return 0


def main() -> int:
    if len(sys.argv) < 2:
        return 1
    cmd = sys.argv[1]
    if cmd == "http-api":
        return _cmd_http_api()
    if cmd == "check-json":
        return _cmd_check_json()
    if cmd == "evaluate-gate":
        return _cmd_evaluate_gate()
    if cmd == "doctor":
        return _cmd_doctor()
    if cmd == "write-snapshot":
        return _cmd_write_snapshot()
    if cmd == "standalone-scan":
        return _cmd_standalone_scan()
    if cmd == "sanitize":
        print(sanitize_untrusted_text(sys.argv[2] if len(sys.argv) > 2 else ""))
        return 0
    if cmd == "is-prod":
        print("true" if is_prod_environment(sys.argv[2] if len(sys.argv) > 2 else "") else "false")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
