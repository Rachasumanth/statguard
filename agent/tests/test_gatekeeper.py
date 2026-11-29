"""Unit tests for StatGuard Bayesian Gatekeeper (Gates 1-4, canonical mirage, and OSS fallback)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from statguard_agent.client import FlagsmithClient, load_config
from statguard_agent.gatekeeper import (
    evaluate_experiment,
    evaluate_experiment_payload,
)
from statguard_agent.models import Verdict


def _make_payloads(
    *,
    srm_p_value: float | None = 0.78,
    goal_control: dict[str, Any],
    goal_variant: dict[str, Any],
    goal_inference: dict[str, Any] | None,
    guard_control: dict[str, Any] | None = None,
    guard_variant: dict[str, Any] | None = None,
    guard_inference: dict[str, Any] | None = None,
    goal_aggregation: str = "occurrence",
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    experiment = {
        "id": 1,
        "name": "Workspace Onboarding Mode Test",
        "hypothesis": "Preloaded starter lifts first_run_completed without hurting guardrails",
        "status": "running",
        "feature": 10,
        "metrics": [
            {"metric": 1, "expected_direction": "increase"},
            {"metric": 2, "expected_direction": "not_increase"},
        ],
        "experiment_rollout": {
            "enabled": True,
            "rollout_percentage": 100,
            "feature_state_value": {"type": "string", "value": "blank_canvas"},
            "multivariate_feature_state_values": [
                {"multivariate_feature_option": 21, "percentage_allocation": 50}
            ],
        },
    }
    metrics_catalog = [
        {
            "id": 1,
            "name": "First Run Completed",
            "aggregation": goal_aggregation,
            "direction": "up",
            "definition": {"version": 1, "event": "first_run_completed"},
        },
        {
            "id": 2,
            "name": "Session Reset or Error",
            "aggregation": "occurrence",
            "direction": "down",
            "definition": {"version": 1, "event": "session_reset_or_error"},
        },
    ]
    feature_detail = {
        "id": 10,
        "name": "workspace_onboarding_mode",
        "multivariate_options": [
            {
                "id": 21,
                "string_value": "preloaded_starter",
                "key": "preloaded_starter",
                "default_percentage_allocation": 0,
            }
        ],
    }
    guard_c = guard_control or {"n": goal_control["n"], "sum": 32.0, "sum_squares": 32.0}
    guard_v = guard_variant or {"n": goal_variant["n"], "sum": 30.0, "sum_squares": 30.0}
    guard_inf = (
        {"preloaded_starter": guard_inference}
        if guard_inference is not None
        else {
            "preloaded_starter": (
                {
                    "lift": -0.05,
                    "ci_low": -0.45,
                    "ci_high": 0.35,
                    "chance_to_win": 0.59,
                }
                if guard_c["n"] >= 50 and guard_v["n"] >= 50
                else None
            )
        }
    )

    results_envelope = {
        "results": {
            "as_of": "2026-11-28T20:00:00Z",
            "is_final": False,
            "payload": {
                "srm_p_value": srm_p_value,
                "metrics": [
                    {
                        "metric_id": 1,
                        "variants": {
                            "control": goal_control,
                            "preloaded_starter": goal_variant,
                        },
                        "inference": {"preloaded_starter": goal_inference} if goal_inference is not None else None,
                    },
                    {
                        "metric_id": 2,
                        "variants": {
                            "control": guard_c,
                            "preloaded_starter": guard_v,
                        },
                        "inference": guard_inf,
                    },
                ],
            },
        }
    }
    return experiment, results_envelope, metrics_catalog, feature_detail


def test_gate_1_blocks_srm() -> None:
    exp, res, cat, feat = _make_payloads(
        srm_p_value=0.0001,
        goal_control={"n": 400, "sum": 120.0},
        goal_variant={"n": 600, "sum": 270.0},
        goal_inference={"lift": 0.5, "ci_low": 0.25, "ci_high": 0.75, "chance_to_win": 0.999},
    )
    report = evaluate_experiment_payload(
        experiment=exp,
        results_envelope=res,
        metrics_catalog=cat,
        feature_detail=feat,
        project_id=1,
    )
    assert report.verdict == Verdict.BLOCKED_SRM
    assert "Sample Ratio Mismatch" in report.reasons[0]


def test_gate_2_blocks_low_n_low_conversions_and_missing_variance() -> None:
    # Case A: n < 50
    exp, res, cat, feat = _make_payloads(
        srm_p_value=None,
        goal_control={"n": 24, "sum": 7.0},
        goal_variant={"n": 25, "sum": 10.0},
        goal_inference=None,
    )
    report_n = evaluate_experiment_payload(
        experiment=exp,
        results_envelope=res,
        metrics_catalog=cat,
        feature_detail=feat,
    )
    assert report_n.verdict == Verdict.BLOCKED_COLLECTING_DATA
    assert any("below minimum floor" in w for w in report_n.warnings)

    # Case B: n >= 50, sum < 5
    exp, res, cat, feat = _make_payloads(
        srm_p_value=0.81,
        goal_control={"n": 60, "sum": 3.0},
        goal_variant={"n": 62, "sum": 6.0},
        goal_inference=None,
        guard_control={"n": 60, "sum": 6.0},
        guard_variant={"n": 62, "sum": 6.0},
    )
    report_sum = evaluate_experiment_payload(
        experiment=exp,
        results_envelope=res,
        metrics_catalog=cat,
        feature_detail=feat,
    )
    assert report_sum.verdict == Verdict.BLOCKED_COLLECTING_DATA

    # Case C: non-occurrence metric with inference=None and missing sum_squares -> still BLOCKED_COLLECTING_DATA
    exp, res, cat, feat = _make_payloads(
        srm_p_value=0.81,
        goal_control={"n": 80, "sum": 200.0},
        goal_variant={"n": 80, "sum": 240.0},
        goal_inference=None,
        guard_control={"n": 80, "sum": 8.0},
        guard_variant={"n": 80, "sum": 8.0},
        goal_aggregation="sum",
    )
    report_inf = evaluate_experiment_payload(
        experiment=exp,
        results_envelope=res,
        metrics_catalog=cat,
        feature_detail=feat,
    )
    assert report_inf.verdict == Verdict.BLOCKED_COLLECTING_DATA


def test_gate_3_catches_bayesian_mirage_and_estimates_sample_size() -> None:
    """Canonical mirage run (259 vs 243, 81 vs 85 conversions, 23 vs 13 guardrails)."""
    exp, res, cat, feat = _make_payloads(
        srm_p_value=0.475156,
        goal_control={"n": 259, "sum": 81.0, "sum_squares": 81.0},
        goal_variant={"n": 243, "sum": 85.0, "sum_squares": 85.0},
        goal_inference={
            "lift": 0.118478,
            "ci_low": -0.160529,
            "ci_high": 0.397485,
            "chance_to_win": 0.797375,
        },
        guard_control={"n": 259, "sum": 23.0, "sum_squares": 23.0},
        guard_variant={"n": 243, "sum": 13.0, "sum_squares": 13.0},
        guard_inference={
            "lift": -0.397567,
            "ci_low": -0.794269,
            "ci_high": -0.000864,
            "chance_to_win": 0.975249,
        },
    )
    report = evaluate_experiment_payload(
        experiment=exp,
        results_envelope=res,
        metrics_catalog=cat,
        feature_detail=feat,
        project_id=1,
    )
    assert report.verdict == Verdict.BLOCKED_INCONCLUSIVE
    assert report.winning_variant == "preloaded_starter"
    assert report.winning_variant_id == 21
    assert report.inference_source == "flagsmith_warehouse"
    assert len(report.goal_metrics) == 1
    goal = report.goal_metrics[0]
    assert goal.additional_sessions_needed_per_arm == 1141
    assert "79.7%" in report.reasons[0]

    serialized = report.to_dict()
    assert set(serialized.keys()) == {
        "experiment_id",
        "feature_name",
        "verdict",
        "srm_p_value",
        "winning_variant",
        "winning_variant_id",
        "inference_source",
        "goal_metrics",
        "guardrail_metrics",
        "reasons",
    }


def test_gate_3_handles_aa_negative_lift_without_zero_division() -> None:
    exp, res, cat, feat = _make_payloads(
        srm_p_value=0.90,
        goal_control={"n": 300, "sum": 90.0},
        goal_variant={"n": 300, "sum": 87.0},
        goal_inference={
            "lift": -0.0333,
            "ci_low": -0.25,
            "ci_high": 0.18,
            "chance_to_win": 0.38,
        },
        guard_control={"n": 300, "sum": 24.0},
        guard_variant={"n": 300, "sum": 24.0},
    )
    report = evaluate_experiment_payload(
        experiment=exp,
        results_envelope=res,
        metrics_catalog=cat,
        feature_detail=feat,
    )
    assert report.verdict == Verdict.BLOCKED_INCONCLUSIVE
    assert report.goal_metrics[0].additional_sessions_needed_per_arm is None


def test_gate_4_blocks_guardrail_regression_even_when_primary_wins() -> None:
    exp, res, cat, feat = _make_payloads(
        srm_p_value=0.85,
        goal_control={"n": 400, "sum": 120.0},
        goal_variant={"n": 405, "sum": 186.0},
        goal_inference={
            "lift": 0.5309,
            "ci_low": 0.25,
            "ci_high": 0.81,
            "chance_to_win": 0.9999,
        },
        guard_control={"n": 400, "sum": 32.0},
        guard_variant={"n": 405, "sum": 89.0},
        guard_inference={
            "lift": 1.7469,
            "ci_low": 0.72,
            "ci_high": 2.77,
            "chance_to_win": 0.0004,
        },
    )
    report = evaluate_experiment_payload(
        experiment=exp,
        results_envelope=res,
        metrics_catalog=cat,
        feature_detail=feat,
    )
    assert report.verdict == Verdict.BLOCKED_GUARDRAIL
    assert "session_reset_or_error" in report.reasons[0]


def test_ship_ready_when_all_four_gates_pass_with_429_refresh_fallback(tmp_path: Path) -> None:
    exp, res, cat, feat = _make_payloads(
        srm_p_value=0.784,
        goal_control={"n": 400, "sum": 120.0},
        goal_variant={"n": 405, "sum": 182.0},
        goal_inference={
            "lift": 0.4979,
            "ci_low": 0.2286,
            "ci_high": 0.7673,
            "chance_to_win": 0.9998,
        },
    )
    cfg = load_config(mode="sandbox", repo_root=tmp_path, environ={})

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/environments/fs_sandbox_client_key/":
            return httpx.Response(200, json={"id": 1, "name": "Development", "project": 1, "api_key": "fs_sandbox_client_key"})
        if path == "/api/v1/environments/fs_sandbox_client_key/experiments/1/":
            return httpx.Response(200, json=exp)
        if path == "/api/v1/environments/fs_sandbox_client_key/experiment-metrics/":
            return httpx.Response(200, json=cat)
        if path == "/api/v1/projects/1/features/10/":
            return httpx.Response(200, json=feat)
        if path.endswith("/results/refresh/"):
            return httpx.Response(429, headers={"Retry-After": "180"}, json={"detail": "throttled"})
        if path.endswith("/results/"):
            return httpx.Response(200, json=res)
        return httpx.Response(404)

    with FlagsmithClient(cfg, transport=httpx.MockTransport(handler)) as client:
        report = evaluate_experiment(client, 1, refresh=True)

    assert report.verdict == Verdict.SHIP_READY
    assert report.winning_variant == "preloaded_starter"
    assert report.winning_variant_id == 21
    assert report.goal_metrics[0].additional_sessions_needed_per_arm == 0
    assert report.rate_limited_refresh is True
    assert any("429" in w for w in report.warnings)
