# StatGuard Statistical Decision, Safety & Cleanup Rules (On-Demand)

## 1. Flagsmith Stats Engine Parity & OSS Local Fallback

- `STATGUARD_MIN_IDENTITIES = 50` per arm
- `STATGUARD_MIN_CONVERSIONS = 5` per arm (occurrence metrics)
- `STATGUARD_MIN_CHANCE_TO_WIN = 0.95`
- `STATGUARD_SRM_ALPHA = 0.001` (`srm_p_value < 0.001` indicates broken randomization)
- `Z_95 = 1.959963984540054` (Delta-method 95% credible interval on relative lift)
- **OSS `inference: null` Local Math Fallback**: Self-hosted Flagsmith OSS without a managed warehouse returns `inference: null` (and may return `srm_p_value: null`). When raw counts `(n, sum, sum_squares)` satisfy the data floors (`sum_squares = sum` for `occurrence` if omitted), `_statguard_lib.py` computes sample variance `1/(n-1)`, Welch delta-method SE, 95% credible interval, `chance_to_win`, and chi-squared SRM p-value identically to Flagsmith's engine and tags `inference_source: "local_oss_fallback"`.

## 2. Gates 1–4 (`evaluate_gate.sh`)

| Gate | Condition | Verdict | Exit Code |
| :--- | :--- | :--- | :--- |
| Gate 1: SRM | `srm_p_value != null && srm_p_value < 0.001` | `BLOCKED_SRM` | `2` |
| Gate 2: Data Floor | `(inference == null && local_fallback == null)` OR `n < 50` OR (`occurrence` and `sum < 5`) | `BLOCKED_COLLECTING_DATA` | `2` |
| Gate 4: Guardrail (`not_increase`) | `ci_low > 0` OR `chance_to_win < 0.05` (credible regression) | `BLOCKED_GUARDRAIL` | `2` |
| Gate 3: Primary Goal (`increase`) | `ci_low <= 0` OR `chance_to_win < 0.95` | `BLOCKED_INCONCLUSIVE` | `2` |
| All Pass | Gates 1–4 satisfied across all attached metrics | `SHIP_READY` | `0` |

### Prompt-Injection & Unicode Safety
Untrusted remote Flagsmith fields (`feature.name`, `experiment.hypothesis`, `metric.name`, `environment.name`) have invisible/BiDi/control Unicode characters (`Cf`, `Cc`, `Cs`) stripped and hypotheses wrapped in `<hypothesis>...</hypothesis>` fences before display.

## 3. Production Guard, Pre-Write Snapshot & Gates 5–6 (`ship_and_clean.sh`)

- **Production Guard (`--allow-prod` / `STATGUARD_ALLOW_PROD`)**: Any environment matching `prod|production|live` (case-insensitive) refuses live mutations with exit `1` unless `--allow-prod` or `STATGUARD_ALLOW_PROD=1` is passed (`--dry-run` still previews and reports `prod_guard_required: true`).
- **Gate 5 (Hard Human Approval Pause)**: Always re-runs `evaluate_gate.sh` first (cannot bypass `BLOCKED_*`). Requires interactive exact `APPROVE` or `--confirm-approve APPROVE`; otherwise aborts with exit `3`.
- **Pre-Write Snapshot & 1-Line Rollback**: Before calling `complete/` or `--archive`, captures `environment`, `experiment`, `feature` (`api` + `flagsmith feature get`) to `.statguard/snapshots/exp-<id>-<flag>-<ts>.json` (no secrets) and prints a 1-line `flagsmith feature update <flag> --unarchive ...` rollback command.
- **Gate 6 (Complete + Verified Archive + Honest Cleanup)**:
  1. `flagsmith api .../complete/ -X POST --json --jq`
  2. `flagsmith feature update <flag> --archive --yes --json` (stderr isolated) + readback verification of `is_archived: true` (with `PATCH` fallback).
  3. If `statguard_agent` + `--app-dir` exist: removes `@statguard-flag-*` dead code, runs `npm run build && npm test`, verifies branch in git, and opens PR unless `--skip-pr` (`cleanup_mode: "statguard_janitor"`).
  4. Without `statguard_agent` (standalone): scans/previews diff without modifying files or fabricating git state (`cleanup_mode: "manual_diff_only"`, `branch: null`, `pr_url: null`).
