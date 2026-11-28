"""CLI entrypoint for `statguard` and `python -m statguard_agent`."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from .approval import format_scorecard, prompt_for_approval
from .client import FlagsmithClient, StatGuardError, load_config
from .gatekeeper import evaluate_experiment
from .janitor import (
    JanitorError,
    apply_dead_code_cleanup,
    create_cleanup_branch_and_pr,
    plan_dead_code_cleanup,
    run_app_build_and_tests,
    scan_dead_code,
    verify_plan_clears_references,
)
from .models import EXIT_ABORTED, EXIT_BLOCKED, EXIT_ERROR, EXIT_OK, ShipReport, Verdict


def _add_shared_mode_args(parser: argparse.ArgumentParser, *, suppress_default: bool = False) -> None:
    mode_kwargs = {"default": argparse.SUPPRESS} if suppress_default else {"default": None}
    parser.add_argument(
        "--mode",
        choices=("sandbox", "cloud"),
        help="Flagsmith target mode (auto-loads .env.sandbox or .env when unset)",
        **mode_kwargs,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="statguard",
        description="StatGuard Bayesian Gatekeeper, Human Approval Gate, and Dead-Code Janitor",
    )
    _add_shared_mode_args(parser, suppress_default=False)

    subparsers = parser.add_subparsers(dest="command", required=True)

    # evaluate
    eval_p = subparsers.add_parser(
        "evaluate",
        help="Evaluate Bayesian credible intervals, SRM, minimum data, and guardrails",
    )
    _add_shared_mode_args(eval_p, suppress_default=True)
    eval_p.add_argument("--experiment-id", type=int, default=None, help="Flagsmith experiment ID")
    eval_p.add_argument("--env-key", default=None, help="Flagsmith environment key")
    eval_p.add_argument("--no-refresh", action="store_true", help="Skip POST .../results/refresh/")
    eval_p.add_argument("--json", action="store_true", help="Emit JSON matching CONTRACTS.md 5.4")

    # ship
    ship_p = subparsers.add_parser(
        "ship",
        help="Evaluate gates, prompt for interactive APPROVE, roll out winner, clean code, and open PR",
    )
    _add_shared_mode_args(ship_p, suppress_default=True)
    ship_p.add_argument("--experiment-id", type=int, default=None, help="Flagsmith experiment ID")
    ship_p.add_argument("--repo-root", type=Path, default=Path("."), help="Repository root containing app/")
    ship_p.add_argument("--env-key", default=None, help="Flagsmith environment key")
    ship_p.add_argument("--no-refresh", action="store_true", help="Skip POST .../results/refresh/")
    ship_p.add_argument("--skip-pr", action="store_true", help="Commit cleanup branch locally without gh pr create")
    ship_p.add_argument("--dry-run", action="store_true", help="Preview rollout & PR payload without mutating Flagsmith or files")
    ship_p.add_argument("--base-branch", default="main", help="Target base branch for gh pr create")
    ship_p.add_argument("--json", action="store_true", help="Emit structured JSON output to stdout")

    # scan-dead-code
    scan_p = subparsers.add_parser(
        "scan-dead-code",
        help="Scan a directory for flag markers and generic references",
    )
    _add_shared_mode_args(scan_p, suppress_default=True)
    scan_p.add_argument("--flag", required=True, help="Feature flag name (e.g. workspace_onboarding_mode)")
    scan_p.add_argument("--path", type=Path, required=True, help="Directory to scan (e.g. app/)")
    scan_p.add_argument(
        "--variants",
        default=None,
        help="Optional comma-separated variant names for matching @statguard-flag-only-for files",
    )
    scan_p.add_argument("--json", action="store_true", help="Emit structured JSON output to stdout")

    return parser


def _resolve_experiment_id(arg_val: int | None) -> int:
    if arg_val is not None:
        return arg_val
    env_val = os.environ.get("FLAGSMITH_EXPERIMENT_ID")
    if env_val and env_val.isdigit():
        return int(env_val)
    raise StatGuardError("Missing --experiment-id (and FLAGSMITH_EXPERIMENT_ID is not set).")


def _handle_evaluate(args: argparse.Namespace) -> int:
    repo_hint = Path.cwd()
    config = load_config(mode=getattr(args, "mode", None), env_key=args.env_key, repo_root=repo_hint)
    exp_id = _resolve_experiment_id(args.experiment_id)

    with FlagsmithClient(config) as client:
        report = evaluate_experiment(
            client,
            exp_id,
            env_key=config.env_key,
            refresh=not args.no_refresh,
        )

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(format_scorecard(report))

    return EXIT_OK if report.verdict == Verdict.SHIP_READY else EXIT_BLOCKED


def _handle_ship(args: argparse.Namespace) -> int:
    repo_root = args.repo_root.resolve()
    app_dir = repo_root / "app"
    config = load_config(mode=getattr(args, "mode", None), env_key=args.env_key, repo_root=repo_root)
    exp_id = _resolve_experiment_id(args.experiment_id)

    with FlagsmithClient(config) as client:
        report = evaluate_experiment(
            client,
            exp_id,
            env_key=config.env_key,
            refresh=not args.no_refresh,
        )

        if report.verdict != Verdict.SHIP_READY:
            if args.json:
                print(json.dumps(report.to_dict(), indent=2))
            else:
                print(format_scorecard(report))
            return EXIT_BLOCKED

        if not report.winning_variant:
            raise StatGuardError("Experiment is SHIP_READY but no winning variant could be resolved.")

        known_variants = set(report.variant_keys)
        if report.control_value:
            known_variants.add(report.control_value)
        known_variants.add("control")
        known_variants.add(report.winning_variant)

        plan = plan_dead_code_cleanup(
            app_dir,
            report.feature_name,
            report.winning_variant,
            known_variants=known_variants,
        )
        verify_plan_clears_references(plan)

        ui_stream = sys.stderr if args.json else sys.stdout
        ui_stream.write(format_scorecard(report, plan) + "\n\n")
        ui_stream.flush()

        approved = prompt_for_approval(output_stream=ui_stream)
        if not approved:
            aborted_report = ShipReport(
                experiment_id=report.experiment_id,
                feature_name=report.feature_name,
                verdict=report.verdict.value,
                approved=False,
                dry_run=args.dry_run,
                skip_pr=args.skip_pr,
                winning_variant=report.winning_variant,
                winning_variant_id=report.winning_variant_id,
                modified_files=sorted(plan.modified_files),
                deleted_files=sorted(plan.deleted_files),
            )
            if args.json:
                print(json.dumps(aborted_report.to_dict(), indent=2))
            else:
                print("Aborted by operator (expected exact 'APPROVE'). Zero changes applied.")
            return EXIT_ABORTED

        if args.dry_run:
            branch_name, commit_sha, pr_url, pr_payload = create_cleanup_branch_and_pr(
                repo_root=repo_root,
                report=report,
                plan=plan,
                base_branch=args.base_branch,
                skip_pr=True,
                dry_run=True,
            )
            dry_report = ShipReport(
                experiment_id=report.experiment_id,
                feature_name=report.feature_name,
                verdict=report.verdict.value,
                approved=True,
                dry_run=True,
                skip_pr=args.skip_pr,
                winning_variant=report.winning_variant,
                winning_variant_id=report.winning_variant_id,
                modified_files=sorted(plan.modified_files),
                deleted_files=sorted(plan.deleted_files),
                remaining_references=0,
                build_passed=None,
                tests_passed=None,
                branch_name=branch_name,
                commit_sha=commit_sha,
                pr_url=pr_url,
                pr_payload=pr_payload,
                diff_preview=plan.diff_preview,
            )
            if args.json:
                print(json.dumps(dry_report.to_dict(), indent=2))
            else:
                print("[dry-run] Approved! Planned PR payload:")
                print(json.dumps(pr_payload, indent=2))
            return EXIT_OK

        # 1. Complete experiment in Flagsmith
        rollout_decision = "variant" if report.winning_variant_id is not None else "control"
        client.complete_experiment(
            report.experiment_id,
            rollout_decision=rollout_decision,
            rollout_variant=report.winning_variant_id,
            env_key=config.env_key,
        )

        # 2. Archive retired feature flag (`flagsmith feature update <flag> --archive` + REST PATCH fallback)
        archived, archive_method = client.archive_feature(
            project_id=report.project_id,
            feature_id=report.feature_id,
            feature_name=report.feature_name,
        )

        # 3. Remove dead code in app/, verify `rg <flag> app/` == 0, run npm build & test
        remaining_refs = apply_dead_code_cleanup(plan)
        build_ok, tests_ok = run_app_build_and_tests(app_dir)

        # 4. Create cleanup branch, commit, and open PR (unless --skip-pr)
        branch_name, commit_sha, pr_url, pr_payload = create_cleanup_branch_and_pr(
            repo_root=repo_root,
            report=report,
            plan=plan,
            base_branch=args.base_branch,
            skip_pr=args.skip_pr,
            dry_run=False,
        )

    ship_report = ShipReport(
        experiment_id=report.experiment_id,
        feature_name=report.feature_name,
        verdict=report.verdict.value,
        approved=True,
        dry_run=False,
        skip_pr=args.skip_pr,
        winning_variant=report.winning_variant,
        winning_variant_id=report.winning_variant_id,
        completed_experiment=True,
        archived_feature=archived,
        archive_method=archive_method,
        modified_files=sorted(plan.modified_files),
        deleted_files=sorted(plan.deleted_files),
        remaining_references=remaining_refs,
        build_passed=build_ok,
        tests_passed=tests_ok,
        branch_name=branch_name,
        commit_sha=commit_sha,
        pr_url=pr_url,
        pr_payload=pr_payload,
        diff_preview=plan.diff_preview,
    )

    if args.json:
        print(json.dumps(ship_report.to_dict(), indent=2))
    else:
        print(
            f"Shipped '{report.winning_variant}' (experiment #{report.experiment_id} completed, "
            f"flag archived via {archive_method}, branch '{branch_name}' committed at {commit_sha})."
        )
        if pr_url:
            print(f"Created PR: {pr_url}")
        else:
            print("PR creation skipped (--skip-pr). Structured PR payload:")
            print(json.dumps(pr_payload, indent=2))

    return EXIT_OK


def _handle_scan_dead_code(args: argparse.Namespace) -> int:
    known_variants = (
        {v.strip() for v in args.variants.split(",") if v.strip()}
        if args.variants
        else None
    )
    report = scan_dead_code(args.flag, args.path, known_variants=known_variants)
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(
            f"Dead-code scan for '{report.flag_name}' in {report.search_path}: "
            f"{report.total_hits} hit(s), {report.marker_blocks} marker block(s), "
            f"{len(report.only_for_files)} variant-only file(s), "
            f"{len(report.experiment_test_files)} experiment-only test file(s)."
        )
        for ref in report.generic_references:
            print(f"  {ref['file']}:{ref['line']}: {ref['text']}")
        for item in report.only_for_files:
            print(f"  [only-for:{item['variant']}] {item['file']}:{item['line']}")
        for item in report.experiment_test_files:
            print(f"  [only-during-experiment:{item['flag']}] {item['file']}:{item['line']}")
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "evaluate":
            return _handle_evaluate(args)
        if args.command == "ship":
            return _handle_ship(args)
        if args.command == "scan-dead-code":
            return _handle_scan_dead_code(args)
        parser.print_help()
        return EXIT_ERROR
    except (StatGuardError, JanitorError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except Exception as exc:  # pragma: no cover - defensive fallback
        print(f"Unexpected error: {exc}", file=sys.stderr)
        return EXIT_ERROR
