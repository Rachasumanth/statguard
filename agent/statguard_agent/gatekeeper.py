"""Bayesian Gatekeeper and Preflight Experiment Doctor for StatGuard.

WHY StatGuard exists on top of Flagsmith Experiments:
- **4-Gate Statistical Precedence** (SRM -> Min Data -> Guardrail -> Primary 95% CI):
  1. **Gate 1 (SRM)**: Chi-squared check (`p < 0.001`) halts evaluation immediately when
     traffic split diverges from expected rollout weights (broken SDK bucketing/telemetry).
  2. **Gate 2 (Minimum Data)**: Enforces >=50 identities and >=5 conversions per arm
     (plus finite inference) before any winner claim.
  3. **Gate 4 (Guardrail Safety)**: Lower-is-better guardrails (e.g. `session_reset_or_error`)
     block shipping even when the primary metric wins.
  4. **Gate 3 (Bayesian Mirage Guard)**: Rejects high `chance_to_win` (~80%) when the
     95% credible interval `crosses_zero` (`ci_low <= 0 <= ci_high`), estimating extra sessions.
- **OSS `inference: null` Fallback**: Self-hosted Flagsmith OSS omits warehouse Bayesian
  inference and `srm_p_value`; StatGuard computes exact Welch/delta-method stats locally.
- **Preflight Doctor**: Catches silent setup traps (missing MV `--key`, 0% control weight,
  missing guardrail, unexposed SDK flag, `gojq` bare-array incompatibility) before traffic runs.
"""

from __future__ import annotations

import math
import os
import subprocess
from dataclasses import dataclass
from typing import Any

from .client import FlagsmithClient, StatGuardApiError
from .models import (
    DoctorCheck,
    DoctorReport,
    EvaluationReport,
    MetricEvaluation,
    Verdict,
)
from .security import fence_untrusted_text, sanitize_untrusted_text
from .stats import (
    CONTROL_VARIANT_KEY,
    DEFAULT_MIN_CHANCE_TO_WIN,
    DEFAULT_SRM_ALPHA,
    INFERENCE_SOURCE_OSS_FALLBACK,
    INFERENCE_SOURCE_UNAVAILABLE,
    INFERENCE_SOURCE_WAREHOUSE,
    RESULTS_MIN_CONVERSIONS_PER_VARIANT,
    RESULTS_MIN_IDENTITIES_PER_VARIANT,
    SRM_MIN_TOTAL_IDENTITIES,
    Z_95,
    VariantStats,
    estimate_additional_sessions_per_arm,
    infer_treatment,
    srm_p_value as compute_srm_p_value,
)

DEFAULT_MIN_IDENTITIES = RESULTS_MIN_IDENTITIES_PER_VARIANT
DEFAULT_MIN_CONVERSIONS = RESULTS_MIN_CONVERSIONS_PER_VARIANT

__all__ = [
    "DEFAULT_MIN_CHANCE_TO_WIN",
    "DEFAULT_MIN_CONVERSIONS",
    "DEFAULT_MIN_IDENTITIES",
    "DEFAULT_SRM_ALPHA",
    "GateThresholds",
    "Z_95",
    "estimate_additional_sessions_per_arm",
    "evaluate_experiment",
    "evaluate_experiment_payload",
    "run_doctor",
]


@dataclass(frozen=True)
class GateThresholds:
    """Statistical thresholds configurable via STATGUARD_* environment variables."""

    min_identities: int = DEFAULT_MIN_IDENTITIES
    min_conversions: int = DEFAULT_MIN_CONVERSIONS
    min_chance_to_win: float = DEFAULT_MIN_CHANCE_TO_WIN
    srm_alpha: float = DEFAULT_SRM_ALPHA
    srm_min_total_identities: int = SRM_MIN_TOTAL_IDENTITIES

    @classmethod
    def from_env(cls) -> GateThresholds:
        return cls(
            min_identities=int(os.environ.get("STATGUARD_MIN_IDENTITIES", DEFAULT_MIN_IDENTITIES)),
            min_conversions=int(os.environ.get("STATGUARD_MIN_CONVERSIONS", DEFAULT_MIN_CONVERSIONS)),
            min_chance_to_win=float(
                os.environ.get("STATGUARD_MIN_CHANCE_TO_WIN", DEFAULT_MIN_CHANCE_TO_WIN)
            ),
            srm_alpha=float(os.environ.get("STATGUARD_SRM_ALPHA", DEFAULT_SRM_ALPHA)),
            srm_min_total_identities=int(
                os.environ.get("STATGUARD_SRM_MIN_TOTAL_IDENTITIES", SRM_MIN_TOTAL_IDENTITIES)
            ),
        )


def _extract_project_id(env_data: dict[str, Any], experiment: dict[str, Any]) -> int | None:
    for source in (experiment, env_data):
        proj = source.get("project")
        if isinstance(proj, int):
            return proj
        if isinstance(proj, dict) and isinstance(proj.get("id"), int):
            return proj["id"]
        if isinstance(source.get("project_id"), int):
            return source["project_id"]
    return None


def _extract_feature_id(experiment: dict[str, Any]) -> int | None:
    feat = experiment.get("feature")
    if isinstance(feat, int):
        return feat
    if isinstance(feat, dict) and isinstance(feat.get("id"), int):
        return feat["id"]
    if isinstance(experiment.get("feature_id"), int):
        return experiment["feature_id"]
    return None


def _build_variant_id_map(
    experiment: dict[str, Any],
    feature_detail: dict[str, Any] | None,
    mv_options: list[dict[str, Any]],
) -> tuple[str | None, dict[str, int], dict[int, str]]:
    variant_ids: dict[str, int] = {}
    id_to_key: dict[int, str] = {}
    rollout = experiment.get("experiment_rollout") or {}
    control_val: str | None = None
    fs_val = rollout.get("feature_state_value")
    if isinstance(fs_val, dict):
        raw_val = fs_val.get("value") or fs_val.get("string_value")
        if isinstance(raw_val, str):
            control_val = sanitize_untrusted_text(raw_val)

    options: list[dict[str, Any]] = []
    if feature_detail and isinstance(feature_detail.get("multivariate_options"), list):
        options.extend(feature_detail["multivariate_options"])
    options.extend(mv_options)
    for item in rollout.get("multivariate_feature_state_values") or []:
        opt = item.get("multivariate_feature_option")
        if isinstance(opt, dict):
            options.append(opt)

    for opt in options:
        opt_id = opt.get("id")
        if not isinstance(opt_id, int):
            continue
        for k in ("key", "string_value", "value"):
            v = opt.get(k)
            if isinstance(v, str) and v:
                clean_v = sanitize_untrusted_text(v)
                if clean_v:
                    variant_ids.setdefault(clean_v, opt_id)
                    id_to_key.setdefault(opt_id, clean_v)

    return control_val, variant_ids, id_to_key


def _expected_shares_from_experiment(
    experiment: dict[str, Any],
    id_to_key: dict[int, str],
) -> dict[str, float]:
    rollout = experiment.get("experiment_rollout") or {}
    mv_values = rollout.get("multivariate_feature_state_values") or []
    shares: dict[str, float] = {}
    allocated = 0.0
    for item in mv_values:
        pct_raw = item.get("percentage_allocation")
        if pct_raw is None:
            continue
        pct = float(pct_raw)
        if pct <= 0.0:
            continue
        raw_opt = item.get("multivariate_feature_option")
        opt_key: str | None = None
        if isinstance(raw_opt, dict):
            opt_key = sanitize_untrusted_text(
                raw_opt.get("key") or raw_opt.get("string_value") or raw_opt.get("value")
            )
            if not opt_key and isinstance(raw_opt.get("id"), int):
                opt_key = id_to_key.get(raw_opt["id"])
        elif isinstance(raw_opt, int):
            opt_key = id_to_key.get(raw_opt)
        if not opt_key:
            return {}
        shares[opt_key] = pct / 100.0
        allocated += pct

    if not shares or allocated <= 0.0 or allocated >= 100.0:
        return {}
    shares[CONTROL_VARIANT_KEY] = (100.0 - allocated) / 100.0
    return shares


def _normalize_direction(expected_dir: str | None, metric_dir: str | None) -> str:
    raw = (expected_dir or metric_dir or "increase").strip().lower()
    if raw in ("not_increase", "down", "decrease"):
        return "not_increase"
    return "increase"


def _finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _select_candidate_variant(
    result_metrics: list[dict[str, Any]],
    goal_metric_ids: set[int],
    variant_id_map: dict[str, int],
    metric_meta: dict[int, tuple[str, str]],
) -> str | None:
    """Select the primary candidate variant key (non-'control') across experiment results."""
    candidates: set[str] = set()
    best_key: str | None = None
    best_score = (-math.inf, -math.inf)

    for metric in result_metrics:
        m_id = metric.get("metric_id")
        variants = metric.get("variants") or {}
        inference = metric.get("inference") or {}
        for v_key in variants:
            if v_key != CONTROL_VARIANT_KEY:
                candidates.add(v_key)
        if not goal_metric_ids or m_id in goal_metric_ids:
            for v_key, inf in inference.items():
                if v_key == CONTROL_VARIANT_KEY or not isinstance(inf, dict):
                    continue
                ctw = float(inf["chance_to_win"]) if inf.get("chance_to_win") is not None else -1.0
                lift = float(inf["lift"]) if inf.get("lift") is not None else -1.0
                score = (ctw, lift)
                if score > best_score:
                    best_score = score
                    best_key = v_key

    if best_key is not None:
        return best_key

    # OSS fallback: rank non-control variants using local raw inference if available
    for metric in result_metrics:
        m_id = metric.get("metric_id")
        if goal_metric_ids and m_id not in goal_metric_ids:
            continue
        variants = metric.get("variants") or {}
        c_raw = variants.get(CONTROL_VARIANT_KEY)
        if not isinstance(c_raw, dict):
            continue
        c_vs = VariantStats(
            n=int(c_raw.get("n") or 0),
            sum=float(c_raw.get("sum") or 0.0),
            sum_squares=float(c_raw["sum_squares"]) if c_raw.get("sum_squares") is not None else None,
        )
        agg, exp_dir = metric_meta.get(int(m_id), ("occurrence", "increase")) if m_id is not None else ("occurrence", "increase")
        for v_key, v_raw in variants.items():
            if v_key == CONTROL_VARIANT_KEY or not isinstance(v_raw, dict):
                continue
            v_vs = VariantStats(
                n=int(v_raw.get("n") or 0),
                sum=float(v_raw.get("sum") or 0.0),
                sum_squares=float(v_raw["sum_squares"]) if v_raw.get("sum_squares") is not None else None,
            )
            local_inf = infer_treatment(
                aggregation=agg,
                direction="down" if exp_dir == "not_increase" else "up",
                control=c_vs,
                treatment=v_vs,
                min_identities=2,
                min_conversions=0,
            )
            if local_inf is not None:
                score = (local_inf.chance_to_win, local_inf.lift)
                if score > best_score:
                    best_score = score
                    best_key = v_key

    if best_key is not None:
        return best_key
    if candidates:
        return sorted(candidates)[0]
    if variant_id_map:
        return next(iter(variant_id_map))
    return None


def evaluate_experiment_payload(
    *,
    experiment: dict[str, Any],
    results_envelope: dict[str, Any],
    metrics_catalog: list[dict[str, Any]] | None = None,
    feature_detail: dict[str, Any] | None = None,
    mv_options: list[dict[str, Any]] | None = None,
    project_id: int | None = None,
    environment_id: int | None = None,
    environment_name: str | None = None,
    rate_limited_refresh: bool = False,
    thresholds: GateThresholds | None = None,
) -> EvaluationReport:
    """Evaluate all 4 StatGuard Bayesian gates from Flagsmith API payloads."""
    cfg = thresholds or GateThresholds.from_env()
    exp_id = int(experiment["id"])
    feature_id = _extract_feature_id(experiment)

    raw_feature_name = (
        (feature_detail or {}).get("name")
        or (experiment.get("feature") if isinstance(experiment.get("feature"), dict) else {}).get("name")
        or experiment.get("feature_name")
        or "unknown_feature"
    )
    feature_name = sanitize_untrusted_text(raw_feature_name) or "unknown_feature"
    raw_exp_name = experiment.get("name") or f"Experiment #{exp_id}"
    exp_name = sanitize_untrusted_text(raw_exp_name)
    raw_hypothesis = experiment.get("hypothesis") or ""
    exp_hypothesis = sanitize_untrusted_text(raw_hypothesis)
    clean_env_name = sanitize_untrusted_text(environment_name) if environment_name else None

    control_value, variant_id_map, id_to_key = _build_variant_id_map(
        experiment,
        feature_detail,
        mv_options or [],
    )

    catalog_by_id: dict[int, dict[str, Any]] = {}
    for entry in metrics_catalog or []:
        if isinstance(entry.get("id"), int):
            catalog_by_id[entry["id"]] = entry

    attached_specs: list[tuple[int, str, str, str]] = []
    for item in experiment.get("metrics") or []:
        if not isinstance(item, dict):
            continue
        raw_metric = item.get("metric")
        if raw_metric is None:
            continue
        if isinstance(raw_metric, dict):
            if raw_metric.get("id") is None:
                continue
            m_id = int(raw_metric["id"])
            catalog_by_id.setdefault(m_id, raw_metric)
            m_def = {**catalog_by_id.get(m_id, {}), **raw_metric}
        else:
            m_id = int(raw_metric)
            m_def = catalog_by_id.get(m_id, {})
        raw_m_name = (m_def.get("definition") or {}).get("event") or m_def.get("name") or f"metric_{m_id}"
        event_name = sanitize_untrusted_text(raw_m_name) or f"metric_{m_id}"
        aggregation = (m_def.get("aggregation") or "occurrence").strip().lower()
        exp_dir = _normalize_direction(item.get("expected_direction"), m_def.get("direction"))
        attached_specs.append((m_id, event_name, exp_dir, aggregation))

    results_inner = results_envelope.get("results") if "results" in results_envelope else results_envelope
    payload = (results_inner or {}).get("payload") or {}
    srm_p_value = _finite_float(payload.get("srm_p_value"))
    raw_metrics = payload.get("metrics") or []
    results_by_id: dict[int, dict[str, Any]] = {
        int(m["metric_id"]): m
        for m in raw_metrics
        if isinstance(m, dict) and m.get("metric_id") is not None
    }

    if not attached_specs and raw_metrics:
        for m in raw_metrics:
            if not isinstance(m, dict) or m.get("metric_id") is None:
                continue
            m_id = int(m["metric_id"])
            m_def = catalog_by_id.get(m_id, {})
            raw_m_name = (m_def.get("definition") or {}).get("event") or m_def.get("name") or f"metric_{m_id}"
            event_name = sanitize_untrusted_text(raw_m_name) or f"metric_{m_id}"
            aggregation = (m_def.get("aggregation") or "occurrence").strip().lower()
            exp_dir = _normalize_direction(None, m_def.get("direction"))
            attached_specs.append((m_id, event_name, exp_dir, aggregation))

    goal_ids = {m_id for m_id, _, exp_dir, _ in attached_specs if exp_dir == "increase"}
    metric_meta = {m_id: (agg, exp_dir) for m_id, _, exp_dir, agg in attached_specs}
    candidate_variant = _select_candidate_variant(raw_metrics, goal_ids, variant_id_map, metric_meta)
    candidate_variant_id = variant_id_map.get(candidate_variant) if candidate_variant else None

    warnings: list[str] = []
    if rate_limited_refresh:
        warnings.append("Results refresh endpoint returned 429 Too Many Requests; evaluated cached Flagsmith results.")

    # Local SRM fallback when OSS omits `srm_p_value` but rollout shares & exposure counts exist.
    # Missing arm keys default to 0 observed exposures so 100%-vs-0% bucketing failures are still caught.
    used_srm_fallback = False
    if srm_p_value is None and raw_metrics:
        expected_shares = _expected_shares_from_experiment(experiment, id_to_key)
        first_variants = (raw_metrics[0].get("variants") or {}) if raw_metrics else {}
        if expected_shares and first_variants:
            observed = [max(0, int((first_variants.get(k) or {}).get("n") or 0)) for k in expected_shares]
            local_srm = compute_srm_p_value(
                observed,
                list(expected_shares.values()),
                min_total_identities=cfg.srm_min_total_identities,
            )
            if local_srm is not None:
                srm_p_value = local_srm
                used_srm_fallback = True

    goal_evals: list[MetricEvaluation] = []
    guardrail_evals: list[MetricEvaluation] = []

    collecting_reasons: list[str] = []
    guardrail_reasons: list[str] = []
    inconclusive_reasons: list[str] = []

    used_warehouse = False
    used_oss_fallback = False

    if not attached_specs:
        collecting_reasons.append("Experiment has no metrics attached yet.")

    for m_id, m_name, exp_dir, aggregation in attached_specs:
        m_res = results_by_id.get(m_id, {})
        variants = m_res.get("variants") or {}
        inference_map = m_res.get("inference") or {}

        c_stats = variants.get(CONTROL_VARIANT_KEY) or {}
        c_n = int(c_stats.get("n") or 0)
        c_sum = float(c_stats.get("sum") or 0.0)
        c_ss = float(c_stats["sum_squares"]) if c_stats.get("sum_squares") is not None else None
        c_rate = (c_sum / c_n) if c_n > 0 else 0.0

        v_stats = variants.get(candidate_variant) if candidate_variant else None
        v_stats = v_stats or {}
        v_n = int(v_stats.get("n") or 0)
        v_sum = float(v_stats.get("sum") or 0.0)
        v_ss = float(v_stats["sum_squares"]) if v_stats.get("sum_squares") is not None else None
        v_rate = (v_sum / v_n) if v_n > 0 else 0.0

        inf = inference_map.get(candidate_variant) if (candidate_variant and isinstance(inference_map, dict)) else None
        metric_inf_source = INFERENCE_SOURCE_UNAVAILABLE
        wh_lift = _finite_float(inf.get("lift")) if isinstance(inf, dict) else None
        wh_ci_low = _finite_float(inf.get("ci_low")) if isinstance(inf, dict) else None
        wh_ci_high = _finite_float(inf.get("ci_high")) if isinstance(inf, dict) else None
        wh_ctw = _finite_float(inf.get("chance_to_win")) if isinstance(inf, dict) else None
        if (
            wh_lift is not None
            and wh_ci_low is not None
            and wh_ci_high is not None
            and wh_ctw is not None
        ):
            lift = wh_lift
            ci_low = wh_ci_low
            ci_high = wh_ci_high
            chance_to_win = wh_ctw
            metric_inf_source = INFERENCE_SOURCE_WAREHOUSE
            used_warehouse = True
        else:
            lift = ci_low = ci_high = chance_to_win = None
            # OSS `inference: null` local fallback when sample & conversion floors are met
            local_inf = infer_treatment(
                aggregation=aggregation,
                direction="down" if exp_dir == "not_increase" else "up",
                control=VariantStats(n=c_n, sum=c_sum, sum_squares=c_ss),
                treatment=VariantStats(n=v_n, sum=v_sum, sum_squares=v_ss),
                min_identities=cfg.min_identities,
                min_conversions=cfg.min_conversions,
                inference_source=INFERENCE_SOURCE_OSS_FALLBACK,
            )
            if local_inf is not None:
                lift = local_inf.lift
                ci_low = local_inf.ci_low
                ci_high = local_inf.ci_high
                chance_to_win = local_inf.chance_to_win
                metric_inf_source = INFERENCE_SOURCE_OSS_FALLBACK
                used_oss_fallback = True

        addl_sessions: int | None = None
        if exp_dir == "increase":
            addl_sessions = estimate_additional_sessions_per_arm(
                control_n=c_n,
                control_rate=c_rate,
                variant_n=v_n,
                variant_rate=v_rate,
                lift=lift,
                ci_low=ci_low,
                ci_high=ci_high,
                chance_to_win=chance_to_win,
                min_chance_to_win=cfg.min_chance_to_win,
            )

        metric_eval = MetricEvaluation(
            metric_id=m_id,
            name=m_name,
            control_n=c_n,
            control_rate=c_rate,
            variant_n=v_n,
            variant_rate=v_rate,
            lift=lift,
            ci_low=ci_low,
            ci_high=ci_high,
            chance_to_win=chance_to_win,
            additional_sessions_needed_per_arm=addl_sessions,
            inference_source=metric_inf_source,
            expected_direction=exp_dir,
            control_sum=c_sum,
            variant_sum=v_sum,
        )

        # Gate 2 checks (minimum data floor across every arm & attached metric)
        low_sample_parts: list[str] = []
        if c_n < cfg.min_identities or v_n < cfg.min_identities:
            low_sample_parts.append(
                f"identities control={c_n}, variant={v_n} (min {cfg.min_identities})"
            )
        if aggregation == "occurrence" and (c_sum < cfg.min_conversions or v_sum < cfg.min_conversions):
            low_sample_parts.append(
                f"conversions control={int(c_sum)}, variant={int(v_sum)} (min {cfg.min_conversions})"
            )
        if lift is None or ci_low is None or ci_high is None or chance_to_win is None:
            low_sample_parts.append("Bayesian inference is not yet available (null)")

        if low_sample_parts:
            collecting_reasons.append(f"Metric '{m_name}' still collecting data: {'; '.join(low_sample_parts)}")
            if exp_dir == "not_increase" and (c_n < cfg.min_identities or v_n < cfg.min_identities):
                warnings.append(
                    f"Guardrail '{m_name}' sample counts below minimum floor "
                    f"(control_n={c_n}, variant_n={v_n} < {cfg.min_identities})."
                )

        if exp_dir == "increase":
            goal_evals.append(metric_eval)
            if not low_sample_parts:
                assert ci_low is not None and ci_high is not None and chance_to_win is not None
                if ci_low <= 0 or chance_to_win < cfg.min_chance_to_win:
                    extra_hint = (
                        f"; ~{addl_sessions} additional sessions/arm needed"
                        if addl_sessions is not None
                        else ""
                    )
                    inconclusive_reasons.append(
                        f"95% credible interval [{ci_low * 100:+.1f}%, {ci_high * 100:+.1f}%] "
                        f"for '{m_name}' fails superiority check (<= 0 or win prob "
                        f"{chance_to_win * 100:.1f}% < {cfg.min_chance_to_win * 100:.0f}%)"
                        f"{extra_hint}"
                    )
        else:
            guardrail_evals.append(metric_eval)
            if not low_sample_parts:
                assert ci_low is not None and ci_high is not None and chance_to_win is not None
                guardrail_alpha = round(1.0 - cfg.min_chance_to_win, 6)
                if ci_low > 0 or chance_to_win < guardrail_alpha:
                    assert lift is not None
                    guardrail_reasons.append(
                        f"Guardrail '{m_name}' regressed: lift={lift * 100:+.1f}% "
                        f"95% CI [{ci_low * 100:+.1f}%, {ci_high * 100:+.1f}%], "
                        f"chance_to_win={chance_to_win * 100:.1f}% (< {guardrail_alpha * 100:.0f}%)"
                    )

    if used_oss_fallback or used_srm_fallback:
        warnings.append(
            "Flagsmith /results/ omitted inference; computed local Welch/Bayesian fallback "
            f"(inference_source='{INFERENCE_SOURCE_OSS_FALLBACK}')."
        )

    if used_oss_fallback:
        report_inf_source = INFERENCE_SOURCE_OSS_FALLBACK
    elif used_warehouse:
        report_inf_source = INFERENCE_SOURCE_WAREHOUSE
    else:
        report_inf_source = INFERENCE_SOURCE_UNAVAILABLE

    # Verdict precedence:
    # Gate 1 (SRM) -> Gate 2 (Minimum Data) -> Gate 4 (Guardrail) -> Gate 3 (Primary CI) -> SHIP_READY
    reasons: list[str] = []
    if srm_p_value is not None and float(srm_p_value) < cfg.srm_alpha:
        verdict = Verdict.BLOCKED_SRM
        reasons.append(
            f"Sample Ratio Mismatch detected: srm_p_value={float(srm_p_value):.6g} < {cfg.srm_alpha}"
        )
        reasons.extend(guardrail_reasons)
        reasons.extend(inconclusive_reasons)
    elif collecting_reasons:
        verdict = Verdict.BLOCKED_COLLECTING_DATA
        reasons.extend(collecting_reasons)
    elif guardrail_reasons:
        verdict = Verdict.BLOCKED_GUARDRAIL
        reasons.extend(guardrail_reasons)
        reasons.extend(inconclusive_reasons)
    elif inconclusive_reasons or not goal_evals:
        verdict = Verdict.BLOCKED_INCONCLUSIVE
        reasons.extend(inconclusive_reasons or ["No primary goal metrics found to establish superiority."])
    else:
        verdict = Verdict.SHIP_READY
        primary = goal_evals[0]
        assert primary.lift is not None and primary.ci_low is not None and primary.ci_high is not None and primary.chance_to_win is not None
        reasons.append(
            f"All gates passed: '{primary.name}' lift={primary.lift * 100:+.1f}% "
            f"95% CI [{primary.ci_low * 100:+.1f}%, {primary.ci_high * 100:+.1f}%], "
            f"chance_to_win={primary.chance_to_win * 100:.1f}%, SRM p={srm_p_value}, guardrails healthy."
        )

    variant_keys = sorted(set(variant_id_map.keys()) | ({candidate_variant} if candidate_variant else set()))
    fenced_metadata = {
        "feature_name": fence_untrusted_text(raw_feature_name, field="feature_name"),
        "experiment_name": fence_untrusted_text(raw_exp_name, field="experiment_name"),
        "experiment_hypothesis": fence_untrusted_text(raw_hypothesis, field="hypothesis"),
        "metric_names": [fence_untrusted_text(m_name, field="metric_name") for _, m_name, _, _ in attached_specs],
    }

    return EvaluationReport(
        experiment_id=exp_id,
        feature_name=feature_name,
        verdict=verdict,
        srm_p_value=float(srm_p_value) if srm_p_value is not None else None,
        winning_variant=candidate_variant,
        winning_variant_id=candidate_variant_id,
        goal_metrics=goal_evals,
        guardrail_metrics=guardrail_evals,
        reasons=reasons,
        warnings=warnings,
        inference_source=report_inf_source,
        project_id=project_id,
        feature_id=feature_id,
        control_value=control_value,
        variant_keys=variant_keys,
        experiment_status=experiment.get("status"),
        rate_limited_refresh=rate_limited_refresh,
        environment_id=environment_id if isinstance(environment_id, int) else None,
        environment_name=clean_env_name,
        experiment_name=exp_name,
        experiment_hypothesis=exp_hypothesis,
        fenced_metadata=fenced_metadata,
        feature_archived=bool((feature_detail or {}).get("is_archived", False)),
        rollout_decision=experiment.get("rollout_decision"),
        rollout_variant_id=experiment.get("rollout_variant") if isinstance(experiment.get("rollout_variant"), int) else None,
    )


def evaluate_experiment(
    client: FlagsmithClient,
    experiment_id: int,
    *,
    env_key: str | None = None,
    refresh: bool = True,
    thresholds: GateThresholds | None = None,
) -> EvaluationReport:
    """Fetch Flagsmith experiment metadata & results and run all 4 Bayesian gates."""
    target_env = env_key or client.config.env_key
    env_data = client.get_environment(target_env)
    experiment = client.get_experiment(experiment_id, target_env)
    metrics_catalog = client.list_experiment_metrics(target_env)

    project_id = _extract_project_id(env_data, experiment) or client.config.project_id
    feature_id = _extract_feature_id(experiment)

    feature_detail: dict[str, Any] | None = None
    mv_options: list[dict[str, Any]] = []
    if project_id is not None and feature_id is not None:
        feature_detail = client.get_feature(project_id, feature_id)
        if not feature_detail.get("multivariate_options"):
            mv_options = client.get_mv_options(project_id, feature_id)

    rate_limited = False
    exp_status = str(experiment.get("status") or "").lower()
    if refresh and exp_status != "completed":
        refresh_res = client.refresh_results(experiment_id, target_env)
        rate_limited = refresh_res.rate_limited

    results_envelope = client.get_results(experiment_id, target_env)

    report = evaluate_experiment_payload(
        experiment=experiment,
        results_envelope=results_envelope,
        metrics_catalog=metrics_catalog,
        feature_detail=feature_detail,
        mv_options=mv_options,
        project_id=project_id,
        environment_id=env_data.get("id") if isinstance(env_data.get("id"), int) else None,
        environment_name=env_data.get("name"),
        rate_limited_refresh=rate_limited,
        thresholds=thresholds,
    )
    report.env_raw = env_data
    report.experiment_raw = experiment
    report.feature_raw = feature_detail
    return report


def run_doctor(
    client: FlagsmithClient,
    *,
    experiment_id: int | None = None,
    env_key: str | None = None,
) -> DoctorReport:
    """Preflight Experiment Doctor catching silent Flagsmith setup & telemetry failures."""
    target_env = env_key or client.config.env_key
    checks: list[DoctorCheck] = []

    env_data = client.get_environment(target_env)
    env_name = sanitize_untrusted_text(env_data.get("name")) or None

    experiment: dict[str, Any] | None = None
    resolved_exp_id = experiment_id
    if resolved_exp_id is not None:
        experiment = client.get_experiment(resolved_exp_id, target_env)
    else:
        exps = client.list_experiments(target_env)
        if exps:
            preferred = next((e for e in exps if str(e.get("status") or "").lower() == "running"), exps[0])
            resolved_exp_id = int(preferred["id"])
            experiment = client.get_experiment(resolved_exp_id, target_env)

    metrics_catalog = client.list_experiment_metrics(target_env)
    project_id = _extract_project_id(env_data, experiment or {}) or client.config.project_id
    feature_id = _extract_feature_id(experiment) if experiment else None

    feature_detail: dict[str, Any] | None = None
    mv_options: list[dict[str, Any]] = []
    if project_id is not None and feature_id is not None:
        feature_detail = client.get_feature(project_id, feature_id)
        mv_options = list(feature_detail.get("multivariate_options") or [])
        if not mv_options:
            mv_options = client.get_mv_options(project_id, feature_id)

    raw_feature_name = (
        (feature_detail or {}).get("name")
        or ((experiment or {}).get("feature") if isinstance((experiment or {}).get("feature"), dict) else {}).get("name")
        or (experiment or {}).get("feature_name")
        or ""
    )
    feature_name = sanitize_untrusted_text(raw_feature_name) or None

    # 1. Multivariate options exist & carry explicit keys
    if experiment is None:
        checks.append(
            DoctorCheck(
                name="multivariate_options",
                status="fail",
                message="No Flagsmith experiment found in target environment.",
                fix="Create a multivariate flag and start an experiment in Flagsmith.",
            )
        )
    else:
        _, variant_id_map, _ = _build_variant_id_map(experiment, feature_detail, mv_options)
        keyed_opts = [o for o in mv_options if sanitize_untrusted_text(o.get("key"))]
        if not mv_options and not variant_id_map:
            checks.append(
                DoctorCheck(
                    name="multivariate_options",
                    status="fail",
                    message=f"Feature '{feature_name or 'unknown'}' has no multivariate options configured.",
                    fix="Run `flagsmith feature variant add <flag> --value <val> --key <key> --weight 0`.",
                )
            )
        elif mv_options and len(keyed_opts) < len(mv_options):
            checks.append(
                DoctorCheck(
                    name="multivariate_options",
                    status="fail",
                    message=(
                        f"Multivariate option(s) ({len(mv_options) - len(keyed_opts)}/{len(mv_options)}) "
                        "are missing `--key` (breaks `$flag_exposure` variant attribution)."
                    ),
                    fix="Set explicit variant keys via `flagsmith feature variant add <flag> --value <val> --key <key>`.",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="multivariate_options",
                    status="pass",
                    message=f"Found {max(len(keyed_opts), len(variant_id_map))} keyed multivariate option(s): {sorted(variant_id_map.keys())}.",
                    details={"variants": sorted(variant_id_map.keys())},
                )
            )

    # 2. Control baseline weight > 0
    if experiment is None:
        checks.append(
            DoctorCheck(
                name="control_baseline_weight",
                status="fail",
                message="Cannot verify control baseline weight without an experiment.",
                fix="Create an experiment with treatment weight < 100% (e.g. 50%).",
            )
        )
    else:
        rollout = experiment.get("experiment_rollout") or {}
        mv_allocs = rollout.get("multivariate_feature_state_values") or []
        treatment_sum = sum(float(m.get("percentage_allocation") or 0.0) for m in mv_allocs)
        control_weight = 100.0 - treatment_sum
        rollout_pct = float(rollout.get("rollout_percentage") or 0.0)
        if not mv_allocs:
            checks.append(
                DoctorCheck(
                    name="control_baseline_weight",
                    status="fail",
                    message="Experiment rollout has zero multivariate variant allocations.",
                    fix="Allocate treatment weight (e.g. 50%) in experiment_rollout.multivariate_feature_state_values.",
                )
            )
        elif control_weight <= 0.0:
            checks.append(
                DoctorCheck(
                    name="control_baseline_weight",
                    status="fail",
                    message=f"Control baseline weight is {control_weight:g}% (treatments sum to {treatment_sum:g}%).",
                    fix="Reduce treatment allocations below 100% so control retains > 0% baseline traffic.",
                )
            )
        elif rollout_pct <= 0.0:
            checks.append(
                DoctorCheck(
                    name="control_baseline_weight",
                    status="warn",
                    message=f"Control baseline weight is {control_weight:g}%, but experiment rollout_percentage is 0% (staged).",
                    fix="Increase rollout_percentage > 0% when ready to enroll live traffic.",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="control_baseline_weight",
                    status="pass",
                    message=f"Control baseline weight={control_weight:g}% (treatment={treatment_sum:g}%, rollout={rollout_pct:g}%).",
                    details={"control_weight": control_weight, "treatment_weight": treatment_sum, "rollout_percentage": rollout_pct},
                )
            )

    # 3. Goal & guardrail metrics configured
    catalog_by_id = {m["id"]: m for m in metrics_catalog if isinstance(m.get("id"), int)}
    goal_count = 0
    guardrail_count = 0
    metric_names_raw: list[str] = []
    for item in (experiment or {}).get("metrics") or []:
        if not isinstance(item, dict):
            continue
        raw_m = item.get("metric")
        if raw_m is None:
            continue
        if isinstance(raw_m, dict):
            if raw_m.get("id") is None:
                continue
            m_id = int(raw_m["id"])
            m_def = {**catalog_by_id.get(m_id, {}), **raw_m}
        else:
            m_id = int(raw_m)
            m_def = catalog_by_id.get(m_id, {})
        metric_names_raw.append(str((m_def.get("definition") or {}).get("event") or m_def.get("name") or f"metric_{m_id}"))
        d = _normalize_direction(item.get("expected_direction"), m_def.get("direction"))
        if d == "increase":
            goal_count += 1
        else:
            guardrail_count += 1

    if goal_count == 0:
        checks.append(
            DoctorCheck(
                name="goal_and_guardrail_metrics",
                status="fail",
                message=f"Missing primary goal metric (goal={goal_count}, guardrail={guardrail_count}).",
                fix="Attach at least 1 primary goal metric (direction='up', expected_direction='increase') and 1 guardrail metric ('down'/'not_increase').",
            )
        )
    elif guardrail_count == 0:
        checks.append(
            DoctorCheck(
                name="goal_and_guardrail_metrics",
                status="warn",
                message=f"Found {goal_count} goal metric(s) but 0 guardrail metrics.",
                fix="Attach a safety guardrail metric (direction='down', expected_direction='not_increase') to catch regressions.",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                name="goal_and_guardrail_metrics",
                status="pass",
                message=f"Configured {goal_count} goal metric(s) and {guardrail_count} guardrail metric(s).",
                details={"goal_count": goal_count, "guardrail_count": guardrail_count},
            )
        )

    # 4. Inference or raw stats present in /results/
    results_envelope: dict[str, Any] | None = None
    if resolved_exp_id is not None:
        try:
            results_envelope = client.get_results(resolved_exp_id, target_env)
        except StatGuardApiError as exc:
            checks.append(
                DoctorCheck(
                    name="inference_or_raw_stats",
                    status="fail",
                    message=f"Failed to read /results/: {exc}",
                    fix="Ensure experiment is started and Flagsmith API credentials have experiment read access.",
                )
            )

    if results_envelope is not None:
        inner = results_envelope.get("results") if "results" in results_envelope else results_envelope
        payload = (inner or {}).get("payload") or {}
        raw_metrics = payload.get("metrics") or []
        has_warehouse_inf = any(
            isinstance(inf, dict) and inf.get("lift") is not None
            for m in raw_metrics
            for k, inf in (m.get("inference") or {}).items()
            if k != CONTROL_VARIANT_KEY
        )
        has_raw_stats = any(
            any(int((vs or {}).get("n") or 0) > 0 for vs in (m.get("variants") or {}).values())
            for m in raw_metrics
        )
        if has_warehouse_inf:
            checks.append(
                DoctorCheck(
                    name="inference_or_raw_stats",
                    status="pass",
                    message="Warehouse Bayesian inference is populated in `/results/`.",
                    details={"inference_source": INFERENCE_SOURCE_WAREHOUSE},
                )
            )
        elif has_raw_stats:
            checks.append(
                DoctorCheck(
                    name="inference_or_raw_stats",
                    status="pass",
                    message="Flagsmith `/results/` has `inference: null` with raw variant counts; StatGuard `local_oss_fallback` is ready.",
                    details={"inference_source": INFERENCE_SOURCE_OSS_FALLBACK},
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="inference_or_raw_stats",
                    status="warn",
                    message="Experiment `/results/` has no exposures or inference yet.",
                    fix="Ensure SDK `enableEvents: true` fires `$flag_exposure` and call POST `.../results/refresh/`.",
                    details={"inference_source": INFERENCE_SOURCE_UNAVAILABLE},
                )
            )
    elif resolved_exp_id is None:
        checks.append(
            DoctorCheck(
                name="inference_or_raw_stats",
                status="fail",
                message="No experiment available to inspect `/results/`.",
                fix="Create and start an experiment before evaluating.",
            )
        )

    # 5. Client SDK flags sanity check
    try:
        sdk_flags = client.get_sdk_flags(target_env)
        matching = (
            next(
                (
                    f
                    for f in sdk_flags
                    if sanitize_untrusted_text((f.get("feature") or {}).get("name")) == feature_name
                ),
                None,
            )
            if feature_name
            else (sdk_flags[0] if sdk_flags else None)
        )
        if not sdk_flags:
            checks.append(
                DoctorCheck(
                    name="client_sdk_flags",
                    status="fail",
                    message="SDK `/api/v1/flags/` returned 0 active flags.",
                    fix="Verify `FLAGSMITH_ENVIRONMENT_KEY` matches an environment with active unarchived flags.",
                )
            )
        elif feature_name and matching is None:
            checks.append(
                DoctorCheck(
                    name="client_sdk_flags",
                    status="fail",
                    message=f"Target flag '{feature_name}' missing from SDK `/api/v1/flags/` (archived or disabled/hidden).",
                    fix="Unarchive and enable the flag in this environment; verify `hide_disabled_flags`.",
                )
            )
        elif matching is not None and not matching.get("enabled", False):
            checks.append(
                DoctorCheck(
                    name="client_sdk_flags",
                    status="warn",
                    message=f"SDK flag '{feature_name}' exists but `enabled=false` in environment.",
                    fix="Enable the flag or ensure experiment rollout is active (`enabled=true`).",
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="client_sdk_flags",
                    status="pass",
                    message=f"SDK `/api/v1/flags/` healthy ({len(sdk_flags)} flag(s); target enabled).",
                    details={"sdk_flags_count": len(sdk_flags)},
                )
            )
    except StatGuardApiError as exc:
        checks.append(
            DoctorCheck(
                name="client_sdk_flags",
                status="warn",
                message=f"Could not verify SDK `/api/v1/flags/`: {exc}",
                fix="Verify `FLAGSMITH_API_URL` and `FLAGSMITH_ENVIRONMENT_KEY` reachability.",
            )
        )

    # 6. `gojq`-safe check (bare array vs paginated `{results: [...]}` compatibility)
    cli_path = client._cli_executable
    cli_version = None
    if cli_path:
        try:
            ver_proc = subprocess.run([cli_path, "--version"], text=True, capture_output=True, timeout=3.0, check=False)
            if ver_proc.returncode == 0:
                cli_version = ver_proc.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            cli_version = None
    checks.append(
        DoctorCheck(
            name="gojq_cli_compatibility",
            status="pass" if cli_path else "warn",
            message=(
                f"Flagsmith CLI detected ({cli_version or cli_path}); bare-array endpoints like "
                "`/experiment-metrics/` require gojq-safe `(if type == \"object\" then .results else . end)`."
                if cli_path
                else "Flagsmith CLI (`flagsmith`) not found in PATH; REST fallback active (install CLI v2+ for skill scripts)."
            ),
            fix=None if cli_path else "Install Flagsmith CLI v2+ (`npm i -g @flagsmith/flagsmith-cli` or official binary).",
            details={"cli_detected": bool(cli_path), "cli_version": cli_version, "gojq_array_safe": True},
        )
    )

    # 7. Warehouse status (OSS vs Cloud)
    warehouses: list[dict[str, Any]] = []
    warehouse_err: str | None = None
    try:
        warehouses = client.list_warehouse_connections(target_env)
    except StatGuardApiError as exc:
        warehouse_err = str(exc)
    connected_wh = [w for w in warehouses if str(w.get("status") or "").lower() == "connected"]
    if client.config.mode == "sandbox":
        warehouse_mode = "sandbox"
        checks.append(
            DoctorCheck(
                name="warehouse_status",
                status="pass",
                message="Sandbox mode connected with built-in Flagsmith-compatible warehouse simulation.",
                details={"warehouse_count": len(warehouses)},
            )
        )
    elif connected_wh:
        wh_type = sanitize_untrusted_text(connected_wh[0].get("warehouse_type") or "flagsmith")
        warehouse_mode = "flagsmith_warehouse"
        checks.append(
            DoctorCheck(
                name="warehouse_status",
                status="pass",
                message=f"Warehouse '{wh_type}' connected (server-side Bayesian inference enabled).",
                details={"warehouse_type": wh_type, "status": "connected"},
            )
        )
    else:
        warehouse_mode = "oss_local_fallback_ready"
        statuses = [sanitize_untrusted_text(w.get("status")) for w in warehouses]
        err_note = f" (endpoint unavailable: {warehouse_err})" if warehouse_err else ""
        checks.append(
            DoctorCheck(
                name="warehouse_status",
                status="warn",
                message=(
                    f"No connected external warehouse (mode={client.config.mode}, statuses={statuses or ['none']}{err_note}); "
                    "StatGuard `local_oss_fallback` will compute Welch/Bayesian stats from raw `/results/` counts."
                ),
                fix="Optional: connect Flagsmith/Snowflake/Databricks warehouse in Flagsmith Cloud, or rely on StatGuard OSS local fallback.",
                details={"warehouse_statuses": statuses},
            )
        )

    fail_count = sum(1 for c in checks if c.status == "fail")
    warn_count = sum(1 for c in checks if c.status == "warn")
    overall_status = "FAIL" if fail_count > 0 else ("WARN" if warn_count > 0 else "PASS")
    fixes = [c.fix for c in checks if c.fix and c.status in ("fail", "warn")]

    fenced_metadata = {
        "feature_name": fence_untrusted_text(raw_feature_name, field="feature_name"),
        "experiment_name": fence_untrusted_text((experiment or {}).get("name") or "", field="experiment_name"),
        "experiment_hypothesis": fence_untrusted_text((experiment or {}).get("hypothesis") or "", field="hypothesis"),
        "metric_names": [fence_untrusted_text(m, field="metric_name") for m in metric_names_raw],
    }

    return DoctorReport(
        status=overall_status,
        healthy=(fail_count == 0),
        mode=client.config.mode,
        admin_api_url=client.config.admin_api_url,
        environment_name=env_name,
        experiment_id=resolved_exp_id,
        feature_name=feature_name,
        warehouse_mode=warehouse_mode,
        checks=checks,
        fixes=fixes,
        fenced_metadata=fenced_metadata,
    )
