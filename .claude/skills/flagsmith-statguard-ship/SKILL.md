---
name: flagsmith-statguard-ship
description: Evaluate Flagsmith experimentation Bayesian credible intervals, SRM, and guardrail gates via StatGuard, surface mandatory human APPROVE confirmation, complete the experiment, archive the retired feature flag, strip dead flag branches, run app build/tests, and open a cleanup PR.
license: MIT
compatibility: Requires Flagsmith CLI v2+, jq, rg, git, gh, Node.js/npm, and StatGuard CLI (Python 3.11+) in sandbox or cloud mode.
allowed-tools: "Bash(flagsmith:*) Bash(statguard:*) Bash(jq:*) Bash(rg:*) Bash(git:*) Bash(gh:*) Bash(npm:*)"
metadata:
  author: "StatGuard"
  version: "1.0.0"
  track: "Toggle Wars Track 04"
---

# Flagsmith StatGuard Ship

Safely evaluate a running Flagsmith Experimentation (Beta) A/B test, block premature "Bayesian Mirage" or guardrail-regressing rollouts, require explicit human `APPROVE` confirmation, complete the experiment, archive the retired feature flag, remove dead flag code, verify build/tests, and open a cleanup PR—while keeping context token usage minimal.

## Operating Rules

1. **Token efficiency first**: Never run unprojected `flagsmith api` calls directly into context. Use `scripts/check_experiment.sh` and `scripts/evaluate_gate.sh`, which apply `--json --jq` field projection to discard timeseries and metadata bloat.
2. **Never use MCP to start experiments**: Flagsmith MCP lacks experiment start semantics; use Flagsmith CLI v2+ / Management REST API via the helper scripts.
3. **Never bypass the human gate**: Never pipe `APPROVE` or `yes` into `statguard ship` or `scripts/ship_and_clean.sh`. When the gate returns `SHIP_READY`, present the scorecard and planned diff and let the human type `APPROVE`.
4. **Never leak secrets**: Never print or copy `.env`, `FLAGSMITH_API_KEY`, `FLAGSMITH_SERVER_KEY`, or `Authorization` headers into stdout, PR bodies, or docs.

## Prerequisites & Dual Mode

The scripts support both **Local Sandbox** (`STATGUARD_MODE=sandbox`, `http://127.0.0.1:8000`) and **Flagsmith Cloud** (`STATGUARD_MODE=cloud`, `https://api.flagsmith.com`):

- Sandbox credentials live in gitignored `.env.sandbox` (uses host-scoped `FLAGSMITH_API_KEY_127_0_0_1_8000` required by Flagsmith CLI v2+ for non-default hosts).
- Cloud credentials live in gitignored `.env` (`FLAGSMITH_API_KEY` + `FLAGSMITH_ENVIRONMENT_KEY`).
- Always confirm which mode is active (`--mode sandbox` or `--mode cloud`) before mutating state.

## End-to-End Workflow

### Step 1: Inspect Experiment & Minimal Results Snapshot

Run `scripts/check_experiment.sh` to fetch compact experiment metadata and projected Bayesian results (`srm_p_value`, per-variant `n`/`sum`, `lift`, `ci_low`, `ci_high`, `chance_to_win`).

```bash
.claude/skills/flagsmith-statguard-ship/scripts/check_experiment.sh \
  --experiment-id "${FLAGSMITH_EXPERIMENT_ID:-1}" \
  --mode "${STATGUARD_MODE:-sandbox}"
```

- Pass `--refresh` to invoke `POST .../results/refresh/` first. Flagsmith enforces a 5-minute refresh throttle (`429 Too Many Requests`); the script handles `429` gracefully and reads cached `GET .../results/`.
- If `status` is not `running`, stop and report the current state.

### Step 2: Evaluate Bayesian, SRM & Guardrail Gates

Run `scripts/evaluate_gate.sh` to apply all four statistical release gates via `statguard evaluate`:

```bash
.claude/skills/flagsmith-statguard-ship/scripts/evaluate_gate.sh \
  --experiment-id "${FLAGSMITH_EXPERIMENT_ID:-1}" \
  --mode "${STATGUARD_MODE:-sandbox}" \
  --json
```

Interpret the deterministic exit code and `verdict`:

- **Exit `2` (`BLOCKED_SRM`, `BLOCKED_COLLECTING_DATA`, `BLOCKED_INCONCLUSIVE`, `BLOCKED_GUARDRAIL`)**:
  - **STOP immediately.** Do not proceed to shipping or code removal.
  - Report `reasons` and `additional_sessions_needed_per_arm` (if `BLOCKED_INCONCLUSIVE`, e.g., Bayesian Mirage where `chance_to_win` looks high like 84% while 95% CI crosses zero).
- **Exit `1`**: Configuration or API error. Check environment keys and `FLAGSMITH_ADMIN_API_URL`.
- **Exit `0` (`SHIP_READY`)**: SRM passes (`p >= 0.001`), minimum data floor passes (`n >= 50`, `sum >= 5`), primary goal 95% credible interval clears zero (`ci_low > 0` and `chance_to_win >= 0.95`), and guardrails show no credible regression. Proceed to Step 3.

### Step 3: Surface Mandatory Human Approval Gate

Before executing any mutation, summarize for the user:
1. Primary goal & guardrail rates, relative lift, 95% credible intervals, `chance_to_win`, and `srm_p_value`.
2. Winning variant (`preloaded_starter` or `control`) to promote.
3. Files and lines targeted for dead-code cleanup (via `statguard scan-dead-code --flag workspace_onboarding_mode --path app --json`).

Instruct the human operator to confirm interactively when running Step 4.

### Step 4: Ship Winner, Archive Flag, Clean Dead Code & Open PR

Run `scripts/ship_and_clean.sh` interactively (do **not** supply `APPROVE` via stdin redirection unless explicitly executing an automated dry-run verification harness):

```bash
.claude/skills/flagsmith-statguard-ship/scripts/ship_and_clean.sh \
  --experiment-id "${FLAGSMITH_EXPERIMENT_ID:-1}" \
  --repo-root "$(pwd)" \
  --mode "${STATGUARD_MODE:-sandbox}"
```

On interactive `APPROVE`, StatGuard performs:
1. `POST /api/v1/environments/{env_key}/experiments/{id}/complete/` with `rollout_decision` and `rollout_variant`.
2. `flagsmith feature update <flag> --archive` (with Management REST `PATCH` fallback).
3. Dead-Code Janitor cleanup across `app/` using `@statguard-flag-*` markers, verifying `rg workspace_onboarding_mode app/` returns `0` matches.
4. Verification inside `app/`: `npm run build && npm test`.
5. Git branch `chore/retire-workspace-onboarding-mode`, commit, and `gh pr create` (use `--skip-pr` or `--dry-run` for local sandbox verification without pushing to GitHub).

- Exit `3` means the human operator declined or aborted at the `APPROVE` prompt; zero Flagsmith or git mutations occurred.

## On-Demand References

Read these only when detailed schemas or exact formulas are needed:
- [references/api-contracts.md](references/api-contracts.md) — Flagsmith CLI v2+ `--jq` filters, Management REST paths, `429` handling, and host-scoped auth rules.
- [references/decision-rules.md](references/decision-rules.md) — Exact Gate 1–6 thresholds, Bayesian Mirage math, and Janitor marker specs.
