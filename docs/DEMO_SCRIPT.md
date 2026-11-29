# Toggle Wars Live Screen-Recording Demo Guide (2:30 Exact Cut)

**Target Runtime**: `2:30` (150 seconds) — aligned across **Track 01** (`StatGuard — API Contract Bench`), **Track 02** (`statguard doctor`, Bayesian Gate, HMAC `statguard confirm`, `statguard-mcp`, & `janitor.py`), **Track 03** (`deploy/docker-compose.oss.yml` & `local_oss_fallback`), and **Track 04** (`flagsmith-statguard-ship` CLI `v2.0.0` Skill).

**Recording Pre-Flight Checklist**:
1. Terminal font >= 15pt, high contrast; browser viewport `1440x900` (incognito window).
2. **Never open, echo, or print `.env`, `.env.oss`, or `.env.sandbox` credentials on screen.**
3. Have ready:
   - Browser tabs:
     * **Flagsmith Cloud Dashboard** (Project `56960`, Feature `308209` `workspace_onboarding_mode`, Experiment `1712`) — or **Self-Hosted OSS Flagsmith** (`http://127.0.0.1:8000` booted via `./scripts/setup/setup_oss.sh`).
     * **StatGuard — API Contract Bench** (`cd app && npm run dev -- --host 127.0.0.1 --port 5173`).
   - Terminal 1 (Demo Runner): pre-seeded isolated worktree `/tmp/statguard-demo` for `statguard` / `.claude/skills/flagsmith-statguard-ship/scripts/` (`mirage`, `guardrail`, `converged`, `statguard confirm <challenge_id>`).
   - Terminal 2 (Verification): `skills-ref validate .claude/skills/flagsmith-statguard-ship` and `cat proof/token-usage.md`.

---

## Step-by-Step Live Recording Storyboard (2m30s)

### 0:00 – 0:20 | The Hook: Bayesian Mirage & Abandoned Flag Debt (20s)
- **Action on Screen**:
  - Show split view of two failure modes when AI coding agents automate Flagsmith rollouts:
    1. A naive dashboard badge showing **`79.7%` chance to win** while the 95% credible interval spans negative territory (**`[-16.1%, +39.7%]`**) — a **Bayesian Mirage**.
    2. Abandoned `workspace_onboarding_mode` JSX branches lingering in `OnboardingWorkspace.tsx`.
- **Narration**:
  > "Give an AI coding agent access to your feature flags, and two things break fast: it ships an experiment the moment a dashboard looks '80% green' even when the 95% credible interval still crosses zero—and it leaves dead flag branches in production. **StatGuard** fixes both across Flagsmith Cloud and Self-Hosted OSS."

---

### 0:20 – 0:55 | Live Cloud / OSS Setup, TelemetryHUD & `?variant=` Preview (35s)
- **Action on Screen**:
  1. Flash **Flagsmith Cloud** (Project `56960`, Experiment `1712` `running`, 50/50 split) alongside [`proof/cloud-health.log`](../proof/cloud-health.log) — or mention `./scripts/setup/setup_oss.sh` booting **`flagsmith/flagsmith:2.295.2` + `postgres:15-alpine`** in 1 command.
  2. Switch to **StatGuard — API Contract Bench** (`app/`):
     - Point out the expanded **Live Flagsmith Telemetry HUD** (`Connection: Cloud edge.api.flagsmith.com` / `OSS Flagsmith`, `Flag: workspace_onboarding_mode`, `Source: SERVER`, persistent `statguard_visitor_id`).
     - Click **`?variant=blank_canvas`** and **`?variant=preloaded_starter`** in the HUD to show **`PREVIEW OVERRIDE (non-tracking)`** side-by-side UX contrast (blank scratchpad vs preloaded API contract suite).
     - Switch back to **Live Flagsmith**, click **Run Live HTTP Probe**, and show **`$flag_exposure`** + **`first_run_completed`** transition from `Pending` -> `Flushed` in the Telemetry HUD event stream.
     - Briefly toggle browser DevTools Offline to show **`DEFAULT_FLAGS`** fallback (`Source: DEFAULT_FLAGS`, `Target: Fallback Default`) — passing the **"delete Flagsmith test"**.
- **Narration**:
  > "In Track 01 and Track 03, StatGuard — API Contract Bench runs on Flagsmith Cloud or 1-command self-hosted OSS Flagsmith 2.295.2. Our live Telemetry HUD shows real `$flag_exposure` and `first_run_completed` flushes, `?variant=` lets engineers preview both arms without polluting metrics, and disconnecting Flagsmith safely falls back to `DEFAULT_FLAGS`."

---

### 0:55 – 1:30 | `statguard doctor`, Bayesian Mirage Block & Guardrail Block (35s)
- **Action on Screen** (Terminal 1):
  1. Run preflight **Experiment Doctor**:
     ```bash
     statguard --mode sandbox doctor --experiment-id 1 --json
     ```
     Highlight the 7 checks (`multivariate_options`, `control_baseline_weight`, `goal_and_guardrail_metrics`, `inference_or_raw_stats`, `client_sdk_flags`, `gojq_cli_compatibility`, `warehouse_status` — noting OSS `inference: null` `local_oss_fallback` readiness).
  2. Run `evaluate_gate.sh` (or MCP `statguard_evaluate_gate`) on the `502`-session **Bayesian Mirage** dataset:
     ```bash
     ./.claude/skills/flagsmith-statguard-ship/scripts/evaluate_gate.sh --experiment-id 1 --mode sandbox --json
     ```
     Point to: `verdict: "BLOCKED_INCONCLUSIVE"` (exit `2`), `chance_to_win: 0.797375` (`79.7%`), `lift: +11.8%`, `95% CI: [-16.1%, +39.7%]`, `additional_sessions_needed_per_arm: 1141`.
  3. Show **Guardrail Regression** (`800` sessions, [`proof/guardrail-block.log`](../proof/guardrail-block.log)):
     - Primary `first_run_completed` surges (`+45.8%`, `99.96%` win prob), while `session_reset_or_error` spikes **`+138.7%`** (`CI [+52.4%, +224.9%]`) -> **`BLOCKED_GUARDRAIL`** (exit `2`).
- **Narration**:
  > "Before evaluating, `statguard doctor` catches silent setup errors like unkeyed variants or missing guardrails—and activates local Welch/Bayesian math whenever self-hosted OSS returns `inference: null`. On our 502-session Bayesian Mirage, 79.7% win probability still crosses zero, so StatGuard blocks with exit 2 and computes 1,141 more sessions per arm. Even at +45.8% primary lift, a guardrail spike triggers `BLOCKED_GUARDRAIL`."

---

### 1:30 – 2:10 | Challenge-Response `statguard confirm`, Snapshot & Janitor Cleanup PR (40s)
- **Action on Screen** (Terminal 1):
  1. Evaluate the converged `800`-session experiment (`+54.9%` lift, 95% CI `[+26.9%, +83.0%]`, `99.99%` win prob, `srm_p_value: 0.0771`, guardrail `-21.5%`):
     - Show MCP `statguard_evaluate_gate` returning `READY_FOR_APPROVAL` + an HMAC **`challenge_id`** (`statguard_promote_winner` refuses any static `"APPROVE"` string!).
     - Run the out-of-band human TTY confirmation:
       ```bash
       statguard confirm <challenge_id>
       ```
       Type `APPROVE` live (or run `statguard ship` / `ship_and_clean.sh` interactive `APPROVE`, noting `--allow-prod` protection on `prod` envs).
  2. Highlight the execution steps:
     - Pre-write snapshot saved to `.statguard/snapshots/...json` + 1-line `flagsmith` rollback command printed.
     - Flagsmith experiment marked `completed` (`rollout_decision: "variant"`).
     - Feature `workspace_onboarding_mode` archived via Flagsmith CLI v2+ (verified by readback).
     - `janitor.py` strips losing `BlankCanvasEditor.tsx` & `experiment.test.tsx`:
       ```bash
       rg workspace_onboarding_mode app/   # 0 hits (exit 1)
       cd app && npm run build && npm test # PASS (9 core tests)
       ```
     - Show clean commit on `chore/retire-workspace-onboarding-mode` & [`proof/cleanup-pr.json`](../proof/cleanup-pr.json).
- **Narration**:
  > "At 800 converged sessions, agents still cannot self-approve: `statguard_evaluate_gate` issues an HMAC `challenge_id` that only a human in a real terminal can confirm with `statguard confirm`. StatGuard saves a pre-write rollback snapshot, completes the experiment, archives the flag, strips every dead branch with zero `rg` hits, verifies `npm run build && npm test`, and opens the cleanup PR."

---

### 2:10 – 2:30 | Track 04 `flagsmith v2.0.0` CLI Skill & Token Benchmark (20s)
- **Action on Screen** (Terminal 2):
  1. Run:
     ```bash
     skills-ref validate .claude/skills/flagsmith-statguard-ship
     cat proof/token-usage.md
     ```
  2. Highlight exact 6-endpoint `cl100k_base` parity:
     - Raw unassisted Flagsmith API (6 endpoints): **`1,960` tokens** (`6,859` bytes).
     - `flagsmith-statguard-ship` (`flagsmith v2.0.0 --json --jq`): **`353` inspect+gate payload tokens** (**`81.99%` reduction**); **`826` full-cycle tokens** including `SKILL.md` (`326`), `doctor.sh` (`82`), `check_experiment.sh` (`141`), `evaluate_gate.sh` (`212`), and `ship_and_clean.sh --dry-run` (`65`) — **`57.86%` total reduction** (`1,134` tokens saved).
  3. Closing card: `.claude/skills/flagsmith-statguard-ship/`, `statguard-mcp` (5 tools), `deploy/docker-compose.oss.yml`, and `.github/workflows/ci.yml` + `statguard-gate.example.yml`.
- **Narration**:
  > "For Track 04, `flagsmith-statguard-ship` passes `skills-ref validate` with exit 0 and projects 6 Flagsmith CLI endpoints down by 81.99%—just 826 full-cycle tokens. With Track 01 live bench, Track 02 MCP + Janitor, Track 03 OSS Compose, and Track 04 CLI skill, Flagsmith experimentation is production-safe for AI agents."
