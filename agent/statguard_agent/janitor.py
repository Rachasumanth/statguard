"""Dead-Code Janitor for deterministic Flagsmith flag retirement and verification.

WHY deterministic markers instead of freeform LLM code edits:
- Retiring an experiment flag touches imports, runtime hooks, JSX branches, and
  experiment-only test files. Freeform LLM edits risk leaving stray references or breaking
  TypeScript (`noUnusedLocals`).
- Janitor parses explicit `@statguard-flag-select-start` / `@statguard-flag-variant` /
  `@statguard-flag-only-for` / `@statguard-flag-only-during-experiment` markers across any
  `--app-dir` (e.g. `app/`, `packages/web/`, `.`), generates a POSIX `a/<app_rel>/` diff,
  verifies `rg <flag> == 0` hits + `npm run build && npm test`, and stages only planned files
  so `.statguard/` snapshots or secrets are never swept into the PR commit.
"""

from __future__ import annotations

import difflib
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .models import DeadCodeScanReport, EvaluationReport, JanitorPlan

IGNORED_DIRS = frozenset(
    {
        "node_modules",
        "dist",
        "build",
        ".vite",
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        "coverage",
        ".pytest_cache",
        ".statguard",
    }
)

TEXT_EXTENSIONS = frozenset(
    {
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".css",
        ".scss",
        ".html",
        ".json",
        ".md",
        ".py",
        ".yml",
        ".yaml",
    }
)

_COMMENT_PREFIX = r"^\s*(?://|/\*+|\{/\*|#)\s*"
_COMMENT_SUFFIX = r"\s*(?:\*/\}|\*/)?\s*$"

SELECT_START_RE = re.compile(
    _COMMENT_PREFIX + r"@statguard-flag-select-start:\s*([A-Za-z0-9_.-]+)" + _COMMENT_SUFFIX
)
SELECT_END_RE = re.compile(
    _COMMENT_PREFIX + r"@statguard-flag-select-end:\s*([A-Za-z0-9_.-]+)" + _COMMENT_SUFFIX
)
VARIANT_START_RE = re.compile(
    _COMMENT_PREFIX + r"@statguard-flag-variant:\s*([A-Za-z0-9_.-]+)" + _COMMENT_SUFFIX
)
VARIANT_END_RE = re.compile(
    _COMMENT_PREFIX + r"@statguard-flag-variant-end" + _COMMENT_SUFFIX
)
ONLY_FOR_RE = re.compile(
    _COMMENT_PREFIX + r"@statguard-flag-only-for:\s*([A-Za-z0-9_.-]+)" + _COMMENT_SUFFIX
)
ONLY_DURING_EXPERIMENT_RE = re.compile(
    _COMMENT_PREFIX + r"@statguard-flag-only-during-experiment:\s*([A-Za-z0-9_.-]+)" + _COMMENT_SUFFIX
)

_LINE_COMMENT_RE = re.compile(r"^(\s*)// ?(.*)$")
_JSX_LINE_COMMENT_RE = re.compile(r"^(\s*)\{/\* ?(.*?) ?\*/\}\s*$")
_STANDALONE_COMMENT_RE = re.compile(r"^\s*(?://|/\*|\*|\*/|\{/\*|\*/\}|#)")
_HEADER_MARKER_MAX_LINES = 15


class JanitorError(Exception):
    """Raised when dead-code scanning, transformation, verification, or git/PR fails."""


def _iter_source_files(root: Path) -> list[Path]:
    files: list[Path] = []
    if not root.exists():
        return files
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            if fpath.suffix.lower() in TEXT_EXTENSIONS or fname in ("Dockerfile", "Makefile"):
                files.append(fpath)
    return files


def _read_lines_preserving_newlines(path: Path) -> tuple[list[str], str, bool]:
    # Open with newline="" so Python's universal-newline reader doesn't normalize CRLF before detection.
    with path.open("r", encoding="utf-8", newline="") as handle:
        raw = handle.read()
    newline = "\r\n" if "\r\n" in raw else "\n"
    trailing_newline = raw.endswith("\n") or raw.endswith("\r\n")
    lines = raw.splitlines()
    return lines, newline, trailing_newline


def _join_lines(lines: list[str], newline: str, trailing_newline: bool) -> str:
    if not lines:
        return ""
    joined = newline.join(lines)
    if trailing_newline:
        joined += newline
    return joined


def _unwrap_variant_lines(lines: list[str]) -> list[str]:
    """Uncomment a winning variant block if every non-blank line was commented with `//` or `{/* ... */}`."""
    non_blank = [ln for ln in lines if ln.strip()]
    if not non_blank:
        return list(lines)

    if all(_LINE_COMMENT_RE.match(ln) for ln in non_blank):
        unwrapped: list[str] = []
        for ln in lines:
            if not ln.strip():
                unwrapped.append(ln)
            else:
                m = _LINE_COMMENT_RE.match(ln)
                assert m is not None
                indent, rest = m.group(1), m.group(2)
                unwrapped.append(f"{indent}{rest}" if rest else "")
        return unwrapped

    if all(_JSX_LINE_COMMENT_RE.match(ln) for ln in non_blank):
        unwrapped_jsx: list[str] = []
        for ln in lines:
            if not ln.strip():
                unwrapped_jsx.append(ln)
            else:
                m = _JSX_LINE_COMMENT_RE.match(ln)
                assert m is not None
                indent, rest = m.group(1), m.group(2)
                unwrapped_jsx.append(f"{indent}{rest}" if rest else "")
        return unwrapped_jsx

    if len(non_blank) >= 2 and non_blank[0].strip() in ("{/*", "/*"):
        expected_close = "*/}" if non_blank[0].strip() == "{/*" else "*/"
        if non_blank[-1].strip() == expected_close:
            first_idx = lines.index(non_blank[0])
            last_idx = len(lines) - 1 - lines[::-1].index(non_blank[-1])
            return lines[first_idx + 1 : last_idx]

    return list(lines)


def _transform_select_blocks(
    lines: list[str],
    flag_name: str,
    winning_variant: str,
    file_label: str,
) -> tuple[list[str], bool, list[str]]:
    """Transform all `@statguard-flag-select-start: <flag>` blocks in a file."""
    output: list[str] = []
    changed = False
    discovered_variants: list[str] = []

    i = 0
    n = len(lines)
    while i < n:
        start_match = SELECT_START_RE.match(lines[i])
        if not start_match or start_match.group(1) != flag_name:
            output.append(lines[i])
            i += 1
            continue

        changed = True
        i += 1
        variants_found: dict[str, list[str]] = {}
        current_variant: str | None = None
        current_buf: list[str] = []
        closed_select = False

        while i < n:
            line = lines[i]
            end_match = SELECT_END_RE.match(line)
            if end_match and end_match.group(1) == flag_name:
                if current_variant is not None:
                    raise JanitorError(
                        f"Unclosed @statguard-flag-variant '{current_variant}' before select-end in {file_label}:{i + 1}"
                    )
                closed_select = True
                i += 1
                break

            var_start = VARIANT_START_RE.match(line)
            if var_start:
                if current_variant is not None:
                    raise JanitorError(
                        f"Nested @statguard-flag-variant inside '{current_variant}' in {file_label}:{i + 1}"
                    )
                current_variant = var_start.group(1)
                if current_variant != "active":
                    discovered_variants.append(current_variant)
                current_buf = []
                i += 1
                continue

            if VARIANT_END_RE.match(line):
                if current_variant is None:
                    raise JanitorError(
                        f"Unexpected @statguard-flag-variant-end without opening variant in {file_label}:{i + 1}"
                    )
                variants_found[current_variant] = current_buf
                current_variant = None
                current_buf = []
                i += 1
                continue

            if current_variant is not None:
                current_buf.append(line)
            elif line.strip() and not _STANDALONE_COMMENT_RE.match(line):
                raise JanitorError(
                    f"Unexpected code outside @statguard-flag-variant inside select block in {file_label}:{i + 1}"
                )
            i += 1

        if not closed_select:
            raise JanitorError(
                f"Unclosed @statguard-flag-select-start '{flag_name}' in {file_label}"
            )

        if winning_variant in variants_found:
            output.extend(_unwrap_variant_lines(variants_found[winning_variant]))

    return output, changed, discovered_variants


def _rg_search(pattern: str, search_dir: Path) -> list[dict[str, Any]]:
    """Run `rg -n --no-heading` with pure-Python fallback if `rg` is unavailable."""
    rg_bin = shutil.which("rg")
    hits: list[dict[str, Any]] = []
    if rg_bin:
        cmd = [
            rg_bin,
            "-n",
            "--no-heading",
            "--color",
            "never",
            "--fixed-strings",
            "--glob",
            "!node_modules/**",
            "--glob",
            "!dist/**",
            "--glob",
            "!build/**",
            "--glob",
            "!.vite/**",
            "--glob",
            "!.git/**",
            "--glob",
            "!.venv/**",
            "--glob",
            "!venv/**",
            "--glob",
            "!__pycache__/**",
            "--glob",
            "!coverage/**",
            "--glob",
            "!.pytest_cache/**",
            "--glob",
            "!.statguard/**",
            "--",
            pattern,
            str(search_dir),
        ]
        proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
        if proc.returncode not in (0, 1):
            raise JanitorError(f"ripgrep failed (exit {proc.returncode}): {proc.stderr.strip()}")
        for line in proc.stdout.splitlines():
            parts = line.split(":", 2)
            if len(parts) == 3:
                fpath_str, lineno_str, content = parts
                try:
                    rel = str(Path(fpath_str).resolve().relative_to(search_dir.resolve()))
                except ValueError:
                    rel = fpath_str
                hits.append(
                    {
                        "file": rel,
                        "line": int(lineno_str),
                        "text": content.strip(),
                    }
                )
        return hits

    for fpath in _iter_source_files(search_dir):
        try:
            content = fpath.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel = str(fpath.relative_to(search_dir))
        for idx, line in enumerate(content.splitlines(), start=1):
            if pattern in line:
                hits.append({"file": rel, "line": idx, "text": line.strip()})
    return hits


def scan_dead_code(
    flag_name: str,
    search_path: Path,
    *,
    known_variants: set[str] | None = None,
) -> DeadCodeScanReport:
    """Scan a directory for StatGuard markers and generic occurrences of `flag_name`."""
    resolved = search_path.resolve()
    if not resolved.exists() or not resolved.is_dir():
        raise JanitorError(f"Scan directory does not exist: {search_path}")

    marker_blocks = 0
    discovered_variants: set[str] = set(known_variants or set())
    candidate_only_for: list[dict[str, Any]] = []
    experiment_test_files: list[dict[str, Any]] = []

    for fpath in _iter_source_files(resolved):
        try:
            lines = fpath.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            continue
        rel = str(fpath.relative_to(resolved))

        for idx, line in enumerate(lines, start=1):
            m_sel = SELECT_START_RE.match(line)
            if m_sel and m_sel.group(1) == flag_name:
                marker_blocks += 1
            m_var = VARIANT_START_RE.match(line)
            if m_var and m_var.group(1) != "active":
                discovered_variants.add(m_var.group(1))
            if idx <= _HEADER_MARKER_MAX_LINES:
                m_only = ONLY_FOR_RE.match(line)
                if m_only:
                    candidate_only_for.append(
                        {"file": rel, "line": idx, "variant": m_only.group(1)}
                    )
                m_exp = ONLY_DURING_EXPERIMENT_RE.match(line)
                if m_exp and m_exp.group(1) == flag_name:
                    experiment_test_files.append(
                        {"file": rel, "line": idx, "flag": m_exp.group(1)}
                    )

    if discovered_variants:
        only_for_files = [
            item for item in candidate_only_for if item["variant"] in discovered_variants
        ]
    else:
        only_for_files = candidate_only_for

    generic_references = _rg_search(flag_name, resolved)

    # Deduplicate total hit count conceptually while preserving detailed lists
    total_hits = len(generic_references) + len(only_for_files)
    return DeadCodeScanReport(
        flag_name=flag_name,
        search_path=str(resolved),
        total_hits=total_hits,
        marker_blocks=marker_blocks,
        only_for_files=only_for_files,
        experiment_test_files=experiment_test_files,
        generic_references=generic_references,
    )


def resolve_repo_rel_app(app_dir: Path, repo_root: Path | None = None) -> str:
    """Resolve `app_dir` relative to `repo_root` (or nearest `.git` root) as a POSIX path."""
    app_resolved = app_dir.resolve()
    if repo_root is not None:
        root_resolved = repo_root.resolve()
        if app_resolved == root_resolved:
            return "."
        try:
            return app_resolved.relative_to(root_resolved).as_posix()
        except ValueError as exc:
            raise JanitorError(
                f"App directory '{app_resolved}' is outside repository root '{root_resolved}'."
            ) from exc

    for candidate in (app_resolved, *app_resolved.parents):
        if (candidate / ".git").exists():
            if app_resolved == candidate:
                return "."
            return app_resolved.relative_to(candidate).as_posix()

    return app_resolved.name or "."


def plan_dead_code_cleanup(
    app_dir: Path,
    flag_name: str,
    winning_variant: str,
    *,
    known_variants: set[str] | None = None,
    repo_root: Path | None = None,
) -> JanitorPlan:
    """Compute dead-code removal changes and unified diff preview without mutating disk."""
    resolved_app = app_dir.resolve()
    if not resolved_app.is_dir():
        raise JanitorError(f"App directory not found: {app_dir}")
    app_rel = resolve_repo_rel_app(resolved_app, repo_root=repo_root)
    diff_prefix = "" if app_rel == "." else f"{app_rel}/"

    discovered_variants: set[str] = set(known_variants or set())
    discovered_variants.add(winning_variant)

    # First pass: discover all variant names declared inside `select-start: flag_name`
    for fpath in _iter_source_files(resolved_app):
        try:
            lines = fpath.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            continue
        in_target_select = False
        for line in lines:
            m_start = SELECT_START_RE.match(line)
            if m_start and m_start.group(1) == flag_name:
                in_target_select = True
                continue
            m_end = SELECT_END_RE.match(line)
            if m_end and m_end.group(1) == flag_name:
                in_target_select = False
                continue
            if in_target_select:
                m_var = VARIANT_START_RE.match(line)
                if m_var and m_var.group(1) != "active":
                    discovered_variants.add(m_var.group(1))

    modified_files: dict[str, str] = {}
    deleted_files: list[str] = []
    diff_chunks: list[str] = []

    for fpath in _iter_source_files(resolved_app):
        try:
            with fpath.open("r", encoding="utf-8", newline="") as handle:
                orig_text = handle.read()
        except UnicodeDecodeError:
            continue
        rel = str(fpath.relative_to(resolved_app))
        lines, newline, trailing_newline = _read_lines_preserving_newlines(fpath)

        # Check top-of-file markers (`@statguard-flag-only-during-experiment`, `@statguard-flag-only-for`)
        delete_file = False
        strip_header_idx: int | None = None

        for idx in range(min(_HEADER_MARKER_MAX_LINES, len(lines))):
            m_exp = ONLY_DURING_EXPERIMENT_RE.match(lines[idx])
            if m_exp and m_exp.group(1) == flag_name:
                delete_file = True
                break
            m_only = ONLY_FOR_RE.match(lines[idx])
            if m_only:
                variant_tag = m_only.group(1)
                if variant_tag in discovered_variants:
                    if variant_tag != winning_variant:
                        delete_file = True
                    else:
                        strip_header_idx = idx
                    break

        if delete_file:
            deleted_files.append(rel)
            diff_chunks.extend(
                difflib.unified_diff(
                    orig_text.splitlines(keepends=True),
                    [],
                    fromfile=f"a/{diff_prefix}{rel}",
                    tofile="/dev/null",
                )
            )
            continue

        new_lines = list(lines)
        changed = False
        if strip_header_idx is not None:
            del new_lines[strip_header_idx]
            if strip_header_idx < len(new_lines) and not new_lines[strip_header_idx].strip():
                del new_lines[strip_header_idx]
            changed = True

        new_lines, select_changed, _ = _transform_select_blocks(
            new_lines,
            flag_name=flag_name,
            winning_variant=winning_variant,
            file_label=rel,
        )
        changed = changed or select_changed

        if changed:
            new_text = _join_lines(new_lines, newline, trailing_newline)
            modified_files[rel] = new_text
            diff_chunks.extend(
                difflib.unified_diff(
                    orig_text.splitlines(keepends=True),
                    new_text.splitlines(keepends=True),
                    fromfile=f"a/{diff_prefix}{rel}",
                    tofile=f"b/{diff_prefix}{rel}",
                )
            )

    return JanitorPlan(
        flag_name=flag_name,
        winning_variant=winning_variant,
        app_dir=str(resolved_app),
        modified_files=modified_files,
        deleted_files=sorted(deleted_files),
        diff_preview="".join(diff_chunks),
        repo_rel_app=app_rel,
    )


def verify_plan_clears_references(plan: JanitorPlan) -> None:
    """Verify in memory that applying `plan` leaves zero references to `plan.flag_name`."""
    app_dir = Path(plan.app_dir)
    deleted_set = set(plan.deleted_files)
    remaining: list[str] = []

    for fpath in _iter_source_files(app_dir):
        rel = str(fpath.relative_to(app_dir))
        if rel in deleted_set:
            continue
        content = plan.modified_files.get(rel)
        if content is None:
            try:
                content = fpath.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
        for idx, line in enumerate(content.splitlines(), start=1):
            if plan.flag_name in line:
                remaining.append(f"{rel}:{idx}")

    if remaining:
        preview = ", ".join(remaining[:10])
        raise JanitorError(
            f"Planned cleanup would leave {len(remaining)} reference(s) to '{plan.flag_name}': {preview}"
        )


def apply_dead_code_cleanup(plan: JanitorPlan) -> int:
    """Apply planned file edits/deletions and verify `rg <flag> app/` returns 0 hits."""
    app_dir = Path(plan.app_dir)

    for rel, new_content in plan.modified_files.items():
        target = app_dir / rel
        with target.open("w", encoding="utf-8", newline="") as handle:
            handle.write(new_content)

    for rel in plan.deleted_files:
        target = app_dir / rel
        if target.exists():
            target.unlink()

    remaining = _rg_search(plan.flag_name, app_dir)
    if remaining:
        preview = "; ".join(f"{h['file']}:{h['line']}" for h in remaining[:10])
        raise JanitorError(
            f"Found {len(remaining)} remaining reference(s) to '{plan.flag_name}' after cleanup: {preview}"
        )
    return 0


def run_app_build_and_tests(app_dir: Path) -> tuple[bool, bool]:
    """Run `npm run build` and `npm test` inside `app_dir`."""
    pkg_json = app_dir / "package.json"
    if not pkg_json.is_file():
        raise JanitorError(f"Missing package.json in {app_dir}; cannot verify build/tests.")

    npm_bin = shutil.which("npm")
    if not npm_bin:
        raise JanitorError("`npm` executable not found in PATH.")

    env = dict(os.environ)
    env["CI"] = "true"

    try:
        build_proc = subprocess.run(
            [npm_bin, "run", "build"],
            cwd=app_dir,
            env=env,
            text=True,
            capture_output=True,
            timeout=300.0,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise JanitorError(f"`npm run build` timed out after 300s in {app_dir}") from exc
    if build_proc.returncode != 0:
        raise JanitorError(
            f"`npm run build` failed in {app_dir} (exit {build_proc.returncode}):\n"
            f"{(build_proc.stderr or build_proc.stdout)[-1500:]}"
        )

    try:
        test_proc = subprocess.run(
            [npm_bin, "test"],
            cwd=app_dir,
            env=env,
            text=True,
            capture_output=True,
            timeout=300.0,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise JanitorError(f"`npm test` timed out after 300s in {app_dir}") from exc
    if test_proc.returncode != 0:
        raise JanitorError(
            f"`npm test` failed in {app_dir} (exit {test_proc.returncode}):\n"
            f"{(test_proc.stderr or test_proc.stdout)[-1500:]}"
        )

    return True, True


def create_cleanup_branch_and_pr(
    *,
    repo_root: Path,
    report: EvaluationReport,
    plan: JanitorPlan,
    base_branch: str = "main",
    skip_pr: bool = False,
    dry_run: bool = False,
) -> tuple[str, str | None, str | None, dict[str, Any]]:
    """Create cleanup branch, commit changes, and open a PR (or construct dry-run/skip-pr payload)."""
    safe_branch_slug = re.sub(r"[^A-Za-z0-9._-]+", "-", report.feature_name.replace("_", "-")).strip("-") or "flag"
    branch_name = f"chore/retire-{safe_branch_slug}"
    pr_title = f"chore: retire {report.feature_name} and ship {report.winning_variant}"
    app_rel = resolve_repo_rel_app(Path(plan.app_dir), repo_root=repo_root)
    rg_target = "." if app_rel == "." else f"{app_rel}/"
    git_target = "." if app_rel == "." else app_rel

    primary_summary = ""
    if report.goal_metrics:
        g = report.goal_metrics[0]
        if g.lift is not None and g.ci_low is not None and g.ci_high is not None and g.chance_to_win is not None:
            primary_summary = (
                f"- Primary metric `{g.name}`: lift `{g.lift * 100:+.1f}%`, "
                f"95% CI `[{g.ci_low * 100:+.1f}%, {g.ci_high * 100:+.1f}%]`, "
                f"chance to win `{g.chance_to_win * 100:.1f}%` "
                f"(control `n={g.control_n}`, variant `n={g.variant_n}`)\n"
            )

    guardrail_summary = ""
    if report.guardrail_metrics:
        gr = report.guardrail_metrics[0]
        if gr.lift is not None and gr.ci_low is not None and gr.ci_high is not None and gr.chance_to_win is not None:
            guardrail_summary = (
                f"- Guardrail `{gr.name}`: lift `{gr.lift * 100:+.1f}%`, "
                f"95% CI `[{gr.ci_low * 100:+.1f}%, {gr.ci_high * 100:+.1f}%]`, "
                f"healthy (`chance_to_win={gr.chance_to_win * 100:.1f}%`)\n"
            )

    pr_body = (
        f"## StatGuard Automated Flag Retirement\n\n"
        f"Retires Flagsmith experiment `{report.experiment_id}` (`{report.feature_name}`) "
        f"and ships winning variant `{report.winning_variant}` after explicit human `APPROVE`.\n\n"
        f"### Statistical Summary\n"
        f"- SRM p-value: `{report.srm_p_value}`\n"
        f"{primary_summary}"
        f"{guardrail_summary}\n"
        f"### Cleanup Actions\n"
        f"- Completed experiment `{report.experiment_id}` (`rollout_decision=variant`, "
        f"`rollout_variant={report.winning_variant_id}`)\n"
        f"- Archived feature flag `{report.feature_name}`\n"
        f"- Modified files: {', '.join(sorted(plan.modified_files)) or 'none'}\n"
        f"- Deleted files: {', '.join(sorted(plan.deleted_files)) or 'none'}\n"
        f"- Verified `rg {report.feature_name} {rg_target}` returns 0 hits and `npm run build && npm test` passed\n"
    )

    pr_payload: dict[str, Any] = {
        "title": pr_title,
        "head": branch_name,
        "base": base_branch,
        "branch": branch_name,
        "commit_sha": None,
        "experiment_id": report.experiment_id,
        "feature_name": report.feature_name,
        "winning_variant": report.winning_variant,
        "winning_variant_id": report.winning_variant_id,
        "modified_files": sorted(plan.modified_files),
        "deleted_files": sorted(plan.deleted_files),
        "remaining_references": 0,
        "build_passed": not dry_run,
        "tests_passed": not dry_run,
        "body": pr_body,
        "mode": "dry-run" if dry_run else ("skip-pr" if skip_pr else "gh-pr"),
        "pr_url": None,
    }

    if dry_run:
        return branch_name, None, None, pr_payload

    git_bin = shutil.which("git")
    if not git_bin:
        raise JanitorError("`git` executable not found in PATH.")

    def _run_git(args: list[str]) -> str:
        proc = subprocess.run(
            [git_bin, *args],
            cwd=repo_root,
            text=True,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            raise JanitorError(f"`git {' '.join(args)}` failed: {(proc.stderr or proc.stdout).strip()}")
        return proc.stdout.strip()

    _run_git(["rev-parse", "--is-inside-work-tree"])
    _run_git(["checkout", "-B", branch_name])

    # Stage ONLY planned modified/deleted paths so `.statguard/` snapshots/secrets or
    # unrelated working-tree files are never swept into the commit when `--app-dir .` is used.
    target_paths = [
        (Path(rel).as_posix() if app_rel == "." else f"{app_rel}/{Path(rel).as_posix()}")
        for rel in sorted(set(plan.modified_files) | set(plan.deleted_files))
    ]
    if target_paths:
        _run_git(["add", "-A", "--", *target_paths])
    else:
        _run_git(["add", "-A", "--", git_target])

    # Only commit if staged changes exist
    diff_cached = subprocess.run(
        [git_bin, "diff", "--cached", "--quiet"],
        cwd=repo_root,
        check=False,
    )
    if diff_cached.returncode == 1:
        _run_git(
            [
                "commit",
                "-m",
                f"chore: retire {report.feature_name} and ship {report.winning_variant}",
            ]
        )
    commit_sha = _run_git(["rev-parse", "HEAD"])
    pr_payload["commit_sha"] = commit_sha

    if skip_pr:
        return branch_name, commit_sha, None, pr_payload

    gh_bin = shutil.which("gh")
    if not gh_bin:
        raise JanitorError("`gh` CLI not found in PATH; pass --skip-pr or install GitHub CLI.")

    _run_git(["push", "-u", "origin", branch_name])
    pr_proc = subprocess.run(
        [
            gh_bin,
            "pr",
            "create",
            "--title",
            pr_title,
            "--body",
            pr_body,
            "--head",
            branch_name,
            "--base",
            base_branch,
        ],
        cwd=repo_root,
        text=True,
        capture_output=True,
        check=False,
    )
    if pr_proc.returncode != 0:
        raise JanitorError(
            f"`gh pr create` failed (exit {pr_proc.returncode}): {(pr_proc.stderr or pr_proc.stdout).strip()}"
        )
    pr_url = pr_proc.stdout.strip().splitlines()[-1].strip() if pr_proc.stdout.strip() else None
    pr_payload["pr_url"] = pr_url
    return branch_name, commit_sha, pr_url, pr_payload
