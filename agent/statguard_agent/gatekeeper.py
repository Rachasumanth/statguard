"""Bayesian Gatekeeper enforcing SRM, minimum data, credible interval, and guardrail gates."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from statistics import NormalDist
from typing import Any

from .client import FlagsmithClient
from .models import EvaluationReport, MetricEvaluation, Verdict

Z_95 = 1.959963984540054  # NormalDist().inv_cdf(0.975)
DEFAULT_MIN_IDENTITIES = 50
DEFAULT_MIN_CONVERSIONS = 5
DEFAULT_MIN_CHANCE_TO_WIN = 0.95
DEFAULT_SRM_ALPHA = 0.001

_STD_NORM = NormalDist()


@dataclass(frozen=True)
class GateThresholds:
    """Statistical thresholds configurable via STATGUARD_* environment variables."""

    min_identities: int = DEFAULT_MIN_IDENTITIES
    min_conversions: int = DEFAULT_MIN_CONVERSIONS
    min_chance_to_win: float = DEFAULT_MIN_CHANCE_TO_WIN
    srm_alpha: float = DEFAULT_SRM_ALPHA

    @classmethod
    def from_env(cls) -> GateThresholds:
        return cls(
            min_identities=int(os.environ.get("STATGUARD_MIN_IDENTITIES", DEFAULT_MIN_IDENTITIES)),
            min_conversions=int(os.environ.get("STATGUARD_MIN_CONVERSIONS", DEFAULT_MIN_CONVERSIONS)),
            min_chance_to_win=float(
                os.environ.get("STATGUARD_MIN_CHANCE_TO_WIN", DEFAULT_MIN_CHANCE_TO_WIN)
            ),
            srm_alpha=float(os.environ.get("STATGUARD_SRM_ALPHA", DEFAULT_SRM_ALPHA)),
        )


def estimate_additional_sessions_per_arm(
    *,
    control_n: int,
    control_rate: float,
    variant_n: int,
    variant_rate: float,
    lift: float | None,
    ci_low: float | None,
    ci_high: float | None,
    chance_to_win: float | None,
    min_chance_to_win: float = DEFAULT_MIN_CHANCE_TO_WIN,
) -> int | None:
    """Estimate additional sessions per arm needed for the 95% CI lower bound to clear zero.

    Uses the observed delta-method standard error (recovered from the 95% credible
    interval width, or computed from arm rates when needed) scaled as 1/sqrt(n).
    Returns 0 if the gate already clears, and None if lift <= 0 or insufficient data.
    """
    if lift is None or control_n <= 0 or variant_n <= 0:
        return None
    if ci_low is not None and ci_low > 0 and chance_to_win is not None and chance_to_win >= min_chance_to_win:
        return 0
    if lift <= 0:
        return None

    se_obs: float | None = None
    if ci_low is not None and ci_high is not None and ci_high > ci_low:
        se_obs = (ci_high - ci_low) / (2.0 * Z_95)
    elif control_rate > 0:
        # Delta-method fallback for relative lift = (p_t - p_c) / p_c
        ratio = variant_rate / control_rate
        var_t = variant_rate * max(0.0, 1.0 - variant_rate) / variant_n
        var_c = (ratio**2) * control_rate * max(0.0, 1.0 - control_rate) / control_n
        se_obs = math.sqrt((var_t + var_c) / (control_rate**2))

    if se_obs is None or se_obs <= 0:
        return None

    z_required = max(Z_95, _STD_NORM.inv_cdf(min_chance_to_win))
    se_target = lift / z_required
    if se_target <= 0 or se_obs <= se_target:
        return 0

    scale = (se_obs / se_target) ** 2
    current_per_arm = (control_n + variant_n) / 2.0
    additional = math.ceil(current_per_arm * (scale - 1.0))
    return max(1, int(additional))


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
) -> tuple[str | None, dict[str, int]]:
    variant_ids: dict[str, int] = {}
    rollout = experiment.get("experiment_rollout") or {}
    control_val: str | None = None
    fs_val = rollout.get("feature_state_value")
    if isinstance(fs_val, dict):
        raw_val = fs_val.get("value") or fs_val.get("string_value")
        if isinstance(raw_val, str):
            control_val = raw_val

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
                variant_ids.setdefault(v, opt_id)

    return control_val, variant_ids


def _normalize_direction(expected_dir: str | None, metric_dir: str | None) -> str:
    raw = (expected_dir or metric_dir or "increase").strip().lower()
    if raw in ("not_increase", "down", "decrease"):
        return "not_increase"
    return "increase"


def _select_candidate_variant(
    result_metrics: list[dict[str, Any]],
    goal_metric_ids: set[int],
    variant_id_map: dict[str, int],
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
            if v_key != "control":
                candidates.add(v_key)
        if not goal_metric_ids or m_id in goal_metric_ids:
            for v_key, inf in inference.items():
                if v_key == "control" or not isinstance(inf, dict):
                    continue
                ctw = float(inf.get("chance_to_win") if inf.get("chance_to_win") is not None else -1.0)
                lift = float(inf.get("lift") if inf.get("lift") is not None else -1.0)
                score = (ctw, lift)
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
    rate_limited_refresh: bool = False,
    thresholds: GateThresholds | None = None,
) -> EvaluationReport:
    """Evaluate all 4 StatGuard Bayesian gates from Flagsmith API payloads."""
    cfg = thresholds or GateThresholds.from_env()
    exp_id = int(experiment["id"])
    feature_id = _extract_feature_id(experiment)
    feature_name = (
        (feature_detail or {}).get("name")
        or (experiment.get("feature") if isinstance(experiment.get("feature"), dict) else {}).get("name")
        or experiment.get("feature_name")
        or "unknown_feature"
    )

    control_value, variant_id_map = _build_variant_id_map(
        experiment,
        feature_detail,
        mv_options or [],
    )

    # Index metric definitions by ID
    catalog_by_id: dict[int, dict[str, Any]] = {}
    for entry in metrics_catalog or []:
        if isinstance(entry.get("id"), int):
            catalog_by_id[entry["id"]] = entry

    attached_specs: list[tuple[int, str, str, str]] = []
    for item in experiment.get("metrics") or []:
        raw_metric = item.get("metric")
        if isinstance(raw_metric, dict):
            m_id = int(raw_metric["id"])
            catalog_by_id.setdefault(m_id, raw_metric)
        else:
            m_id = int(raw_metric)
        m_def = catalog_by_id.get(m_id, {})
        event_name = (m_def.get("definition") or {}).get("event") or m_def.get("name") or f"metric_{m_id}"
        aggregation = (m_def.get("aggregation") or "occurrence").lower()
        exp_dir = _normalize_direction(item.get("expected_direction"), m_def.get("direction"))
        attached_specs.append((m_id, event_name, exp_dir, aggregation))

    results_inner = results_envelope.get("results") if "results" in results_envelope else results_envelope
    payload = (results_inner or {}).get("payload") or {}
    srm_p_value = payload.get("srm_p_value")
    raw_metrics = payload.get("metrics") or []
    results_by_id: dict[int, dict[str, Any]] = {
        int(m["metric_id"]): m for m in raw_metrics if m.get("metric_id") is not None
    }

    if not attached_specs and raw_metrics:
        for m in raw_metrics:
            m_id = int(m["metric_id"])
            m_def = catalog_by_id.get(m_id, {})
            event_name = (m_def.get("definition") or {}).get("event") or m_def.get("name") or f"metric_{m_id}"
            aggregation = (m_def.get("aggregation") or "occurrence").lower()
            exp_dir = _normalize_direction(None, m_def.get("direction"))
            attached_specs.append((m_id, event_name, exp_dir, aggregation))

    goal_ids = {m_id for m_id, _, exp_dir, _ in attached_specs if exp_dir == "increase"}
    candidate_variant = _select_candidate_variant(raw_metrics, goal_ids, variant_id_map)
    candidate_variant_id = variant_id_map.get(candidate_variant) if candidate_variant else None

    goal_evals: list[MetricEvaluation] = []
    guardrail_evals: list[MetricEvaluation] = []

    collecting_reasons: list[str] = []
    guardrail_reasons: list[str] = []
    inconclusive_reasons: list[str] = []
    warnings: list[str] = []

    if rate_limited_refresh:
        warnings.append("Results refresh endpoint returned 429 Too Many Requests; evaluated cached Flagsmith results.")

    if not attached_specs:
        collecting_reasons.append("Experiment has no metrics attached yet.")

    for m_id, m_name, exp_dir, aggregation in attached_specs:
        m_res = results_by_id.get(m_id, {})
        variants = m_res.get("variants") or {}
        inference_map = m_res.get("inference") or {}

        c_stats = variants.get("control") or {}
        c_n = int(c_stats.get("n") or 0)
        c_sum = float(c_stats.get("sum") or 0.0)
        c_rate = (c_sum / c_n) if c_n > 0 else 0.0

        v_stats = variants.get(candidate_variant) if candidate_variant else None
        v_stats = v_stats or {}
        v_n = int(v_stats.get("n") or 0)
        v_sum = float(v_stats.get("sum") or 0.0)
        v_rate = (v_sum / v_n) if v_n > 0 else 0.0

        inf = inference_map.get(candidate_variant) if candidate_variant else None
        if isinstance(inf, dict):
            lift = float(inf["lift"]) if inf.get("lift") is not None else None
            ci_low = float(inf["ci_low"]) if inf.get("ci_low") is not None else None
            ci_high = float(inf["ci_high"]) if inf.get("ci_high") is not None else None
            chance_to_win = float(inf["chance_to_win"]) if inf.get("chance_to_win") is not None else None
        else:
            lift = ci_low = ci_high = chance_to_win = None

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
        if inf is None or ci_low is None or chance_to_win is None:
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
                    guardrail_reasons.append(
                        f"Guardrail '{m_name}' regressed: lift={lift * 100:+.1f}% "
                        f"95% CI [{ci_low * 100:+.1f}%, {ci_high * 100:+.1f}%], "
                        f"chance_to_win={chance_to_win * 100:.1f}% (< {guardrail_alpha * 100:.0f}%)"
                    )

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
        reasons.append(
            f"All gates passed: '{primary.name}' lift={primary.lift * 100:+.1f}% "
            f"95% CI [{primary.ci_low * 100:+.1f}%, {primary.ci_high * 100:+.1f}%], "
            f"chance_to_win={primary.chance_to_win * 100:.1f}%, SRM p={srm_p_value}, guardrails healthy."
        )

    variant_keys = sorted(set(variant_id_map.keys()) | ({candidate_variant} if candidate_variant else set()))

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
        project_id=project_id,
        feature_id=feature_id,
        control_value=control_value,
        variant_keys=variant_keys,
        experiment_status=experiment.get("status"),
        rate_limited_refresh=rate_limited_refresh,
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
    if refresh:
        refresh_res = client.refresh_results(experiment_id, target_env)
        rate_limited = refresh_res.rate_limited

    results_envelope = client.get_results(experiment_id, target_env)

    return evaluate_experiment_payload(
        experiment=experiment,
        results_envelope=results_envelope,
        metrics_catalog=metrics_catalog,
        feature_detail=feature_detail,
        mv_options=mv_options,
        project_id=project_id,
        rate_limited_refresh=rate_limited,
        thresholds=thresholds,
    )
