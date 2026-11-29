# StatGuard + Workspace Sandbox

**StatGuard** is the open-source Bayesian safety gate, JSON-RPC MCP server (`statguard-mcp`), and portable Agent Skill (`flagsmith-statguard-ship`) that makes AI-driven Flagsmith Experimentation production-safe. It prevents coding agents from shipping "90% green" Bayesian mirages or guardrail regressions, enforces a non-bypassable human `APPROVE` gate, and opens an automated dead-code removal PR after rollout.

> ### Why This Matters to Flagsmith
> - **Stops premature AI rollouts:** Enforces Flagsmith's 95% credible intervals, Sample Ratio Mismatch (`srm_p_value >= 0.001`), sample floors (`n >= 50`), and `not_increase` guardrails before any flag flips.
> - **Eliminates post-experiment flag debt:** Pairs Flagsmith CLI v2+ archival with automated JSX/TS dead-code pruning (`janitor.py`) and verified `npm run build && npm test` checks (`rg workspace_onboarding_mode app/` = `0`).
> - **Drop-in Flagsmith ecosystem fit:** Ships as a standalone `agentskills.io` skill (`632` tokens/cycle vs `1,522` raw), a 4-tool MCP stdio server (`statguard-mcp`), and a reusable GitHub Action ([`.github/workflows/statguard-gate.example.yml`](.github/workflows/statguard-gate.example.yml)).

## For Judges — Per-Track Cheat Sheet

| Track | What StatGuard Delivers | Exact Code Entry Point | Proof Artifact | Demo Timestamp |
| :--- | :--- | :--- | :--- | :--- |
| **Track 01**<br>Test Something Real | Live **Workspace Sandbox** A/B test (`workspace_onboarding_mode`: `blank_canvas` vs `preloaded_starter`) with persistent `localStorage` visitor ID, 50/50 `$flag_exposure`, conversion/guardrail `trackEvent` + flush, and `DEFAULT_FLAGS` fallback | [`app/src/components/OnboardingWorkspace.tsx`](app/src/components/OnboardingWorkspace.tsx), [`app/src/utils/visitorId.ts`](app/src/utils/visitorId.ts) | [`proof/cloud-health.log`](proof/cloud-health.log), [`proof/screenshots/`](proof/screenshots/), [`proof/JUDGE_PROOF_INDEX.md`](proof/JUDGE_PROOF_INDEX.md#track-01-4-toggle-wars-wiring-checks) | `0:20–0:55` |
| **Track 02**<br>AI Agents & Feature Flags | 6-stage Bayesian + SRM + guardrail gate (`exit 2`), mandatory human `APPROVE` gate, `janitor.py` cleanup PR, 4-tool MCP server (`statguard-mcp`), and reusable GitHub Action CI gate | [`agent/statguard_agent/mcp_server.py`](agent/statguard_agent/mcp_server.py), [`agent/statguard_agent/gatekeeper.py`](agent/statguard_agent/gatekeeper.py), [`agent/statguard_agent/janitor.py`](agent/statguard_agent/janitor.py), [`.github/workflows/statguard-gate.example.yml`](.github/workflows/statguard-gate.example.yml) | [`proof/bayesian-mirage-block.log`](proof/bayesian-mirage-block.log), [`proof/guardrail-block.log`](proof/guardrail-block.log), [`proof/converged-ship.log`](proof/converged-ship.log), [`proof/dead-code-cleanup.diff`](proof/dead-code-cleanup.diff) | `0:55–2:10` |
| **Track 04**<br>Flagsmith Agent Skills | Portable, standalone `agentskills.io`-validated skill using official `flagsmith api ... --json --jq` projections (`632` full-cycle tokens; `81.34%` inspect+gate payload reduction) | [`.claude/skills/flagsmith-statguard-ship/SKILL.md`](.claude/skills/flagsmith-statguard-ship/SKILL.md), [`.claude/skills/flagsmith-statguard-ship/scripts/`](.claude/skills/flagsmith-statguard-ship/scripts/) | [`proof/skills-ref-validate.log`](proof/skills-ref-validate.log), [`proof/token-usage.md`](proof/token-usage.md) | `2:10–2:30` |

## 3-Command Quickstart (Real Flagsmith Cloud)

Create `.env` from [`.env.example`](.env.example) with your Flagsmith Cloud credentials (never commit `.env`):

```dotenv
STATGUARD_MODE=cloud
FLAGSMITH_CLIENT_KEY=<your_cloud_client_key>
FLAGSMITH_ENVIRONMENT_KEY=<your_cloud_client_key>
FLAGSMITH_API_KEY=<your_cloud_org_api_token>
FLAGSMITH_API_URL=https://edge.api.flagsmith.com/api/v1/
FLAGSMITH_EVENTS_URL=https://events.api.flagsmith.com/
FLAGSMITH_ADMIN_API_URL=https://api.flagsmith.com
VITE_FLAGSMITH_ENV_KEY=<your_cloud_client_key>
VITE_FLAGSMITH_API_URL=https://edge.api.flagsmith.com/api/v1/
VITE_FLAGSMITH_EVENTS_URL=https://events.api.flagsmith.com/
```

Run the 3 commands against real Flagsmith Cloud:

```bash
# 1. Verify Cloud warehouse + idempotently provision flag, metrics, & 50/50 experiment
python3 scripts/setup/provision_flagsmith.py --mode cloud

# 2. Inspect live Cloud experiment using official Flagsmith CLI --json --jq projection
./.claude/skills/flagsmith-statguard-ship/scripts/check_experiment.sh \
  --experiment-id "${FLAGSMITH_EXPERIMENT_ID}" --mode cloud --refresh

# 3. Evaluate Bayesian CI, SRM, and guardrail release gates (exit 0=SHIP_READY, 2=BLOCKED)
./.claude/skills/flagsmith-statguard-ship/scripts/evaluate_gate.sh \
  --experiment-id "${FLAGSMITH_EXPERIMENT_ID}" --mode cloud --no-refresh --json
```

Expected compact output (zero secrets printed; example converged gate + Cloud check):

```json
{"experiment_id":1712,"feature_name":"workspace_onboarding_mode","status":"running","verdict":"BLOCKED_COLLECTING_DATA","srm_p_value":null,"reasons":["Insufficient identities or conversions for inference (n >= 50, conversions >= 5)."]}
```

- **Live Cloud verified entities** ([`proof/cloud-health.log`](proof/cloud-health.log)): Project `56960`, Feature `308209` (`workspace_onboarding_mode`, variant option `38659` `preloaded_starter`), Metrics `1758` (`first_run_completed`, `up`) & `1759` (`session_reset_or_error`, `down`), Experiment `1712` (`running`).
- **Offline deterministic CI double**: Reproducible statistical edge cases (`aa`, `mirage`, `guardrail`, `converged`, `dead-code-cleanup`) execute against [`sandbox/`](sandbox/README.md) so live Cloud experiment `1712` is never poisoned.

---

## System Architecture

```text
+-------------------------------------------------------------------+
|                   Workspace Sandbox Web App (app/)                |
|  React + Vite + TS + @flagsmith/flagsmith@^12.6.0 (useExperiment) |
|  Persistent visitor_id (localStorage) + defaultFlags fallback     |
|                                                                   |
|  Control: blank_canvas         Treatment: preloaded_starter       |
|  Goal:    first_run_completed  Guardrail: session_reset_or_error  |
+-----------------------------+-------------------------------------+
                              |
       SDK Evaluation + Events| (Cloud OR Offline Test Double)
                              v
+-------------------------------------------------------------------+
|              Flagsmith Surface (Cloud OR Local Sandbox)           |
|  Mode "cloud":   edge.api.flagsmith.com + events.api.flagsmith.com|
|                  + api.flagsmith.com (Management API + Warehouse) |
|  Mode "sandbox": sandbox/ CI test double (127.0.0.1:8000)         |
+-----------------------------+-------------------------------------+
                              ^
        CLI v2+ (--json --jq) |  Management API + MCP stdio
          +-------------------+-------------------+
          |                                       |
+---------+--------------------+      +-----------+-----------------+
|   Traffic Simulator          |      |   StatGuard Agent & MCP     |
|   (scripts/traffic/)         |      |   (agent/statguard_agent/)  |
|   @flagsmith/nodejs@^9.5.0   |      |   1. Bayesian Gatekeeper    |
|   Modes: aa, mirage,         |      |   2. Human APPROVE Gate     |
|          guardrail, converged|      |   3. Dead-Code Janitor + PR |
+------------------------------+      |   4. statguard-mcp (4 tools)|
                                      +-----------------------------+
                                                  ^
                                                  | Wrapped by
                              +-------------------+-------------------+
                              | Track 04 Skill + CI GitHub Action     |
                              | .claude/skills/flagsmith-statguard-ship|
                              | .github/workflows/statguard-gate...   |
                              +---------------------------------------+
```

### "Delete Flagsmith Test" Compliance

Removing Flagsmith does **not** leave `app/` unchanged—Flagsmith performs causal product work:
- **Enrolled runtime (`useExperiment('workspace_onboarding_mode')`)**: Splits persistent visitors (`localStorage` key `statguard_visitor_id`) 50/50 between an empty scratchpad ([`BlankCanvasEditor`](app/src/components/BlankCanvasEditor.tsx)) and a pre-populated runnable API/Webhook spec ([`PreloadedStarterEditor`](app/src/components/PreloadedStarterEditor.tsx)), firing `$flag_exposure` only when `FlagSource.SERVER` is active and attributing `first_run_completed` and `session_reset_or_error` under the exact same visitor ID.
- **Unreachable / offline resilience**: `defaultFlags` safely serves `{ workspace_onboarding_mode: { enabled: true, value: 'blank_canvas' } }` and renders `Source: DEFAULT_FLAGS` in `data-testid="flagsmith-status-footer"`.
- **Post-experiment cleanup**: Once StatGuard retires `workspace_onboarding_mode`, [`janitor.py`](agent/statguard_agent/janitor.py) removes the Flagsmith wrapper and losing branch completely so `rg workspace_onboarding_mode app/` returns `0` matches.

---

## Track 02 — MCP Server (`statguard-mcp`), Release Gates & GitHub Action

### 1. StatGuard MCP Server (`statguard-mcp`)

Registered in [`agent/pyproject.toml`](agent/pyproject.toml) as `statguard-mcp = "statguard_agent.mcp_server:main"` (implemented in [`agent/statguard_agent/mcp_server.py`](agent/statguard_agent/mcp_server.py) as a zero-extra-dependency JSON-RPC 2.0 stdio server with `SecretRedactor` output sanitization):

| MCP Tool | Purpose & Safety Guarantees |
| :--- | :--- |
| `statguard_inspect_experiment` | Read-only compact Flagsmith experiment & statistical health snapshot. |
| `statguard_evaluate_gate` | Evaluates SRM, sample floors, 95% Bayesian CI, and guardrails; returns `verdict`, normalized `gate_status` (`BLOCK_MIRAGE`, `BLOCK_GUARDRAIL`, `COLLECTING`, `BLOCK_SRM`, `READY_FOR_APPROVAL`), `block_reasons`, and `credible_intervals`. |
| `statguard_promote_winner` | **Non-bypassable safety**: Always re-evaluates live Flagsmith results first AND requires both `human_approved: true` and `approval_token: "APPROVE"`. Hard-fails (`RefusalError` / `isError: true`) with zero Flagsmith mutations on any block or missing approval. |
| `statguard_cleanup_flag_debt` | Generates deterministic dead-code removal unified diff + PR payload via `janitor.plan_dead_code_cleanup` (dry-run by default; `apply=true` gated by approval). |

### 2. Six Sequential Release Gates

1. **Gate 1 — Sample Ratio Mismatch (`BLOCKED_SRM`, exit `2`)**: Blocks if `srm_p_value < 0.001` (once `total >= 100`).
2. **Gate 2 — Minimum Data Floor (`BLOCKED_COLLECTING_DATA`, exit `2`)**: Blocks if `inference` is `null`, `n < 50`, or occurrence conversions `sum < 5`.
3. **Gate 3 — Primary Goal 95% Credible Interval (`BLOCKED_INCONCLUSIVE`, exit `2`)**: Blocks unless `ci_low > 0` and `chance_to_win >= 0.95` (defeating the Bayesian Mirage and reporting `additional_sessions_needed_per_arm`).
4. **Gate 4 — Guardrail Regression (`BLOCKED_GUARDRAIL`, exit `2`)**: Blocks if any `not_increase` guardrail metric shows credible harm (`ci_low > 0` or `chance_to_win < 0.05`).
5. **Gate 5 — Mandatory Human Approval (`ABORTED`, exit `3`)**: Displays full statistical scorecard + planned code diff and requires exact `APPROVE` confirmation.
6. **Gate 6 — Winner Promotion, Flag Archival & Dead-Code Cleanup (`exit 0`)**: Completes experiment, archives flag via Flagsmith CLI v2+, strips `@statguard-flag-*` regions in `app/`, verifies `rg workspace_onboarding_mode app/` = `0` and `npm run build && npm test`, and opens a PR via `gh pr create`.

### 3. Reusable GitHub Action CI Gate

Drop [`.github/workflows/statguard-gate.example.yml`](.github/workflows/statguard-gate.example.yml) into `.github/workflows/statguard-gate.yml` (supports `pull_request`, `push` `v*`, `workflow_dispatch`, and `workflow_call`) with repository secrets `FLAGSMITH_API_KEY` + `FLAGSMITH_ENV_KEY` and vars `FLAGSMITH_EXP_ID` + `FLAGSMITH_MODE=cloud`. Fails the CI check cleanly whenever `statguard evaluate` exits `2`.

---

## Track 04 — Agent Skill (`flagsmith-statguard-ship`) & Token Efficiency

The standalone, portable skill lives at [`.claude/skills/flagsmith-statguard-ship/`](.claude/skills/flagsmith-statguard-ship/SKILL.md) (`v2.0.0`):

- **100% Self-Contained**: Works standalone if copied into `flagsmith-skills` without `app/`, `sandbox/`, or `statguard` installed (uses official `flagsmith` CLI v2+ `--json --jq` + `jq` + Python stdlib math fallback).
- **Strict Human Approval Pause**: `ship_and_clean.sh` always re-checks statistical gates first and halts for explicit `APPROVE` (`--confirm-approve APPROVE` or interactive prompt, aborting exit `3` otherwise).
- **Validated**: Passes `skills-ref validate`, `skills-ref read-properties`, and `agentskills validate` with exit `0` ([`proof/skills-ref-validate.log`](proof/skills-ref-validate.log)).

### Token-Efficiency Benchmark (`proof/token-usage.json`, `cl100k_base`)

| Workflow Approach | Payload Bytes | Payload Tokens | `SKILL.md` Tokens | Total Context Tokens | Reduction vs. Raw |
| :--- | ---: | ---: | ---: | ---: | :--- |
| **Unassisted Multi-Endpoint Raw Flagsmith API (5 endpoints)** | `5,471` | `1,522` | `0` | `1,522` | `Baseline` |
| **`flagsmith-statguard-ship` (inspect + gate)** | `844` | `284` (`131` check + `153` eval) | `294` | `578` | **81.34%** payload (`62.02%` total) |
| **`flagsmith-statguard-ship` (full cycle w/ `ship --dry-run`)** | `1,061` | `338` (`+ 54` ship dry-run) | `294` | `632` | **77.79%** payload (**58.48%** total, `890` tokens saved) |

---

## Track 01 — Experiment Readings & Traffic Disclosure

> **Traffic Source Disclosure**:
> All statistical edge-case scenarios below (`aa`, `mirage`, `guardrail`, `converged`) use deterministic synthetic visitor sessions generated by [`scripts/traffic/simulate.mjs`](scripts/traffic/simulate.mjs) (`@flagsmith/nodejs@^9.5.0`) emitting real `$flag_exposure`, `first_run_completed`, and `session_reset_or_error` events with explicit `flushEvents()` / `close()`, paired with interactive browser sessions in Workspace Sandbox (`app/`). Destructive negative tests and Dead-Code Janitor execution run against [`sandbox/`](sandbox/README.md) and temporary git worktrees so live Flagsmith Cloud experiment `1712` stays uncontaminated.

| Scenario | Traffic Source | Sessions (`Control` / `Treatment`) | SRM `p`-value | `first_run_completed` (`Control` -> `Treatment`, Lift, 95% CI, Win Prob) | `session_reset_or_error` Guardrail | StatGuard Verdict |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **A/A Baseline (`aa`, seed `101`)** | Simulated (`simulate.mjs`) | `600` (`309` / `291`) | `0.4624` | `31.4%` -> `30.9%`, lift `-1.5%`, 95% CI `[-25.0%, +22.0%]`, win prob `45.1%` | `9.1%` -> `7.9%` (`-12.8%`, healthy) | `BLOCKED_INCONCLUSIVE` |
| **Bayesian Mirage (`mirage`, seed `42`)** | Simulated (`simulate.mjs`) | `502` (`259` / `243`) | `0.4752` | `31.3%` -> `35.0%`, lift `+11.8%`, 95% CI `[-16.1%, +39.7%]`, win prob `79.7%` (`~1141` more/arm) | `8.9%` -> `5.3%` (`-39.8%`, healthy) | `BLOCKED_INCONCLUSIVE` |
| **Guardrail Regression (`guardrail`, seed `42`)** | Simulated (`simulate.mjs`) | `800` (`410` / `390`) | `0.4795` | `30.2%` -> `44.1%`, lift `+45.8%`, 95% CI `[+18.9%, +72.8%]`, win prob `99.96%` | `9.0%` -> `21.5%`, lift `+138.7%`, CI `[+52.4%, +224.9%]`, win prob `0.1%` | `BLOCKED_GUARDRAIL` |
| **Converged Winner (`converged`)** | Simulated (`simulate.mjs`) | `800` (`425` / `375`) | `0.0771` | `30.1%` -> `46.7%`, lift `+54.9%`, 95% CI `[+26.9%, +83.0%]`, win prob `99.99%` | `9.2%` -> `7.2%` (`-21.5%`, healthy) | `SHIP_READY` -> `completed` |

---

## Prerequisites, Local Sandbox & Proof Index

- **Prerequisites**: Node.js `>= 20`, Python `>= 3.11` (`uv`/`uvx`), Flagsmith CLI `v2.0.0+`, `jq`, `rg`, `git`, `gh`, `skills-ref==0.1.1`. Run `./scripts/setup/setup.sh` to verify dependencies.
- **Offline CI Test Double ([`sandbox/README.md`](sandbox/README.md))**: Start `python3 -m sandbox.server --host 127.0.0.1 --port 8000 --no-rate-limit`, provision with `python3 scripts/setup/provision_flagsmith.py --mode sandbox`, launch `app/` (`cd app && npm run dev -- --host 127.0.0.1 --port 5173`), and exercise `aa`, `mirage`, `guardrail`, and `converged` via `scripts/traffic/simulate.mjs`.
- **Verification & Proofs**: See [`proof/JUDGE_PROOF_INDEX.md`](proof/JUDGE_PROOF_INDEX.md) for the complete Source-of-Truth Verification Table, Track 01 4-point wiring audit, [`proof/demo/statguard-demo-2m30s.mp4`](proof/demo/statguard-demo-2m30s.mp4), and [`docs/DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md).
- **Test Suites**: `app/` (`9 passed`), `scripts/traffic/` (`7 passed`), `agent/` (`48 passed` incl. 21 MCP tests), `tests/` (`test_contracts.py` + `test_e2e_statguard.py` — `0` secret leaks).

## Key Flagsmith Integration Gotchas Handled

- **Multivariate variant key preservation**: Created base feature (`--value blank_canvas --enabled`) first, then `feature variant add --key preloaded_starter`—never `--variants` on `feature create`, which omits keys and drops `$flag_exposure` attribution.
- **Host-scoped CLI v2+ credentials**: Automatically exports `FLAGSMITH_API_KEY_<host>_<port>` or `FLAGSMITH_ACCESS_TOKEN_<host>_<port>` whenever `FLAGSMITH_ADMIN_API_URL` is not `https://api.flagsmith.com`.
- **Events URL path convention**: SDKs append `v1/events` to `eventsApiUrl` (`https://events.api.flagsmith.com/` -> `/v1/events`; `http://127.0.0.1:8000/api/` -> `/api/v1/events`).
- **5-minute `results/refresh/` throttle**: Handles HTTP `429` (`Retry-After`) gracefully and falls back to cached `GET .../results/`.
- **Event buffer flushing**: Browser SDK calls `await flagsmith.flushEvents()` on events & `beforeunload`/`pagehide`; Node simulator calls `await flagsmith.flushEvents()` and `await flagsmith.close()` in `try/finally`.
