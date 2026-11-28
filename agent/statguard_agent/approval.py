"""Human Approval Gate formatting and interactive confirmation."""

from __future__ import annotations

import sys
from typing import TextIO

from .models import EvaluationReport, JanitorPlan, MetricEvaluation

APPROVAL_PROMPT = "Type APPROVE to ship winner and clean up flag: "


def _fmt_pct(val: float | None, *, signed: bool = False) -> str:
    if val is None:
        return "n/a"
    fmt = "{:+.1f}%" if signed else "{:.1f}%"
    return fmt.format(val * 100.0)


def _format_metric_line(label: str, m: MetricEvaluation) -> str:
    ci_str = (
        f"[{_fmt_pct(m.ci_low, signed=True)}, {_fmt_pct(m.ci_high, signed=True)}]"
        if m.ci_low is not None and m.ci_high is not None
        else "[n/a]"
    )
    extra = (
        f", +{m.additional_sessions_needed_per_arm} sessions/arm needed"
        if m.additional_sessions_needed_per_arm
        else ""
    )
    return (
        f"  - [{label}] {m.name}: control={_fmt_pct(m.control_rate)} (n={m.control_n}), "
        f"variant={_fmt_pct(m.variant_rate)} (n={m.variant_n}), "
        f"lift={_fmt_pct(m.lift, signed=True)}, 95% CI={ci_str}, "
        f"win_prob={_fmt_pct(m.chance_to_win)}{extra}"
    )


def format_scorecard(report: EvaluationReport, plan: JanitorPlan | None = None) -> str:
    """Format a human-readable statistical scorecard and optional cleanup diff preview."""
    lines: list[str] = [
        f"=== StatGuard Evaluation: Experiment #{report.experiment_id} ({report.feature_name}) ===",
        f"Verdict:          {report.verdict.value}",
        f"Candidate/Winner: {report.winning_variant or 'n/a'} (option_id={report.winning_variant_id})",
        f"SRM p-value:      {report.srm_p_value if report.srm_p_value is not None else 'n/a'}",
        "",
        "Metrics:",
    ]
    for g in report.goal_metrics:
        lines.append(_format_metric_line("GOAL", g))
    for gr in report.guardrail_metrics:
        lines.append(_format_metric_line("GUARDRAIL", gr))

    if report.reasons:
        lines.extend(["", "Decision Reasons:"])
        for reason in report.reasons:
            lines.append(f"  * {reason}")

    if report.warnings:
        lines.extend(["", "Warnings:"])
        for warning in report.warnings:
            lines.append(f"  ! {warning}")

    if plan is not None:
        lines.extend(["", "Planned Dead-Code Removal Preview:"])
        for summary_line in plan.summary_lines():
            lines.append(f"  {summary_line}")
        if plan.diff_preview:
            lines.extend(["", plan.diff_preview.rstrip()])

    return "\n".join(lines)


def prompt_for_approval(
    *,
    prompt_text: str = APPROVAL_PROMPT,
    input_stream: TextIO | None = None,
    output_stream: TextIO | None = None,
) -> bool:
    """Prompt the human operator for exact `APPROVE`; return False on any other input or EOF."""
    out = output_stream or sys.stdout
    try:
        if input_stream is None and out is sys.stdout:
            response = input(prompt_text)
        else:
            out.write(prompt_text)
            out.flush()
            stream = input_stream or sys.stdin
            raw = stream.readline()
            if raw == "":
                return False
            response = raw
    except (EOFError, KeyboardInterrupt):
        return False

    return response.rstrip("\r\n") == "APPROVE"
