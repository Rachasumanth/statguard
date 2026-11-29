---
name: flagsmith-statguard-ship
description: Preflight Flagsmith setups, gate Bayesian CI/SRM/guardrails (OSS fallback), enforce prod guard & APPROVE, snapshot/rollback, ship winner, archive, and clean code.
license: MIT
compatibility: flagsmith CLI v2+, jq, python3 (statguard/app optional)
allowed-tools: "Bash(flagsmith:*) Bash(jq:*) Bash(python3:*) Bash(statguard:*) Bash(git:*) Bash(gh:*)"
metadata:
  author: StatGuard
  version: "2.1.0"
  track: "Toggle Wars Track 04"
---

# Flagsmith StatGuard Ship

Use `scripts/` (`flagsmith --json --jq` + stdlib). Never dump raw JSON/secrets, bypass `APPROVE`, or mutate prod without `--allow-prod`.

1. `scripts/doctor.sh --experiment-id ID --json` (preflight setup & OSS readiness)
2. `scripts/check_experiment.sh --experiment-id ID [--refresh]`
3. `scripts/evaluate_gate.sh --experiment-id ID --json` (`0`=SHIP_READY, `2`=BLOCKED)
4. `scripts/ship_and_clean.sh --experiment-id ID --dry-run --json` -> human `APPROVE`
5. `scripts/ship_and_clean.sh --experiment-id ID --confirm-approve APPROVE [--allow-prod] --json` (`3`=aborted)

Refs: `references/api-contracts.md`, `references/decision-rules.md`.
