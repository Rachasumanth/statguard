# Toggle Wars Demo Video Script & Storyboard (2:30 Exact Cut)

**Target Runtime**: `2:30` (150 seconds) — aligned across **Track 01** (Workspace Sandbox), **Track 02** (StatGuard CLI, `statguard-mcp`, & GitHub Action), and **Track 04** (`flagsmith-statguard-ship` Agent Skill).

**Recording Pre-Flight Checklist**:
1. Terminal font >= 15pt, high contrast; browser viewport `1440x900` (incognito window).
2. Never open, echo, or print `.env` / `.env.sandbox` credentials on screen.
3. Have ready:
   - Browser tabs: **Flagsmith Cloud Dashboard** (Project `56960`, Feature `308209` `workspace_onboarding_mode`, Experiment `1712`) and **Workspace Sandbox** (`app/`).
   - Terminal 1: `statguard` / `.claude/skills/flagsmith-statguard-ship/scripts/` ready against deterministic scenarios (`mirage`, `guardrail`, `converged` in isolated worktree).
   - Terminal 2: `agentskills validate .claude/skills/flagsmith-statguard-ship` and `proof/token-usage.md`.

---

## Storyboard & Script

### 0:00 – 0:20 | The Real Danger: "90% Green" Bayesian Mirage & Stale Flag Debt (20s)
- **Visual**: Split-screen hook showing two production failure modes when AI agents automate Flagsmith rollouts:
  1. An experiment badge showing `~80–90%` chance to win while the 95% credible interval spans negative territory (`[-16.1%, +39.7%]`) — a **Bayesian Mirage**.
  2. Abandoned `workspace_onboarding_mode` JSX branches left behind after rollout.
- **Narration**:
  > "Give an AI coding agent access to your feature flags, and two things go wrong fast: it ships an experiment the moment a dashboard looks '90% green' even when the 95% credible interval still crosses zero—and it leaves dead flag branches behind in production. **StatGuard** fixes both with a Flagsmith-native Bayesian safety gate, MCP server, official Agent Skill, and automated dead-code janitor."

---

### 0:20 – 0:55 | Live Flagsmith Cloud Setup & Workspace Sandbox App (35s)
- **Visual**:
  - Show **Flagsmith Cloud** dashboard (`project 56960`, `feature 308209` `workspace_onboarding_mode`, metrics `1758` `first_run_completed` & `1759` `session_reset_or_error`, experiment `1712` `running`, 50/50 split) alongside `proof/cloud-health.log`.
  - Switch to **Workspace Sandbox** (`app/`):
    - Visitor 1 sees `BlankCanvasEditor` (`blank_canvas`, `Variant: control`, `Source: SERVER`, persistent `statguard_visitor_id` in `flagsmith-status-footer`).
    - Click **New Visitor ID** -> Visitor 2 receives `PreloadedStarterEditor` (`preloaded_starter`), clicks **Run Spec**, firing `first_run_completed` (`trackEvent` + `flushEvents()`).
    - Briefly block network to show `DEFAULT_FLAGS` fallback (`blank_canvas`, `Source: DEFAULT_FLAGS`) — passing the **"delete Flagsmith test"**.
- **Narration**:
  > "In Track 01, Workspace Sandbox runs a live Flagsmith Cloud experiment on `workspace_onboarding_mode`—project 56960, experiment 1712—testing whether a `PreloadedStarterEditor` lifts `first_run_completed` over `BlankCanvasEditor` without raising `session_reset_or_error`. Identities persist in `localStorage`, events flush before unload, and disconnecting Flagsmith safely falls back to `DEFAULT_FLAGS`."

---

### 0:55 – 1:30 | Blocking Bayesian Mirage & Guardrail Regression (35s)
- **Visual**:
  - Run `evaluate_gate.sh` (or `statguard_evaluate_gate` via `statguard-mcp`) on the `502`-session **Bayesian Mirage** dataset:
    - `chance_to_win`: `79.7%`, `lift`: `+11.8%`, `95% CI`: `[-16.1%, +39.7%]`.
    - Output: `BLOCKED_INCONCLUSIVE` / `BLOCK_MIRAGE` (exit `2`), `additional_sessions_needed_per_arm: 1141`.
  - Show **Guardrail Regression** (`800` sessions, `proof/guardrail-block.log`):
    - Primary `first_run_completed` looks great (`+45.8%`, `99.96%` win prob), while `session_reset_or_error` spikes `+138.7%` (`CI [+52.4%, +224.9%]`).
    - Output: `BLOCKED_GUARDRAIL` (exit `2`).
- **Narration**:
  > "Now watch StatGuard protect Flagsmith. On a 502-session Bayesian Mirage with nearly 80% win probability, the 95% credible interval still spans negative lift—so StatGuard blocks with exit code 2 and calculates how many more sessions per arm are needed. Even when primary conversions surge 45.8%, if our `session_reset_or_error` guardrail regresses, `BLOCKED_GUARDRAIL` halts the release automatically."

---

### 1:30 – 2:10 | Converged Experiment, Mandatory Human Approval & Dead-Code Cleanup PR (40s)
- **Visual**:
  - Run `ship_and_clean.sh` on the converged `800`-session experiment (`+54.9%` lift, 95% CI `[+26.9%, +83.0%]`, `99.99%` win prob, `srm_p_value: 0.0771 >= 0.001`, guardrail `-21.5%`).
  - Hold on the **mandatory Human Approval Pause**:
    `Type APPROVE to ship winner and clean up flag:`
  - Type `APPROVE` live (note: `statguard_promote_winner` in `statguard-mcp` enforces the same non-bypassable live gate + `human_approved=true` & `approval_token="APPROVE"`).
  - Watch StatGuard + `janitor.py` execute:
    1. Complete Flagsmith experiment (`rollout_decision: "variant"`).
    2. Archive `workspace_onboarding_mode` via Flagsmith CLI v2+.
    3. Strip losing `blank_canvas` branch (`rg workspace_onboarding_mode app/` = `0` hits).
    4. Pass `npm run build && npm test` inside `app/` and open the cleanup PR (`chore/retire-workspace-onboarding-mode`).
- **Narration**:
  > "Once traffic converges at 800 sessions with clean SRM and healthy guardrails, StatGuard still refuses to auto-ship—pausing for explicit human `APPROVE`. Confirming `APPROVE` completes the experiment, archives the flag in Flagsmith, invokes `janitor.py` to strip every dead branch with zero remaining references, verifies `npm run build && npm test`, and opens a clean GitHub PR."

---

### 2:10 – 2:30 | Track 04 Token Benchmark & Flagsmith Ecosystem Drop-In Readiness (20s)
- **Visual**:
  - Run `agentskills validate .claude/skills/flagsmith-statguard-ship` -> `Valid skill` (exit `0`).
  - Show `proof/token-usage.md` (`cl100k_base` benchmark):
    - Unassisted raw Flagsmith API (5 endpoints): `1,522` tokens (`5,471` bytes).
    - `flagsmith-statguard-ship` (`flagsmith --json --jq` + `SKILL.md`): `294` (`SKILL.md`) + `131` (`check`) + `153` (`eval`) + `54` (`ship --dry-run`) = **`632` total tokens** (**`81.34%`** inspect+gate payload reduction; **`58.48%`** full-cycle context reduction).
  - Quick closing card listing drop-in artifacts: `.claude/skills/flagsmith-statguard-ship/`, `statguard-mcp` (4 MCP tools), and `.github/workflows/statguard-gate.example.yml`.
- **Narration**:
  > "For Track 04, our `flagsmith-statguard-ship` skill validates cleanly with `agentskills`, runs standalone via Flagsmith CLI `--json --jq` projections, and cuts full-cycle context to just 632 tokens—an 81.3% payload reduction. Paired with `statguard-mcp` and our plug-and-play GitHub Action, Flagsmith experimentation is ready for production AI agents."
