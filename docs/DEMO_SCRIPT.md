# Toggle Wars Demo Video Script & Shotlist (2:30 Exact Cut)

**Target Runtime**: `2:30` (150 seconds) — aligned to the Toggle Wars 25% Demo Scorecard rubric across **Track 01** (Workspace Sandbox), **Track 02** (StatGuard), and **Track 04** (`flagsmith-statguard-ship`).

**Recording Pre-Flight Checklist**:
1. Terminal font >= 15pt, high contrast; browser viewport `1440x900` (incognito window so no extensions clutter the UI).
2. Ensure `.env` / `.env.sandbox` are NEVER opened or echoed on screen.
3. Have three prepared states ready:
   - Browser tabs: Workspace Sandbox (`blank_canvas` & `preloaded_starter` via New Visitor ID / Cloud or Sandbox) + Flagsmith Experimentation results view.
   - Terminal 1: `sandbox` or `cloud` session running `scripts/traffic/simulate.mjs --mode mirage --count 502` and `--mode converged --count 800`.
   - Terminal 2: Clean repo worktree (or branch) ready to run `statguard ship` with live interactive `APPROVE` and `agentskills validate`.

---

## Shotlist & Script

### 0:00 – 0:15 | Hook & Problem Framing (15s)
- **Visual**: Quick split-screen title card / terminal overlay showing two real failure modes:
  1. A green "84% chance to win" dashboard badge hiding a 95% credible interval of `[-14.1%, +44.0%]` (**Bayesian Mirage**).
  2. Production JSX cluttered with abandoned `if (flag)` branches months after rollout.
- **Narration**:
  > "Most feature-flag teams ship experiments the moment a dashboard turns green—even when the 95% credible interval still crosses zero—and leave dead flag branches behind for months. **StatGuard + Workspace Sandbox** fixes both: a real Flagsmith behavioral A/B test guarded by a Bayesian release agent, a mandatory human approval gate, and automated dead-code cleanup."

---

### 0:15 – 1:00 | Track 01: Live App, "Delete Flagsmith Test" & Results Disclosure (45s)
- **Visual (`0:15–0:35`)**:
  - Open **Workspace Sandbox** (Developer Prompt & API Spec Playground).
  - Show visitor 1 assigned to `blank_canvas` (empty editor) and inspect the `flagsmith-status-footer` (`Flag: workspace_onboarding_mode`, `Value: blank_canvas`, `Variant: control`, `Source: SERVER`, `Visitor ID: vis_...`).
  - Click **New Visitor ID** (or show second session) -> visitor receives `preloaded_starter` (interactive runnable webhook/API spec preloaded). Click **Run Spec** -> show `first_run_completed` event emitted & flushed (`flushEvents()`).
  - Briefly show offline fallback (`DEFAULT_FLAGS` -> `blank_canvas` when Flagsmith API is blocked/unreachable) to demonstrate the **"delete Flagsmith test"**.
- **Visual (`0:35–1:00`)**:
  - Switch to Flagsmith Experimentation results UI (and/or CLI JSON summary) showing:
    - Primary goal: `first_run_completed` (`occurrence`, `increase`).
    - Guardrail metric: `session_reset_or_error` (`occurrence`, `not_increase`).
    - Show command `node scripts/traffic/simulate.mjs --mode mirage --count 502` on terminal.
- **Narration**:
  > "Workspace Sandbox tests a real onboarding hypothesis using `@flagsmith/flagsmith` 12.6+: does a preloaded starter spec increase `first_run_completed` without increasing our guardrail `session_reset_or_error`? Identity sticks in `localStorage`, events flush before unload, and blocking Flagsmith cleanly collapses the app to its default `blank_canvas`—passing the delete Flagsmith test. For transparent evaluation, our Flagsmith results combine live playground visits with cleanly disclosed deterministic sessions from our `@flagsmith/nodejs` traffic simulator."

---

### 1:00 – 2:00 | Track 02: Bayesian Mirage Block, Human `APPROVE` Gate & Cleanup PR (60s)
- **Visual (`1:00–1:22`)**:
  - Run `.claude/skills/flagsmith-statguard-ship/scripts/evaluate_gate.sh --experiment-id 1 --mode sandbox` on the 502-session `mirage` dataset (seed `42`).
  - Highlight terminal output:
    - `chance_to_win`: `79.7%`, `lift`: `+11.8%`, `95% CI`: `[-16.1%, +39.7%]` (or `~84%` / `[-14.1%, +44.0%]` on seeded scenario).
    - Verdict: `BLOCKED_INCONCLUSIVE` (exit code `2`) + `additional_sessions_needed_per_arm` (`~1141`).
  - Briefly show `BLOCKED_GUARDRAIL` check (`proof/guardrail-block.log`) where primary goal passes (`+45.8%`, `99.96%` win prob) while `session_reset_or_error` regresses (`+138.7%`).
- **Visual (`1:22–1:42`)**:
  - Run converged traffic (`--mode converged --count 800`) and launch:
    ```bash
    .claude/skills/flagsmith-statguard-ship/scripts/ship_and_clean.sh --experiment-id 1 --repo-root . --mode sandbox
    ```
  - Hold on the interactive terminal pause showing the scorecard (`+54.9%` lift, `95% CI` `[+26.9%, +83.0%]`, `99.99%` win prob, `srm_p_value: 0.0771 >= 0.001`, guardrail flat), planned dead-code removal diff, and prompt:
    `Type APPROVE to ship winner and clean up flag:`
  - Type `APPROVE` live on camera.
- **Visual (`1:42–2:00`)**:
  - Show StatGuard automatically:
    1. Completing the Flagsmith experiment (`rollout_decision: "variant"`).
    2. Archiving `workspace_onboarding_mode` via Flagsmith CLI v2+.
    3. Stripping `blank_canvas` branches (`rg workspace_onboarding_mode app/` -> `0` hits).
    4. Passing `npm run build && npm test` inside `app/`.
    5. Opening the clean GitHub PR (`chore/retire-workspace-onboarding-mode` / `gh pr create` output).
- **Narration**:
  > "Next, StatGuard evaluates the Bayesian Mirage dataset. Even at ~80% win probability, the 95% credible interval still spans negative territory—so StatGuard blocks the rollout with exit code 2 and tells us how many more sessions per arm we need. Once traffic converges to 800 sessions with our guardrail flat, StatGuard unlocks the ship gate—but still halts for explicit human `APPROVE` confirmation. Typing `APPROVE` completes the experiment, archives the flag in Flagsmith, strips every losing branch from `app/`, verifies zero remaining flag references and passing builds/tests, and opens a clean GitHub PR."

---

### 2:00 – 2:30 | Track 04: `agentskills` Validation & Token Efficiency (30s)
- **Visual (`2:00–2:15`)**:
  - Run `agentskills validate .claude/skills/flagsmith-statguard-ship` (and `uvx --from skills-ref==0.1.1 agentskills read-properties .claude/skills/flagsmith-statguard-ship`) -> show `Valid skill` exit `0`.
  - Show `.claude/skills/flagsmith-statguard-ship/scripts/check_experiment.sh` highlighting `flagsmith api ... --json --jq ...`.
- **Visual (`2:15–2:30`)**:
  - Display `proof/token-usage.md` side-by-side comparison table (`cl100k_base` tokenizer):
    - Unassisted raw multi-endpoint Flagsmith API payloads: `1,522` tokens (`5,471` bytes).
    - `flagsmith-statguard-ship` (`--json --jq` + `statguard` projected payloads): `971` tokens (`3,164` bytes) — **36.2% payload token reduction** (`551` tokens saved per evaluation cycle; `2,607` total including `SKILL.md`).
- **Narration**:
  > "Finally, we packaged this entire workflow as `flagsmith-statguard-ship`, a Track 04 Agent Skill validated cleanly against the `agentskills.io` spec with `skills-ref`. By projecting Flagsmith API responses through CLI v2+ `--json` and `--jq` filters inside deterministic scripts, agents avoid raw timeseries bloat—cutting payload token usage by 36.2% while shipping experiments safely. Thanks for watching."
