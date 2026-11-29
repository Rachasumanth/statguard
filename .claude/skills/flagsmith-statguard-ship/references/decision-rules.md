# StatGuard Statistical Decision & Cleanup Rules (On-Demand)

## 1. Flagsmith Stats Engine Parity Constants

- `STATGUARD_MIN_IDENTITIES = 50` per arm
- `STATGUARD_MIN_CONVERSIONS = 5` per arm (occurrence metrics)
- `STATGUARD_MIN_CHANCE_TO_WIN = 0.95`
- `STATGUARD_SRM_ALPHA = 0.001` (`srm_p_value < 0.001` indicates broken randomization)
- `Z_95 = 1.959963984540054` (Delta-method 95% credible interval on relative lift)

## 2. Gates 1–4 (`evaluate_gate.sh`)

| Gate | Condition | Verdict | Exit Code |
| :--- | :--- | :--- | :--- |
| Gate 1: SRM | `srm_p_value != null && srm_p_value < 0.001` | `BLOCKED_SRM` | `2` |
| Gate 2: Data Floor | `inference == null` OR `n < 50` OR (`occurrence` and `sum < 5`) | `BLOCKED_COLLECTING_DATA` | `2` |
| Gate 4: Guardrail (`not_increase`) | `ci_low > 0` OR `chance_to_win < 0.05` (credible regression) | `BLOCKED_GUARDRAIL` | `2` |
| Gate 3: Primary Goal (`increase`) | `ci_low <= 0` OR `chance_to_win < 0.95` | `BLOCKED_INCONCLUSIVE` | `2` |
| All Pass | Gates 1–4 satisfied across all attached metrics | `SHIP_READY` | `0` |

### Bayesian Mirage Example
With `control: 75/247 (30.4%)` and `preloaded_starter: 89/255 (34.9%)`:
- `lift = +14.9%`, `chance_to_win = ~84%` (tempting in naive dashboards)
- `95% CI = [-14.1%, +44.0%]` crosses `0` -> Gate 3 **BLOCKS** (`BLOCKED_INCONCLUSIVE`) and computes `additional_sessions_needed_per_arm` using `ceil(avg_n * ((se_obs / (lift / Z_95))^2 - 1))`.

## 3. Gates 5–6 (`ship_and_clean.sh`)

- **Gate 5 (Hard Human Approval Pause)**: Always re-runs `evaluate_gate.sh` first (cannot bypass `BLOCKED_*`). Before any Flagsmith mutation or PR, prints scorecard + cleanup plan and requires either interactive exact `APPROVE` or explicit `--confirm-approve APPROVE`. Any other input aborts with exit `3` and zero mutations.
- **Gate 6 (Complete + Archive + Optional Dead-Code Cleanup + PR)**:
  1. `flagsmith api .../complete/ -X POST --json --jq`
  2. `flagsmith feature update <flag> --archive --json --jq` (with `flagsmith api ... -X PATCH` fallback)
  3. If `--app-dir` (or `app/`) exists with `statguard` markers:
     - `// @statguard-flag-select-start: <flag>` ... `// @statguard-flag-variant: active|<key>` ... `// @statguard-flag-variant-end` ... `// @statguard-flag-select-end: <flag>` (delete `active` and losing blocks; unwrap winner).
     - Line 1 `// @statguard-flag-only-for: <key>` (delete losing files; strip marker from winner).
     - Line 1 `// @statguard-flag-only-during-experiment: <flag>` (delete file).
     - Verify `rg <flag> app/` returns `0` matches and `npm run build && npm test` passes.
  4. Commit on `chore/retire-<kebab-flag>` and open PR via `gh pr create` (unless `--skip-pr` or `--dry-run`).
