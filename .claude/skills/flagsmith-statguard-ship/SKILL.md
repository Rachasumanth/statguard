---
name: flagsmith-statguard-ship
description: Gate Flagsmith experiments (Bayesian CI/SRM/guardrails), enforce human APPROVE, complete rollout, archive flag, and clean dead code.
license: MIT
compatibility: flagsmith CLI v2+, jq, python3 (statguard/app optional)
allowed-tools: "Bash(flagsmith:*) Bash(jq:*) Bash(python3:*) Bash(statguard:*) Bash(git:*) Bash(gh:*)"
metadata:
  author: StatGuard
  version: "2.0.0"
  track: "Toggle Wars Track 04"
---

# Flagsmith StatGuard Ship

Use `scripts/` (`flagsmith --json --jq` + Python stdlib). Never dump raw API JSON/secrets or bypass human `APPROVE`.

1. `scripts/check_experiment.sh --experiment-id ID [--refresh]`
2. `scripts/evaluate_gate.sh --experiment-id ID --json` (`0`=SHIP_READY, `2`=BLOCKED/stop, `1`=error)
3. `scripts/ship_and_clean.sh --experiment-id ID --dry-run --json` — review plan; obtain human `APPROVE`.
4. `scripts/ship_and_clean.sh --experiment-id ID --confirm-approve APPROVE --json` (`3`=aborted).

Refs: `references/api-contracts.md`, `references/decision-rules.md`.
