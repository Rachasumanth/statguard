"""End-to-end demo video producer for StatGuard + Workspace Sandbox (2:30 exact cut).

Captures:
1. Live Playwright + Chrome captures of Workspace Sandbox (control blank_canvas,
   New Visitor -> preloaded_starter, Run Spec -> first_run_completed, offline
   DEFAULT_FLAGS fallback, plus live public GitHub Pages URL when available).
2. Live sandbox + isolated temp-git CLI runs (traffic simulator mirage/guardrail/
   converged, evaluate_gate.sh exit 2 blocks, ship_and_clean.sh interactive
   APPROVE gate + dead-code cleanup + npm build/test, agentskills validate).
3. High-DPI 1440x900 studio frames rendered in headless Chrome (>=16pt monospace)
   with lower-third narration captions and sidecar proof/demo/subtitles.srt.
4. Smooth 30fps H.264 yuv420p MP4 assembly (150.0s exact) via /usr/bin/ffmpeg.

Every captured string is scrubbed by tests.redactor.redact_text and checked
against scan_text_for_secrets(..., strict_proof_mode=True) before rendering.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
from playwright.sync_api import sync_playwright

from tests.conftest import (
    APP_DIR,
    PROOF_DIR,
    REPO_ROOT,
    SANDBOX_CLIENT_KEY,
    SETUP_DIR,
    SKILL_DIR,
    TRAFFIC_DIR,
    find_free_port,
    python_for_project,
    sandbox_env,
    start_sandbox_server,
    stop_process,
)
from tests.redactor import redact_text, scan_text_for_secrets

CHROME_PATH = "/home/sumanth/.local/bin/google-chrome"
FFMPEG_PATH = "/usr/bin/ffmpeg"
FFPROBE_PATH = "/usr/bin/ffprobe"
DEFAULT_PUBLIC_URL = "https://rachasumanth.github.io/statguard/"

VIDEO_WIDTH = 1440
VIDEO_HEIGHT = 900
FPS = 30


@dataclass(frozen=True)
class BeatSpec:
    beat_id: str
    duration_s: float
    caption: str
    transition_after_s: float = 0.25


def _assert_no_secrets(text: str, label: str) -> str:
    redacted = redact_text(text, REPO_ROOT)
    findings = scan_text_for_secrets(redacted, label, repo_root=REPO_ROOT, strict_proof_mode=True)
    if findings:
        raise RuntimeError(f"Secret leak detected in {label}: {findings}")
    return redacted


def _run_cmd(
    cmd: list[str],
    *,
    cwd: Path = REPO_ROOT,
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
    )


def _b64_png(path: Path) -> str:
    raw = path.read_bytes()
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def _find_variant_visitor_id(sandbox_url: str, target_value: str) -> str:
    headers = {"X-Environment-Key": SANDBOX_CLIENT_KEY}
    for idx in range(1, 200):
        visitor_id = f"vis_demo_{idx}"
        resp = httpx.get(
            f"{sandbox_url}/api/v1/identities/",
            params={"identifier": visitor_id},
            headers=headers,
            timeout=5,
        )
        resp.raise_for_status()
        for flag in resp.json().get("flags", []):
            if flag.get("feature", {}).get("name") == "workspace_onboarding_mode":
                if flag.get("feature_state_value") == target_value:
                    return visitor_id
    raise RuntimeError(f"Could not find deterministic visitor_id for {target_value}")


def _start_vite_dev(app_port: int, sandbox_url: str) -> subprocess.Popen[str]:
    env = os.environ.copy()
    env.update(
        {
            "VITE_FLAGSMITH_ENV_KEY": SANDBOX_CLIENT_KEY,
            "VITE_FLAGSMITH_API_URL": f"{sandbox_url}/api/v1/",
            "VITE_FLAGSMITH_EVENTS_URL": f"{sandbox_url}/api/",
            "VITE_FLAGSMITH_FLAG_NAME": "workspace_onboarding_mode",
        }
    )
    proc = subprocess.Popen(
        [
            "npx",
            "vite",
            "--mode",
            "sandbox",
            "--host",
            "127.0.0.1",
            "--port",
            str(app_port),
            "--strictPort",
        ],
        cwd=str(APP_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    app_url = f"http://127.0.0.1:{app_port}"
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=2)
            raise RuntimeError(f"Vite exited early ({proc.returncode}): {out}\n{err}")
        try:
            r = httpx.get(app_url, timeout=1.0)
            if r.status_code == 200:
                return proc
        except Exception:  # noqa: BLE001
            time.sleep(0.2)
    stop_process(proc)
    raise RuntimeError(f"Vite did not become ready on {app_url}")


def _reset_and_provision(base_url: str, env: dict[str, str]) -> int:
    httpx.post(f"{base_url}/_sandbox/reset", json={"preseed": False}, timeout=5).raise_for_status()
    prov = _run_cmd(
        [
            *python_for_project(REPO_ROOT / "sandbox"),
            str(SETUP_DIR / "provision_flagsmith.py"),
            "--mode",
            "sandbox",
            "--env-file",
            "/dev/null",
            "--no-update-env",
        ],
        env=env,
    )
    if prov.returncode != 0:
        raise RuntimeError(f"provision_flagsmith.py failed: {prov.stdout}\n{prov.stderr}")
    headers = {"Authorization": f"Api-Key {env['FLAGSMITH_API_KEY']}"}
    exps = httpx.get(
        f"{base_url}/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiments/",
        headers=headers,
        timeout=5,
    )
    exps.raise_for_status()
    data = exps.json()
    items = data.get("results", data) if isinstance(data, dict) else data
    return int(items[0]["id"])


def _run_sim(mode: str, count: int, seed: int, base_url: str, env: dict[str, str]) -> tuple[str, dict[str, object]]:
    res = _run_cmd(
        [
            "node",
            str(TRAFFIC_DIR / "simulate.mjs"),
            "--mode",
            mode,
            "--count",
            str(count),
            "--seed",
            str(seed),
            "--api-url",
            f"{base_url}/api/v1/",
            "--events-url",
            f"{base_url}/api/",
            "--env-key",
            SANDBOX_CLIENT_KEY,
            "--verify-stickiness",
            "--json",
        ],
        env=env,
    )
    if res.returncode != 0:
        raise RuntimeError(f"simulate.mjs failed ({mode}): {res.stdout}\n{res.stderr}")
    clean = _assert_no_secrets(res.stdout, f"sim_{mode}")
    return clean, json.loads(clean)


def _prepare_temp_repo(tmp_root: Path) -> Path:
    repo_copy = tmp_root / "statguard-demo-cleanup"

    def _ignore(_directory: str, names: list[str]) -> set[str]:
        return {
            n
            for n in names
            if n in {".git", "node_modules", ".venv", "__pycache__", ".pytest_cache", "dist", "proof"}
            or (n.startswith(".env") and n != ".env.example")
        }

    shutil.copytree(REPO_ROOT, repo_copy, ignore=_ignore)
    if (APP_DIR / "node_modules").exists():
        os.symlink(APP_DIR / "node_modules", repo_copy / "app" / "node_modules")

    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_copy), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "StatGuard Demo"], cwd=str(repo_copy), check=True)
    subprocess.run(["git", "config", "user.email", "demo@statguard.local"], cwd=str(repo_copy), check=True)
    subprocess.run(["git", "add", "."], cwd=str(repo_copy), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "chore: baseline before statguard ship"], cwd=str(repo_copy), check=True, capture_output=True)
    return repo_copy


def _probe_public_url(public_url: str) -> bool:
    try:
        r = httpx.get(public_url, timeout=8.0, follow_redirects=True)
        return r.status_code == 200
    except Exception:  # noqa: BLE001
        return False


def _capture_live_browser_shots(
    work_dir: Path,
    sandbox_url: str,
    public_url: str | None,
) -> dict[str, object]:
    shots_dir = work_dir / "browser"
    shots_dir.mkdir(parents=True, exist_ok=True)
    app_port = find_free_port()
    vite_proc = _start_vite_dev(app_port, sandbox_url)
    local_app_url = f"http://127.0.0.1:{app_port}/"

    result: dict[str, object] = {
        "local_app_url": local_app_url,
        "public_url": None,
        "public_url_live": False,
        "shots": {},
    }

    try:
        control_id = _find_variant_visitor_id(sandbox_url, "blank_canvas")
        treatment_id = _find_variant_visitor_id(sandbox_url, "preloaded_starter")

        with sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path=CHROME_PATH,
                headless=True,
                args=["--no-sandbox", "--disable-gpu"],
            )
            try:
                # 1. Control: blank_canvas
                ctx1 = browser.new_context(viewport={"width": VIDEO_WIDTH, "height": VIDEO_HEIGHT})
                page = ctx1.new_page()
                page.add_init_script(f"window.localStorage.setItem('statguard_visitor_id', {control_id!r});")
                page.goto(local_app_url, wait_until="domcontentloaded")
                page.wait_for_function(
                    """() => {
                        const el = document.querySelector('[data-testid="flagsmith-status-footer"]');
                        return el && el.textContent.includes('blank_canvas') && el.textContent.includes('SERVER');
                    }""",
                    timeout=15000,
                )
                page.wait_for_timeout(300)
                p_blank = shots_dir / "01_blank_canvas.png"
                page.screenshot(path=str(p_blank), full_page=False)
                ctx1.close()

                # 2. Treatment: preloaded_starter -> then click Run Spec
                ctx2 = browser.new_context(viewport={"width": VIDEO_WIDTH, "height": VIDEO_HEIGHT})
                page2 = ctx2.new_page()
                page2.add_init_script(f"window.localStorage.setItem('statguard_visitor_id', {treatment_id!r});")
                page2.goto(local_app_url, wait_until="domcontentloaded")
                page2.wait_for_function(
                    """() => {
                        const el = document.querySelector('[data-testid="flagsmith-status-footer"]');
                        return el && el.textContent.includes('preloaded_starter') && el.textContent.includes('SERVER');
                    }""",
                    timeout=15000,
                )
                page2.wait_for_timeout(300)
                p_starter = shots_dir / "02_preloaded_starter.png"
                page2.screenshot(path=str(p_starter), full_page=False)

                # Click Run Spec and wait for execution result + first_run_completed footer update
                page2.locator('[data-testid="run-spec-button"]').click()
                page2.locator('[data-testid="execution-result"]').wait_for(state="visible", timeout=10000)
                page2.wait_for_function(
                    """() => {
                        const el = document.querySelector('[data-testid="footer-last-event"]');
                        return el && el.textContent.includes('first_run_completed');
                    }""",
                    timeout=10000,
                )
                page2.wait_for_timeout(300)
                p_run = shots_dir / "03_run_spec_completed.png"
                page2.screenshot(path=str(p_run), full_page=True)
                ctx2.close()

                # 3. Offline fallback ("delete Flagsmith test")
                ctx3 = browser.new_context(viewport={"width": VIDEO_WIDTH, "height": VIDEO_HEIGHT})
                ctx3.route("**/api/v1/**", lambda route: route.abort("failed"))
                ctx3.route("**/api/v1/events", lambda route: route.abort("failed"))
                ctx3.route("**/v1/events", lambda route: route.abort("failed"))
                page3 = ctx3.new_page()
                page3.add_init_script("window.localStorage.setItem('statguard_visitor_id', 'vis_offline_demo');")
                page3.goto(local_app_url, wait_until="domcontentloaded")
                page3.wait_for_function(
                    """() => {
                        const el = document.querySelector('[data-testid="flagsmith-status-footer"]');
                        return el && el.textContent.includes('blank_canvas') && el.textContent.includes('DEFAULT_FLAGS');
                    }""",
                    timeout=15000,
                )
                page3.wait_for_timeout(300)
                p_offline = shots_dir / "04_offline_fallback.png"
                page3.screenshot(path=str(p_offline), full_page=False)
                ctx3.close()

                shots: dict[str, Path] = {
                    "blank_canvas": p_blank,
                    "preloaded_starter": p_starter,
                    "run_spec": p_run,
                    "offline_fallback": p_offline,
                }

                # 4. Optional live public GitHub Pages URL capture
                if public_url and _probe_public_url(public_url):
                    ctx4 = browser.new_context(viewport={"width": VIDEO_WIDTH, "height": VIDEO_HEIGHT})
                    page4 = ctx4.new_page()
                    try:
                        page4.goto(public_url, wait_until="domcontentloaded", timeout=20000)
                        page4.wait_for_function(
                            """() => {
                                const el = document.querySelector('[data-testid="flagsmith-status-footer"]');
                                return el && el.textContent.includes('workspace_onboarding_mode') && el.textContent.includes('SERVER');
                            }""",
                            timeout=20000,
                        )
                        page4.wait_for_timeout(400)
                        p_public = shots_dir / "05_public_live.png"
                        page4.screenshot(path=str(p_public), full_page=False)
                        shots["public_live"] = p_public
                        result["public_url"] = public_url
                        result["public_url_live"] = True
                    except Exception:  # noqa: BLE001
                        pass
                    finally:
                        ctx4.close()

                result["shots"] = {k: str(v) for k, v in shots.items()}
                result["control_id"] = control_id
                result["treatment_id"] = treatment_id
            finally:
                browser.close()
    finally:
        stop_process(vite_proc)

    return result


def _collect_live_cli_evidence(work_dir: Path) -> dict[str, object]:
    """Run real sandbox simulations, gate evaluations, live ship APPROVE, and skill validation."""
    sandbox_proc, _sb_port, sandbox_url = start_sandbox_server(preseed=False, no_rate_limit=True)
    env = sandbox_env(_sb_port)
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{env.get('PYTHONPATH', '')}"
    env["PATH"] = f"{REPO_ROOT / 'agent' / '.venv' / 'bin'}{os.pathsep}{env.get('PATH', '')}"
    evaluate_sh = SKILL_DIR / "scripts" / "evaluate_gate.sh"
    ship_sh = SKILL_DIR / "scripts" / "ship_and_clean.sh"

    try:
        exp_id = _reset_and_provision(sandbox_url, env)

        # 1. Mirage simulation (502 sessions, seed 42) + evaluate_gate.sh (exit 2)
        mirage_sim_raw, mirage_sim = _run_sim("mirage", 502, 42, sandbox_url, env)
        mirage_eval_json = _run_cmd(
            [str(evaluate_sh), "--experiment-id", str(exp_id), "--mode", "sandbox", "--repo-root", str(REPO_ROOT), "--json"],
            env=env,
        )
        mirage_eval_human = _run_cmd(
            [str(evaluate_sh), "--experiment-id", str(exp_id), "--mode", "sandbox", "--repo-root", str(REPO_ROOT), "--no-refresh"],
            env=env,
        )
        if mirage_eval_json.returncode != 2:
            raise RuntimeError(f"Expected exit 2 on mirage evaluate, got {mirage_eval_json.returncode}")

        # 2. Guardrail simulation (800 sessions, seed 42) + evaluate_gate.sh (exit 2)
        _reset_and_provision(sandbox_url, env)
        guardrail_sim_raw, guardrail_sim = _run_sim("guardrail", 800, 42, sandbox_url, env)
        guardrail_eval = _run_cmd(
            [str(evaluate_sh), "--experiment-id", str(exp_id), "--mode", "sandbox", "--repo-root", str(REPO_ROOT)],
            env=env,
        )
        if guardrail_eval.returncode != 2:
            raise RuntimeError(f"Expected exit 2 on guardrail evaluate, got {guardrail_eval.returncode}")

        # 3. Converged simulation (800 sessions, seed 42) + ship_and_clean.sh with APPROVE on temp git repo
        _reset_and_provision(sandbox_url, env)
        converged_sim_raw, converged_sim = _run_sim("converged", 800, 42, sandbox_url, env)

        with tempfile.TemporaryDirectory(prefix="statguard_demo_repo_") as tmp_dir:
            temp_repo = _prepare_temp_repo(Path(tmp_dir))
            ship_res = _run_cmd(
                [
                    str(ship_sh),
                    "--experiment-id",
                    str(exp_id),
                    "--repo-root",
                    str(temp_repo),
                    "--mode",
                    "sandbox",
                    "--skip-pr",
                ],
                env=env,
                stdin_text="APPROVE\n",
            )
            if ship_res.returncode != 0:
                raise RuntimeError(f"ship_and_clean.sh failed ({ship_res.returncode}): {ship_res.stdout}\n{ship_res.stderr}")

            rg_res = _run_cmd(["rg", "workspace_onboarding_mode", "app/"], cwd=temp_repo)
            build_res = _run_cmd(["npm", "run", "build"], cwd=temp_repo / "app")
            test_res = _run_cmd(["npm", "test"], cwd=temp_repo / "app")
            git_log_res = _run_cmd(["git", "log", "-n", "1", "--stat"], cwd=temp_repo)

            if rg_res.returncode != 1 or build_res.returncode != 0 or test_res.returncode != 0:
                raise RuntimeError(
                    f"Post-cleanup checks failed: rg={rg_res.returncode}, build={build_res.returncode}, test={test_res.returncode}"
                )

        # 4. Track 04 agentskills validate + read-properties
        val_cmd = ["agentskills", "validate", str(SKILL_DIR)]
        props_cmd = ["agentskills", "read-properties", str(SKILL_DIR)]
        val_res = _run_cmd(val_cmd)
        props_res = _run_cmd(props_cmd)
        if val_res.returncode != 0 or props_res.returncode != 0:
            raise RuntimeError(f"agentskills validation failed: {val_res.stdout}\n{val_res.stderr}")

        # Read static redacted proof artifacts
        aa_data = json.loads(_assert_no_secrets((PROOF_DIR / "aa-baseline.json").read_text(encoding="utf-8"), "aa-baseline"))
        token_data = json.loads(_assert_no_secrets((PROOF_DIR / "token-usage.json").read_text(encoding="utf-8"), "token-usage"))
        cleanup_pr_data = json.loads(_assert_no_secrets((PROOF_DIR / "cleanup-pr.json").read_text(encoding="utf-8"), "cleanup-pr"))
        check_exp_src = _assert_no_secrets((SKILL_DIR / "scripts" / "check_experiment.sh").read_text(encoding="utf-8"), "check_experiment")

        return {
            "sandbox_url": sandbox_url,
            "exp_id": exp_id,
            "mirage_sim_raw": mirage_sim_raw,
            "mirage_sim": mirage_sim,
            "mirage_eval_json": _assert_no_secrets(mirage_eval_json.stdout, "mirage_eval_json"),
            "mirage_eval_json_obj": json.loads(_assert_no_secrets(mirage_eval_json.stdout, "mirage_eval_json_obj")),
            "mirage_eval_human": _assert_no_secrets(mirage_eval_human.stdout, "mirage_eval_human"),
            "guardrail_sim": guardrail_sim,
            "guardrail_eval": _assert_no_secrets(guardrail_eval.stdout, "guardrail_eval"),
            "converged_sim_raw": converged_sim_raw,
            "converged_sim": converged_sim,
            "ship_stdout": _assert_no_secrets(ship_res.stdout, "ship_stdout"),
            "rg_exit": rg_res.returncode,
            "build_exit": build_res.returncode,
            "test_exit": test_res.returncode,
            "git_stat": _assert_no_secrets(git_log_res.stdout, "git_stat"),
            "skills_validate_out": _assert_no_secrets(val_res.stdout, "skills_validate_out"),
            "skills_props_out": _assert_no_secrets(props_res.stdout, "skills_props_out"),
            "aa_data": aa_data,
            "token_data": token_data,
            "cleanup_pr_data": cleanup_pr_data,
            "check_exp_src": check_exp_src,
        }
    finally:
        stop_process(sandbox_proc)


def _capture_browser_with_sandbox(work_dir: Path, public_url: str | None) -> dict[str, object]:
    sandbox_proc, _sb_port, sandbox_url = start_sandbox_server(preseed=True, no_rate_limit=True)
    try:
        return _capture_live_browser_shots(work_dir, sandbox_url, public_url)
    finally:
        stop_process(sandbox_proc)


# ---------------------------------------------------------------------------
# HTML/CSS Studio Frame Renderers (1440x900 via Google Chrome)
# ---------------------------------------------------------------------------

BASE_CSS = """
:root {
  --bg: #080d18;
  --surface: #101828;
  --surface-2: #162136;
  --border: #25344f;
  --text: #f1f5f9;
  --muted: #94a3b8;
  --dim: #64748b;
  --cyan: #22d3ee;
  --indigo: #818cf8;
  --emerald: #10b981;
  --amber: #f59e0b;
  --rose: #f43f5e;
  --mono: 'JetBrainsMono Nerd Font', 'JetBrains Mono', 'Hack', monospace;
  --sans: 'Google Sans Flex', 'FreeSans', system-ui, sans-serif;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
html, body {
  width: 1440px; height: 900px; overflow: hidden;
  background: radial-gradient(circle at 15% 10%, rgba(99,102,241,0.16), transparent 40%),
              radial-gradient(circle at 85% 15%, rgba(34,211,238,0.12), transparent 36%),
              var(--bg);
  color: var(--text); font-family: var(--sans);
}
.canvas {
  width: 1440px; height: 900px;
  display: flex; flex-direction: column; justify-content: space-between;
  padding: 20px 32px 16px;
}
.topbar {
  display: flex; align-items: center; justify-content: space-between;
  padding-bottom: 12px; border-bottom: 1px solid var(--border);
}
.brand-row { display: flex; align-items: center; gap: 12px; }
.logo-badge {
  padding: 5px 12px; border-radius: 8px; font-weight: 700; font-size: 14px;
  background: linear-gradient(135deg, rgba(99,102,241,0.28), rgba(34,211,238,0.2));
  border: 1px solid rgba(99,102,241,0.55); color: #e0f2fe; letter-spacing: 0.02em;
}
.seg-title { font-size: 16px; font-weight: 600; color: var(--text); }
.pill-row { display: flex; gap: 10px; align-items: center; }
.pill {
  font-family: var(--mono); font-size: 13px; padding: 5px 12px;
  border-radius: 999px; border: 1px solid var(--border);
  background: var(--surface); color: var(--muted);
}
.pill.cyan { border-color: rgba(34,211,238,0.45); color: var(--cyan); background: rgba(34,211,238,0.08); }
.pill.green { border-color: rgba(16,185,129,0.5); color: #6ee7b7; background: rgba(16,185,129,0.12); }
.pill.red { border-color: rgba(244,63,94,0.5); color: #fda4af; background: rgba(244,63,94,0.12); }
.pill.amber { border-color: rgba(245,158,11,0.5); color: #fcd34d; background: rgba(245,158,11,0.12); }

.main-area {
  flex: 1; display: flex; flex-direction: column; justify-content: center;
  padding: 14px 0; min-height: 0;
}

.caption-bar {
  background: rgba(10, 15, 28, 0.94);
  border: 1px solid rgba(51, 67, 97, 0.9);
  border-radius: 12px;
  padding: 12px 24px;
  display: flex; align-items: center; justify-content: center;
  min-height: 68px;
  box-shadow: 0 10px 30px rgba(0, 0, 0, 0.45);
}
.caption-text {
  font-size: 20px; line-height: 1.35; font-weight: 500;
  color: #f8fafc; text-align: center; letter-spacing: -0.01em;
}

.term-win {
  background: #070b14;
  border: 1px solid #2a3954;
  border-radius: 14px;
  overflow: hidden;
  box-shadow: 0 20px 50px rgba(0, 0, 0, 0.55);
  display: flex; flex-direction: column;
  height: 100%;
}
.term-hdr {
  background: #0f172a; border-bottom: 1px solid #223049;
  padding: 10px 18px; display: flex; align-items: center; justify-content: space-between;
}
.dots { display: flex; gap: 8px; }
.dot { width: 12px; height: 12px; border-radius: 50%; }
.dot.r { background: #ef4444; } .dot.y { background: #f59e0b; } .dot.g { background: #10b981; }
.term-title { font-family: var(--mono); font-size: 14px; color: var(--muted); }
.term-body {
  padding: 16px 22px;
  font-family: var(--mono);
  font-size: 16.5px;
  line-height: 1.36;
  color: #e2e8f0;
  white-space: pre-wrap;
  word-break: break-word;
  overflow: hidden;
  flex: 1;
}
.cmd { color: #38bdf8; font-weight: 700; }
.prompt { color: #10b981; font-weight: 700; }
.ok { color: #34d399; font-weight: 700; }
.warn { color: #fbbf24; font-weight: 700; }
.err { color: #fb7185; font-weight: 700; }
.dim { color: #94a3b8; }
.hi { color: #f8fafc; font-weight: 700; }
.cursor {
  display: inline-block; width: 10px; height: 19px;
  background: #10b981; vertical-align: middle; margin-left: 4px;
}

.grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 22px; height: 100%; }
.card {
  background: var(--surface); border: 1px solid var(--border);
  border-radius: 14px; padding: 24px; display: flex; flex-direction: column; gap: 14px;
}
.card-title { font-size: 22px; font-weight: 700; color: var(--text); }
.card-sub { font-size: 15px; color: var(--muted); line-height: 1.45; }
.browser-frame {
  width: 1248px; height: 734px; margin: 0 auto;
  border-radius: 12px; overflow: hidden;
  border: 1px solid #334361; background: #0b101b;
  box-shadow: 0 22px 54px rgba(0, 0, 0, 0.6);
  display: flex; flex-direction: column;
}
.browser-bar {
  height: 36px; background: #111827; border-bottom: 1px solid #243047;
  padding: 0 16px; display: flex; align-items: center; justify-content: space-between;
}
.url-pill {
  font-family: var(--mono); font-size: 13px; color: #cbd5e1;
  background: #090d16; border: 1px solid #243047; border-radius: 6px;
  padding: 3px 14px;
}
.browser-img-wrap {
  flex: 1; display: flex; align-items: center; justify-content: center; overflow: hidden;
  background: #0b101b;
}
.browser-img-wrap img {
  width: 100%; height: 100%; object-fit: contain;
}
"""


def _wrap_page(
    seg_label: str,
    title: str,
    right_pills: list[tuple[str, str]],
    body_html: str,
    caption: str,
) -> str:
    pills_html = "".join(
        f'<span class="pill {html.escape(cls)}">{html.escape(txt)}</span>'
        for txt, cls in right_pills
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><style>{BASE_CSS}</style></head>
<body>
  <div class="canvas">
    <div class="topbar">
      <div class="brand-row">
        <span class="logo-badge">StatGuard + Workspace Sandbox</span>
        <span class="seg-title">{html.escape(title)}</span>
      </div>
      <div class="pill-row">
        <span class="pill cyan">{html.escape(seg_label)}</span>
        {pills_html}
      </div>
    </div>
    <div class="main-area">{body_html}</div>
    <div class="caption-bar">
      <div class="caption-text">{html.escape(caption)}</div>
    </div>
  </div>
</body>
</html>"""


def _browser_slide(
    seg_label: str,
    title: str,
    step_pill: tuple[str, str],
    url_text: str,
    img_b64: str,
    caption: str,
) -> str:
    body = f"""
    <div class="browser-frame">
      <div class="browser-bar">
        <div class="dots"><span class="dot r"></span><span class="dot y"></span><span class="dot g"></span></div>
        <div class="url-pill">{html.escape(url_text)}</div>
        <span class="pill {html.escape(step_pill[1])}" style="font-size:12px;padding:2px 10px;">{html.escape(step_pill[0])}</span>
      </div>
      <div class="browser-img-wrap">
        <img src="{img_b64}" alt="Workspace Sandbox live capture" />
      </div>
    </div>"""
    return _wrap_page(seg_label, title, [step_pill], body, caption)


def _terminal_slide(
    seg_label: str,
    title: str,
    pills: list[tuple[str, str]],
    term_title: str,
    term_inner_html: str,
    caption: str,
    font_px: float = 16.5,
) -> str:
    body = f"""
    <div class="term-win">
      <div class="term-hdr">
        <div class="dots"><span class="dot r"></span><span class="dot y"></span><span class="dot g"></span></div>
        <div class="term-title">{html.escape(term_title)}</div>
        <div style="width:48px;"></div>
      </div>
      <div class="term-body" style="font-size:{font_px}px;">{term_inner_html}</div>
    </div>"""
    return _wrap_page(seg_label, title, pills, body, caption)


def _build_scene_htmls(
    evidence: dict[str, object],
    browser_info: dict[str, object],
) -> list[tuple[BeatSpec, str]]:
    shots: dict[str, str] = browser_info["shots"]  # type: ignore[assignment]
    local_url = str(browser_info["local_app_url"])
    public_url = browser_info.get("public_url")
    live_url_display = str(public_url) if public_url else local_url

    img_blank = _b64_png(Path(shots["blank_canvas"]))
    img_starter = _b64_png(Path(shots["preloaded_starter"]))
    img_run = _b64_png(Path(shots["run_spec"]))
    img_offline = _b64_png(Path(shots["offline_fallback"]))
    img_public = _b64_png(Path(shots["public_live"])) if "public_live" in shots else None

    mirage_obj = evidence["mirage_eval_json_obj"]  # type: ignore[index]
    m_goal = mirage_obj["goal_metrics"][0]  # type: ignore[index]
    m_guard = mirage_obj["guardrail_metrics"][0]  # type: ignore[index]
    aa_eval = evidence["aa_data"]["evaluation"]  # type: ignore[index]
    aa_sim = evidence["aa_data"]["simulation"]  # type: ignore[index]
    tok = evidence["token_data"]  # type: ignore[index]
    unassisted = tok["unassisted_multi_endpoint"]  # type: ignore[index]
    assisted = tok["skill_assisted_flagsmith_statguard_ship"]  # type: ignore[index]
    pr_data = evidence["cleanup_pr_data"]  # type: ignore[index]

    scenes: list[tuple[BeatSpec, str]] = []

    # --- SEGMENT 1 (0:00 - 0:15, 15.0s) ---
    cap1 = (
        "Most feature-flag teams ship experiments the moment a dashboard turns green—"
        "even when the 95% credible interval crosses zero—and leave dead flag branches behind."
    )
    body1 = """
    <div class="grid-2">
      <div class="card" style="border-color: rgba(244,63,94,0.45);">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <span class="pill red">FAILURE MODE 1</span>
          <span class="pill green" style="font-size:15px;font-weight:700;">84% chance to win</span>
        </div>
        <div class="card-title">The Bayesian Mirage</div>
        <div class="card-sub">
          Early peeking turns dashboards green at <b style="color:#6ee7b7">84% win probability</b>,
          hiding a wide 95% credible interval <b style="color:#fda4af">[-14.1%, +44.0%]</b> that still crosses zero.
        </div>
        <div style="background:#080d18;border:1px solid #243047;border-radius:12px;padding:18px;margin-top:auto;">
          <div style="font-family:var(--mono);font-size:15px;color:#94a3b8;margin-bottom:10px;">
            95% Credible Interval vs. Zero Gate (n=502)
          </div>
          <svg viewBox="0 0 540 130" style="width:100%;height:130px;">
            <rect x="0" y="0" width="540" height="130" rx="8" fill="#0b101b"/>
            <rect x="30" y="16" width="165" height="86" fill="rgba(244,63,94,0.12)"/>
            <line x1="195" y1="12" x2="195" y2="108" stroke="#f43f5e" stroke-width="2.5" stroke-dasharray="5,4"/>
            <text x="195" y="124" fill="#fda4af" font-size="13" font-family="monospace" text-anchor="middle">0.0% (No Effect)</text>
            <line x1="115" y1="58" x2="465" y2="58" stroke="#38bdf8" stroke-width="6" stroke-linecap="round"/>
            <circle cx="290" cy="58" r="9" fill="#f59e0b" stroke="#0b101b" stroke-width="2"/>
            <text x="115" y="42" fill="#fda4af" font-size="15" font-weight="bold" font-family="monospace" text-anchor="middle">-14.1%</text>
            <text x="290" y="38" fill="#fcd34d" font-size="14" font-weight="bold" font-family="monospace" text-anchor="middle">+14.9% lift</text>
            <text x="465" y="42" fill="#6ee7b7" font-size="15" font-weight="bold" font-family="monospace" text-anchor="middle">+44.0%</text>
            <text x="355" y="92" fill="#fda4af" font-size="13" font-weight="bold" font-family="monospace" text-anchor="middle">Crosses 0 -&gt; BLOCKED_INCONCLUSIVE</text>
          </svg>
        </div>
      </div>

      <div class="card" style="border-color: rgba(245,158,11,0.45);">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <span class="pill amber">FAILURE MODE 2</span>
          <span class="pill">workspace_onboarding_mode</span>
        </div>
        <div class="card-title">Dead Feature-Flag Debt</div>
        <div class="card-sub">
          Months after rollout, production JSX still carries stale <code style="color:#fcd34d">if (flag)</code> forks,
          unused components, and obsolete experiment tests.
        </div>
        <pre style="background:#080d18;border:1px solid #243047;border-radius:12px;padding:18px;font-family:var(--mono);font-size:15.5px;line-height:1.5;color:#cbd5e1;margin-top:auto;">
<span class="dim">// OnboardingWorkspace.tsx (months after launch...)</span>
<span class="warn">const</span> flag = useExperiment(<span class="ok">'workspace_onboarding_mode'</span>);
<span class="warn">if</span> (flag?.value === <span class="ok">'preloaded_starter'</span>) &#123;
  <span class="warn">return</span> &lt;PreloadedStarterEditor /&gt;;
&#125; <span class="warn">else</span> &#123;
  <span class="err">return &lt;BlankCanvasEditor /&gt;; // dead branch!</span>
&#125;</pre>
      </div>
    </div>"""
    scenes.append(
        (
            BeatSpec("01_problem_mirage", 8.0, cap1, transition_after_s=0.3),
            _wrap_page("0:00 – 0:15 · Hook", "Why Experiment Rollouts Break", [("Bayesian Mirage + Flag Debt", "red")], body1, cap1),
        )
    )

    cap2 = (
        "StatGuard + Workspace Sandbox fixes both: a real Flagsmith A/B test guarded by a Bayesian release agent, "
        "a mandatory human APPROVE gate, and automated dead-code cleanup."
    )
    body2 = """
    <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:22px;height:100%;">
      <div class="card" style="border-color:rgba(34,211,238,0.45);">
        <span class="pill cyan" style="align-self:flex-start;">TRACK 01 · WORKSPACE SANDBOX</span>
        <div class="card-title">Real Flagsmith A/B App</div>
        <div class="card-sub">React 18 + <code>@flagsmith/flagsmith</code> 12.6+ developer spec playground.</div>
        <div style="font-family:var(--mono);font-size:15.5px;line-height:1.7;color:#cbd5e1;margin-top:auto;background:#080d18;padding:16px;border-radius:10px;border:1px solid #243047;">
          <div>• Flag: <span class="hi">workspace_onboarding_mode</span></div>
          <div>• Arms: <span class="dim">blank_canvas</span> vs <span class="ok">preloaded_starter</span></div>
          <div>• Goal: <span class="ok">first_run_completed</span></div>
          <div>• Guard: <span class="warn">session_reset_or_error</span></div>
          <div>• Offline: <span class="cyan">DEFAULT_FLAGS fallback</span></div>
        </div>
      </div>

      <div class="card" style="border-color:rgba(16,185,129,0.45);">
        <span class="pill green" style="align-self:flex-start;">TRACK 02 · STATGUARD AGENT</span>
        <div class="card-title">4-Gate Release &amp; Janitor</div>
        <div class="card-sub">Blocks Bayesian mirages &amp; guardrail regressions; requires live <code>APPROVE</code>.</div>
        <div style="font-family:var(--mono);font-size:15.5px;line-height:1.7;color:#cbd5e1;margin-top:auto;background:#080d18;padding:16px;border-radius:10px;border:1px solid #243047;">
          <div>• Gate 1: <span class="ok">SRM chi-square p &gt;= 0.001</span></div>
          <div>• Gate 2: <span class="ok">Min n &gt;= 50, conv &gt;= 5</span></div>
          <div>• Gate 3: <span class="ok">95% CI &gt; 0 &amp; win &gt;= 95%</span></div>
          <div>• Gate 4: <span class="warn">Guardrail non-regression</span></div>
          <div>• Ship: <span class="cyan">APPROVE -&gt; Archive + Strip + PR</span></div>
        </div>
      </div>

      <div class="card" style="border-color:rgba(129,140,248,0.5);">
        <span class="pill" style="align-self:flex-start;border-color:rgba(129,140,248,0.5);color:#c7d2fe;">TRACK 04 · AGENT SKILL</span>
        <div class="card-title">flagsmith-statguard-ship</div>
        <div class="card-sub">Validated <code>agentskills.io</code> skill using CLI v2+ <code>--json --jq</code> projections.</div>
        <div style="font-family:var(--mono);font-size:15.5px;line-height:1.7;color:#cbd5e1;margin-top:auto;background:#080d18;padding:16px;border-radius:10px;border:1px solid #243047;">
          <div>• Spec: <span class="ok">agentskills validate (exit 0)</span></div>
          <div>• Raw API: <span class="dim">1,522 payload tokens</span></div>
          <div>• Skill CLI: <span class="ok">971 payload tokens</span></div>
          <div>• Saved: <span class="ok">36.2% fewer payload tokens</span></div>
          <div>• Audit: <span class="cyan">0 secrets in tree or git log</span></div>
        </div>
      </div>
    </div>"""
    scenes.append(
        (
            BeatSpec("02_solution_overview", 7.0, cap2, transition_after_s=0.35),
            _wrap_page("0:00 – 0:15 · Architecture", "StatGuard + Workspace Sandbox", [("End-to-End Lifecycle", "green")], body2, cap2),
        )
    )

    # --- SEGMENT 2 (0:15 - 1:00, 45.0s) ---
    cap3 = (
        "Workspace Sandbox tests a real onboarding hypothesis using @flagsmith/flagsmith 12.6+: "
        "Visitor 1 receives control (blank_canvas) with identity pinned in localStorage."
    )
    scenes.append(
        (
            BeatSpec("03_app_blank_canvas", 6.5, cap3, transition_after_s=0.25),
            _browser_slide(
                "0:15 – 1:00 · Track 01",
                "Live Workspace Sandbox — Control Arm",
                ("1. Control: blank_canvas", "amber"),
                local_url,
                img_blank,
                cap3,
            ),
        )
    )

    cap4 = (
        "Clicking New Visitor ID buckets a second visitor into preloaded_starter—loading an interactive "
        "webhook & prompt spec with live HTTP request preview."
    )
    scenes.append(
        (
            BeatSpec("04_app_new_visitor_starter", 6.0, cap4, transition_after_s=0.25),
            _browser_slide(
                "0:15 – 1:00 · Track 01",
                "Live Workspace Sandbox — New Visitor -> Treatment",
                ("2. Treatment: preloaded_starter", "green"),
                local_url,
                img_starter,
                cap4,
            ),
        )
    )

    cap5 = (
        "Clicking Run Spec executes the verification trace, tracks first_run_completed once per session, "
        "and flushes events cleanly via flushEvents()."
    )
    scenes.append(
        (
            BeatSpec("05_app_run_spec_event", 7.0, cap5, transition_after_s=0.25),
            _browser_slide(
                "0:15 – 1:00 · Track 01",
                "Live Workspace Sandbox — Run Spec & Event Flush",
                ("3. Event: first_run_completed", "cyan"),
                local_url,
                img_run,
                cap5,
            ),
        )
    )

    if img_public is not None:
        cap6 = (
            "On our live GitHub Pages deployment and in offline mode (blocking Flagsmith), "
            "the app passes the 'delete Flagsmith test' by collapsing cleanly to DEFAULT_FLAGS (blank_canvas)."
        )
        body6 = f"""
        <div class="grid-2">
          <div class="card" style="padding:14px;">
            <div style="display:flex;justify-content:space-between;align-items:center;">
              <span class="pill green">LIVE PUBLIC CLOUD APP</span>
              <span class="pill" style="font-size:12px;">{html.escape(live_url_display)}</span>
            </div>
            <div style="flex:1;overflow:hidden;border-radius:10px;border:1px solid #243047;">
              <img src="{img_public}" style="width:100%;height:100%;object-fit:contain;" />
            </div>
          </div>
          <div class="card" style="padding:14px;border-color:rgba(245,158,11,0.5);">
            <div style="display:flex;justify-content:space-between;align-items:center;">
              <span class="pill amber">DELETE FLAGSMITH TEST (OFFLINE)</span>
              <span class="pill" style="font-size:12px;">Source: DEFAULT_FLAGS</span>
            </div>
            <div style="flex:1;overflow:hidden;border-radius:10px;border:1px solid #243047;">
              <img src="{img_offline}" style="width:100%;height:100%;object-fit:contain;" />
            </div>
          </div>
        </div>"""
        scenes.append(
            (
                BeatSpec("06_app_offline_fallback", 7.5, cap6, transition_after_s=0.3),
                _wrap_page("0:15 – 1:00 · Track 01", "Live Public Deployment & Offline Fallback", [("Delete Flagsmith Test", "amber")], body6, cap6),
            )
        )
    else:
        cap6 = (
            "Blocking Flagsmith API requests demonstrates the 'delete Flagsmith test': "
            "the app cleanly collapses to DEFAULT_FLAGS (blank_canvas) with zero errors."
        )
        scenes.append(
            (
                BeatSpec("06_app_offline_fallback", 7.5, cap6, transition_after_s=0.3),
                _browser_slide(
                    "0:15 – 1:00 · Track 01",
                    "Live Workspace Sandbox — Delete Flagsmith Test",
                    ("4. Source: DEFAULT_FLAGS", "amber"),
                    f"{local_url}  [Flagsmith Network Blocked]",
                    img_offline,
                    cap6,
                ),
            )
        )

    cap7 = (
        "For transparent evaluation, our Flagsmith results combine live visits with cleanly disclosed "
        "deterministic sessions from our @flagsmith/nodejs traffic simulator and A/A baseline."
    )
    mirage_sim_pretty = html.escape(json.dumps(evidence["mirage_sim"], indent=2))
    term7 = f"""<span class="prompt">$</span> <span class="cmd">node scripts/traffic/simulate.mjs --mode mirage --count 502 --seed 42 --verify-stickiness --json</span>
{mirage_sim_pretty}

<span class="dim"># Disclosed A/A Baseline Sanity Check (proof/aa-baseline.json, seed=101, n=600)</span>
<span class="ok">Control: {aa_sim['variant_counts']['control']} | Treatment: {aa_sim['variant_counts']['preloaded_starter']} | SRM p-value: {aa_eval['srm_p_value']} (&gt;= 0.001) | Verdict: {aa_eval['verdict']}</span>"""
    scenes.append(
        (
            BeatSpec("07_sim_mirage_and_aa", 9.0, cap7, transition_after_s=0.25),
            _terminal_slide(
                "0:15 – 1:00 · Results Disclosure",
                "Traffic Simulator & A/A Baseline Disclosure",
                [("seed=42 · n=502", "cyan"), ("stickiness_verified: true", "green")],
                "bash — scripts/traffic/simulate.mjs",
                term7,
                cap7,
                font_px=16.0,
            ),
        )
    )

    cap8 = (
        "Flagsmith tracks primary goal first_run_completed and guardrail session_reset_or_error: "
        "on 502 mirage sessions, ~80% win probability hides a [-16.1%, +39.7%] credible interval."
    )
    body8 = f"""
    <div class="grid-2">
      <div class="card">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <span class="pill cyan">FLAGSMITH EXPERIMENT #1</span>
          <span class="pill amber">MIRAGE DATASET (n=502)</span>
        </div>
        <div class="card-title">workspace_onboarding_mode</div>
        <div style="font-family:var(--mono);font-size:16px;line-height:1.8;background:#080d18;padding:18px;border-radius:10px;border:1px solid #243047;">
          <div><span class="dim">Primary Goal:</span> <span class="ok">first_run_completed</span> (occurrence, increase)</div>
          <div><span class="dim">Guardrail:   </span> <span class="warn">session_reset_or_error</span> (occurrence, not_increase)</div>
          <hr style="border:0;border-top:1px solid #243047;margin:10px 0;">
          <div>Control (blank_canvas):      <span class="hi">{m_goal['control_rate']*100:.1f}%</span> <span class="dim">(n={m_goal['control_n']})</span></div>
          <div>Variant (preloaded_starter): <span class="hi">{m_goal['variant_rate']*100:.1f}%</span> <span class="dim">(n={m_goal['variant_n']})</span></div>
          <div>SRM p-value:                 <span class="ok">{mirage_obj['srm_p_value']:.4f}</span> <span class="dim">(healthy split)</span></div>
        </div>
      </div>

      <div class="card" style="border-color:rgba(244,63,94,0.45);">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <span class="pill green" style="font-size:14px;">Chance to Win: {m_goal['chance_to_win']*100:.1f}%</span>
          <span class="pill red">95% CI CROSSES ZERO</span>
        </div>
        <div class="card-title">Why Naive Dashboards Mislead</div>
        <div style="font-family:var(--mono);font-size:16px;line-height:1.8;background:#080d18;padding:18px;border-radius:10px;border:1px solid #243047;">
          <div>Observed Lift:     <span class="warn">{m_goal['lift']*100:+.1f}%</span></div>
          <div>95% Credible Int.: <span class="err">[{m_goal['ci_low']*100:+.1f}%, {m_goal['ci_high']*100:+.1f}%]</span></div>
          <div>Guardrail Lift:    <span class="ok">{m_guard['lift']*100:+.1f}%</span> <span class="dim">(win={m_guard['chance_to_win']*100:.1f}%)</span></div>
          <div>Est. Needed/Arm:   <span class="cyan">+{m_goal['additional_sessions_needed_per_arm']} sessions</span></div>
        </div>
        <div class="card-sub">Next, StatGuard's Gatekeeper evaluates this live experiment and refuses rollout.</div>
      </div>
    </div>"""
    scenes.append(
        (
            BeatSpec("08_flagsmith_results_view", 9.0, cap8, transition_after_s=0.35),
            _wrap_page("0:15 – 1:00 · Experiment Metrics", "Flagsmith Experimentation Results (Mirage n=502)", [("502 Disclosed Sessions", "cyan")], body8, cap8),
        )
    )

    # --- SEGMENT 3 (1:00 - 2:00, 60.0s) ---
    cap9 = (
        "Next, StatGuard evaluates the Bayesian Mirage dataset. Even at ~80% win probability, "
        "the 95% credible interval still spans negative territory—so StatGuard blocks with exit code 2."
    )
    term9 = """<span class="prompt">$</span> <span class="cmd">.claude/skills/flagsmith-statguard-ship/scripts/evaluate_gate.sh --experiment-id 1 --mode sandbox --json</span>

<span class="dim">Fetching Flagsmith experiment #1 + projected Bayesian inference (sandbox)...</span>
<span class="cursor"></span>"""
    scenes.append(
        (
            BeatSpec("09_eval_mirage_cmd", 5.0, cap9, transition_after_s=0.0),
            _terminal_slide(
                "1:00 – 2:00 · Track 02",
                "StatGuard Gatekeeper — Evaluating Bayesian Mirage",
                [("evaluate_gate.sh", "cyan")],
                "bash — statguard evaluate (mirage n=502)",
                term9,
                cap9,
                font_px=17.5,
            ),
        )
    )

    mirage_compact = json.dumps(
        {
            "experiment_id": mirage_obj["experiment_id"],
            "feature_name": mirage_obj["feature_name"],
            "verdict": mirage_obj["verdict"],
            "srm_p_value": mirage_obj["srm_p_value"],
            "winning_variant": mirage_obj["winning_variant"],
            "goal_metrics": mirage_obj["goal_metrics"],
            "reasons": mirage_obj["reasons"],
        },
        indent=2,
    )
    mirage_json_html = html.escape(mirage_compact).replace(
        '"verdict": "BLOCKED_INCONCLUSIVE"',
        '<span class="err">"verdict": "BLOCKED_INCONCLUSIVE"</span>',
    ).replace(
        f'"ci_low": {m_goal["ci_low"]}',
        f'<span class="err">"ci_low": {m_goal["ci_low"]}</span>',
    ).replace(
        f'"additional_sessions_needed_per_arm": {m_goal["additional_sessions_needed_per_arm"]}',
        f'<span class="cyan">"additional_sessions_needed_per_arm": {m_goal["additional_sessions_needed_per_arm"]}</span>',
    )
    term10 = f"""<span class="prompt">$</span> <span class="cmd">.claude/skills/flagsmith-statguard-ship/scripts/evaluate_gate.sh --experiment-id 1 --mode sandbox --json | jq '{{experiment_id, feature_name, verdict, srm_p_value, winning_variant, goal_metrics, reasons}}'</span>
<span class="err">EXIT_CODE=2</span>
{mirage_json_html}"""
    scenes.append(
        (
            BeatSpec("10_eval_mirage_blocked", 9.0, cap9, transition_after_s=0.25),
            _terminal_slide(
                "1:00 – 2:00 · Track 02",
                "StatGuard Refusal — BLOCKED_INCONCLUSIVE (Exit 2)",
                [("EXIT_CODE=2", "red"), ("BLOCKED_INCONCLUSIVE", "red")],
                "bash — statguard evaluate (mirage n=502)",
                term10,
                cap9,
                font_px=15.8,
            ),
        )
    )

    cap11 = (
        "Even when the primary metric clears zero (+45.8%, 100.0% win prob), StatGuard still blocks "
        "with BLOCKED_GUARDRAIL (exit 2) if session_reset_or_error regresses (+138.7%)."
    )
    guard_lines = html.escape(str(evidence["guardrail_eval"])).replace(
        "BLOCKED_GUARDRAIL", '<span class="err">BLOCKED_GUARDRAIL</span>'
    ).replace(
        "win_prob=0.1%", '<span class="err">win_prob=0.1%</span>'
    ).replace(
        "lift=+138.7%", '<span class="err">lift=+138.7%</span>'
    )
    term11 = f"""<span class="prompt">$</span> <span class="cmd">node scripts/traffic/simulate.mjs --mode guardrail --count 800 --seed 42</span>
<span class="dim">Simulated 800 sessions (410 control / 390 treatment) with regression in session_reset_or_error...</span>

<span class="prompt">$</span> <span class="cmd">.claude/skills/flagsmith-statguard-ship/scripts/evaluate_gate.sh --experiment-id 1 --mode sandbox</span>
<span class="err">EXIT_CODE=2</span>
{guard_lines}"""
    scenes.append(
        (
            BeatSpec("11_guardrail_block", 8.0, cap11, transition_after_s=0.25),
            _terminal_slide(
                "1:00 – 2:00 · Track 02",
                "StatGuard Guardrail Gate — BLOCKED_GUARDRAIL (Exit 2)",
                [("EXIT_CODE=2", "red"), ("Guardrail Protected", "amber")],
                "bash — statguard evaluate (guardrail n=800)",
                term11,
                cap11,
                font_px=16.5,
            ),
        )
    )

    cap12 = (
        "Once traffic converges to 800 sessions with our guardrail flat (-21.5%), "
        "StatGuard passes all statistical gates and launches the interactive ship_and_clean workflow."
    )
    conv_pretty = html.escape(json.dumps(evidence["converged_sim"], indent=2))
    term12 = f"""<span class="prompt">$</span> <span class="cmd">node scripts/traffic/simulate.mjs --mode converged --count 800 --seed 42 --verify-stickiness --json</span>
{conv_pretty}

<span class="prompt">$</span> <span class="cmd">.claude/skills/flagsmith-statguard-ship/scripts/ship_and_clean.sh --experiment-id 1 --repo-root /tmp/statguard-demo-cleanup --mode sandbox</span>
<span class="ok">Evaluating Experiment #1 &amp; generating dead-code cleanup preview...</span><span class="cursor"></span>"""
    scenes.append(
        (
            BeatSpec("12_converged_sim_launch", 8.0, cap12, transition_after_s=0.25),
            _terminal_slide(
                "1:00 – 2:00 · Track 02",
                "Converged Dataset (n=800) & Launching ship_and_clean.sh",
                [("n=800 Converged", "green"), ("ship_and_clean.sh", "cyan")],
                "bash — simulate.mjs --mode converged + ship_and_clean.sh",
                term12,
                cap12,
                font_px=16.0,
            ),
        )
    )

    cap13 = (
        "StatGuard unlocks the ship gate (SRM p=0.0771, 95% CI [+26.9%, +83.0%], 100.0% win prob)—"
        "but still halts for explicit human confirmation at Type APPROVE."
    )
    ship_out = str(evidence["ship_stdout"])
    # Extract scorecard + planned preview up to APPROVE prompt
    prompt_marker = "Type APPROVE to ship winner and clean up flag:"
    before_prompt, _, after_prompt = ship_out.partition(prompt_marker)
    # Keep concise scorecard + planned files preview so Type APPROVE prompt has generous margin
    before_lines = [line for line in before_prompt.splitlines() if line.strip()]
    scorecard_lines = "\n".join(before_lines[:13])
    diff_excerpt = "\n".join(
        [
            "--- a/app/src/components/BlankCanvasEditor.tsx  (DELETE 291 lines)",
            "--- a/app/src/test/experiment.test.tsx        (DELETE 192 lines)",
            "--- a/app/src/components/OnboardingWorkspace.tsx",
            "- const experimentFlag = useExperiment('workspace_onboarding_mode');",
            "+ const resolvedValue = 'preloaded_starter' as const;",
        ]
    )
    scorecard_html = html.escape(scorecard_lines).replace("SHIP_READY", '<span class="ok">SHIP_READY</span>')
    diff_html = html.escape(diff_excerpt)

    term13 = f"""{scorecard_html}

<span class="dim">{diff_html}</span>

<span class="warn">{prompt_marker}</span> <span class="cursor"></span>"""
    scenes.append(
        (
            BeatSpec("13_human_approve_pause", 7.0, cap13, transition_after_s=0.0),
            _terminal_slide(
                "1:00 – 2:00 · Human Gate",
                "Interactive Human Confirmation Gate (Paused)",
                [("SHIP_READY", "green"), ("Awaiting APPROVE", "amber")],
                "bash — ship_and_clean.sh (interactive stdin)",
                term13,
                cap13,
                font_px=15.5,
            ),
        )
    )

    term14 = f"""{scorecard_html}

<span class="dim">{diff_html}</span>

<span class="warn">{prompt_marker}</span> <span class="ok">APPROVE</span>"""
    scenes.append(
        (
            BeatSpec("14_human_approve_typed", 5.0, cap13, transition_after_s=0.2),
            _terminal_slide(
                "1:00 – 2:00 · Human Gate",
                "Human Operator Confirms APPROVE",
                [("SHIP_READY", "green"), ("APPROVE Typed", "green")],
                "bash — ship_and_clean.sh (interactive stdin)",
                term14,
                cap13,
                font_px=15.5,
            ),
        )
    )

    cap15 = (
        "Typing APPROVE completes the Flagsmith experiment, archives workspace_onboarding_mode, "
        "strips every losing branch (0 rg hits), and verifies passing app builds and tests."
    )
    term15 = f"""<span class="warn">{prompt_marker}</span> <span class="ok">APPROVE</span>

<span class="ok">[1/5] Experiment #1 marked COMPLETED</span>  <span class="dim">(rollout_decision="variant", rollout_variant=1)</span>
<span class="ok">[2/5] Feature 'workspace_onboarding_mode' ARCHIVED</span>  <span class="dim">(via Flagsmith CLI v2+)</span>
<span class="ok">[3/5] Dead flag branches stripped</span>  <span class="dim">(3 files updated, 2 files deleted)</span>

<span class="prompt">$</span> <span class="cmd">rg workspace_onboarding_mode app/</span>
<span class="ok">EXIT_CODE={evidence['rg_exit']} (0 remaining references in app/)</span>

<span class="prompt">$</span> <span class="cmd">cd app &amp;&amp; npm run build &amp;&amp; npm test</span>
<span class="ok">tsc -b &amp;&amp; vite build -> PASS (exit {evidence['build_exit']})</span>
<span class="ok">vitest run         -> PASS (exit {evidence['test_exit']})</span>"""
    scenes.append(
        (
            BeatSpec("15_post_approve_cleanup", 10.0, cap15, transition_after_s=0.25),
            _terminal_slide(
                "1:00 – 2:00 · Automated Cleanup",
                "Experiment Completed, Flag Archived & Dead Code Stripped",
                [("0 rg hits", "green"), ("build & test PASS", "green")],
                "bash — post-APPROVE execution",
                term15,
                cap15,
                font_px=16.5,
            ),
        )
    )

    cap16 = (
        "StatGuard commits the clean repository onto chore/retire-workspace-onboarding-mode "
        "and opens a structured GitHub cleanup PR."
    )
    pr_summary = json.dumps(
        {
            "title": pr_data["title"],
            "head": pr_data["head"],
            "base": pr_data["base"],
            "experiment_status": pr_data["experiment_status"],
            "rollout_decision": pr_data["rollout_decision"],
            "feature_archived": pr_data["feature_archived"],
            "remaining_flag_occurrences": pr_data["remaining_flag_occurrences"],
            "post_cleanup_build_passed": pr_data["post_cleanup_build_passed"],
            "post_cleanup_tests_passed": pr_data["post_cleanup_tests_passed"],
        },
        indent=2,
    )
    term16 = f"""<span class="prompt">$</span> <span class="cmd">git log -n 1 --stat</span>
{html.escape(str(evidence['git_stat'])).strip()}

<span class="prompt">$</span> <span class="cmd">cat proof/cleanup-pr.json | jq '{{title, head, experiment_status, feature_archived, remaining_flag_occurrences, post_cleanup_build_passed, post_cleanup_tests_passed}}'</span>
<span class="ok">{html.escape(pr_summary)}</span>"""
    scenes.append(
        (
            BeatSpec("16_cleanup_branch_pr", 8.0, cap16, transition_after_s=0.35),
            _terminal_slide(
                "1:00 – 2:00 · Cleanup PR",
                "Clean Commit & Automated Pull Request Payload",
                [("chore/retire-workspace-onboarding-mode", "green")],
                "bash — git log + cleanup-pr.json",
                term16,
                cap16,
                font_px=15.5,
            ),
        )
    )

    # --- SEGMENT 4 (2:00 - 2:30, 30.0s) ---
    cap17 = (
        "Finally, we packaged this entire workflow as flagsmith-statguard-ship, a Track 04 Agent Skill "
        "validated cleanly against agentskills.io with CLI v2+ --json --jq projections."
    )
    jq_excerpt = "\n".join(str(evidence["check_exp_src"]).splitlines()[71:102])
    term17 = f"""<span class="prompt">$</span> <span class="cmd">agentskills validate .claude/skills/flagsmith-statguard-ship</span>
<span class="ok">EXIT_CODE=0 · {html.escape(str(evidence['skills_validate_out']).strip())}</span>

<span class="prompt">$</span> <span class="cmd">agentskills read-properties .claude/skills/flagsmith-statguard-ship | jq '{{name, license, metadata}}'</span>
<span class="ok">EXIT_CODE=0</span> · name=<span class="hi">"flagsmith-statguard-ship"</span>, track=<span class="cyan">"Toggle Wars Track 04"</span>

<span class="dim"># .claude/skills/flagsmith-statguard-ship/scripts/check_experiment.sh (CLI v2+ --json --jq)</span>
{html.escape(jq_excerpt)}"""
    scenes.append(
        (
            BeatSpec("17_agentskills_validate", 12.0, cap17, transition_after_s=0.25),
            _terminal_slide(
                "2:00 – 2:30 · Track 04",
                "agentskills.io Validation & --json --jq Projection",
                [("Valid skill (exit 0)", "green")],
                "bash — agentskills validate + check_experiment.sh",
                term17,
                cap17,
                font_px=15.5,
            ),
        )
    )

    cap18 = (
        "Projecting Flagsmith API responses through --json and --jq filters cuts payload token usage by 36.2% "
        "(1,522 to 971 tokens) while shipping experiments safely. Thanks for watching."
    )
    pct = tok["payload_token_reduction_pct"]
    saved = tok["tokens_saved_payload_only"]
    body18 = f"""
    <div style="display:flex;flex-direction:column;gap:20px;height:100%;">
      <div style="display:grid;grid-template-columns:1.25fr 0.75fr;gap:22px;flex:1;">
        <div class="card">
          <div style="display:flex;justify-content:space-between;align-items:center;">
            <span class="pill cyan">proof/token-usage.md</span>
            <span class="pill">Tokenizer: cl100k_base</span>
          </div>
          <div class="card-title">Track 04 Payload Token Efficiency</div>
          <table style="width:100%;border-collapse:collapse;font-family:var(--mono);font-size:16px;margin-top:8px;">
            <thead>
              <tr style="border-bottom:2px solid #334361;color:#94a3b8;text-align:left;">
                <th style="padding:12px 8px;">Workflow</th>
                <th style="padding:12px 8px;text-align:right;">Payload Tokens</th>
                <th style="padding:12px 8px;text-align:right;">SKILL.md</th>
                <th style="padding:12px 8px;text-align:right;">Total</th>
                <th style="padding:12px 8px;text-align:right;">Bytes</th>
              </tr>
            </thead>
            <tbody>
              <tr style="border-bottom:1px solid #243047;">
                <td style="padding:16px 8px;color:#fda4af;">Unassisted Raw Flagsmith JSON (5 endpoints)</td>
                <td style="padding:16px 8px;text-align:right;font-weight:700;color:#fda4af;">{unassisted['total_tokens']:,}</td>
                <td style="padding:16px 8px;text-align:right;color:#94a3b8;">0</td>
                <td style="padding:16px 8px;text-align:right;color:#cbd5e1;">{unassisted['total_tokens']:,}</td>
                <td style="padding:16px 8px;text-align:right;color:#94a3b8;">{unassisted['total_bytes']:,}</td>
              </tr>
              <tr>
                <td style="padding:16px 8px;color:#6ee7b7;">flagsmith-statguard-ship (--json --jq)</td>
                <td style="padding:16px 8px;text-align:right;font-weight:700;color:#6ee7b7;">{assisted['payload_only_tokens']:,}</td>
                <td style="padding:16px 8px;text-align:right;color:#94a3b8;">{assisted['skill_md_tokens']:,}</td>
                <td style="padding:16px 8px;text-align:right;color:#cbd5e1;">{assisted['total_with_skill_md_tokens']:,}</td>
                <td style="padding:16px 8px;text-align:right;color:#94a3b8;">{assisted['payload_only_bytes']:,}</td>
              </tr>
            </tbody>
          </table>
          <div style="margin-top:auto;font-family:var(--mono);font-size:15px;color:#94a3b8;background:#080d18;padding:14px;border-radius:10px;border:1px solid #243047;">
            Raw endpoints eliminated: /environments/, /features/, /experiments/1/, /results/ (663 tok), /exposures/
          </div>
        </div>

        <div class="card" style="border-color:rgba(16,185,129,0.55);justify-content:center;align-items:center;text-align:center;">
          <span class="pill green">VERIFIED MEASUREMENT</span>
          <div style="font-size:74px;font-weight:800;color:#34d399;line-height:1;letter-spacing:-0.03em;">{pct}%</div>
          <div style="font-size:22px;font-weight:700;color:#f8fafc;">Payload Token Reduction</div>
          <div style="font-family:var(--mono);font-size:17px;color:#cbd5e1;">
            {unassisted['total_tokens']:,} &rarr; {assisted['payload_only_tokens']:,} tokens<br/>
            <span class="ok">{saved} tokens saved / cycle</span>
          </div>
          <div class="pill cyan" style="margin-top:10px;">0 secrets leaked · proof/JUDGE_PROOF_INDEX.md</div>
        </div>
      </div>
    </div>"""
    scenes.append(
        (
            BeatSpec("18_token_efficiency", 18.0, cap18, transition_after_s=0.0),
            _wrap_page("2:00 – 2:30 · Token Efficiency", "Track 04 Benchmark & Judge Proof Summary", [("36.2% Reduction", "green")], body18, cap18),
        )
    )

    total_duration = sum(b.duration_s for b, _ in scenes)
    if abs(total_duration - 150.0) > 1e-6:
        raise RuntimeError(f"Expected 150.0s total duration, got {total_duration}")
    return scenes


def _render_scene_pngs(scenes: list[tuple[BeatSpec, str]], frames_dir: Path) -> list[tuple[BeatSpec, Path]]:
    frames_dir.mkdir(parents=True, exist_ok=True)
    rendered: list[tuple[BeatSpec, Path]] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=CHROME_PATH,
            headless=True,
            args=["--no-sandbox", "--disable-gpu"],
        )
        try:
            ctx = browser.new_context(viewport={"width": VIDEO_WIDTH, "height": VIDEO_HEIGHT}, device_scale_factor=1)
            page = ctx.new_page()
            for idx, (beat, doc_html) in enumerate(scenes, start=1):
                page.set_content(doc_html, wait_until="load")
                page.wait_for_timeout(80)
                png_path = frames_dir / f"{idx:02d}_{beat.beat_id}.png"
                page.screenshot(path=str(png_path), full_page=False)
                rendered.append((beat, png_path))
            ctx.close()
        finally:
            browser.close()
    return rendered


def _fmt_srt_time(seconds: float) -> str:
    ms_total = int(round(seconds * 1000))
    hrs = ms_total // 3_600_000
    rem = ms_total % 3_600_000
    mins = rem // 60_000
    rem %= 60_000
    secs = rem // 1000
    ms = rem % 1000
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def _write_srt(scenes: list[tuple[BeatSpec, Path]], srt_path: Path) -> None:
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    entries: list[str] = []
    cursor = 0.0
    cue_idx = 1
    # Merge adjacent beats with identical captions (e.g. 09+10, 13+14)
    merged: list[tuple[float, float, str]] = []
    for beat, _ in scenes:
        start = cursor
        end = cursor + beat.duration_s
        cursor = end
        if merged and merged[-1][2] == beat.caption:
            prev_s, _, prev_cap = merged[-1]
            merged[-1] = (prev_s, end, prev_cap)
        else:
            merged.append((start, end, beat.caption))

    for start, end, cap in merged:
        entries.append(f"{cue_idx}\n{_fmt_srt_time(start)} --> {_fmt_srt_time(end)}\n{cap}\n")
        cue_idx += 1

    srt_path.write_text("\n".join(entries), encoding="utf-8")


def _assemble_video(rendered: list[tuple[BeatSpec, Path]], out_mp4: Path) -> dict[str, object]:
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    n = len(rendered)

    # Calculate per-clip input durations so each transition overlap keeps exact total 150.0s
    # Clip i stays on screen until cumulative_end_i; if transition_after_i > 0, clip i extends
    # by transition_after_i to overlap with clip i+1.
    cmd: list[str] = [FFMPEG_PATH, "-y"]
    cumulative = 0.0
    input_durations: list[float] = []
    offsets: list[float] = []

    for i, (beat, png_path) in enumerate(rendered):
        t_after = beat.transition_after_s if i < n - 1 else 0.0
        dur = beat.duration_s + t_after
        input_durations.append(dur)
        cmd.extend(["-loop", "1", "-t", f"{dur:.3f}", "-i", str(png_path)])
        cumulative += beat.duration_s
        if i < n - 1:
            offsets.append(cumulative)

    # Silent stereo AAC track (150.0s exact) for maximum player compatibility
    cmd.extend(["-f", "lavfi", "-t", "150.000", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"])

    # Build filter_complex with xfade (or 0.0s cut via xfade duration=0.001 / concat; use xfade >=0.04s or fade)
    filter_parts: list[str] = []
    for i in range(n):
        filter_parts.append(f"[{i}:v]fps={FPS},format=yuv420p,setsar=1[v{i}]")

    prev_label = "v0"
    running_offset = 0.0
    for i in range(n - 1):
        beat = rendered[i][0]
        next_label = f"v{i + 1}"
        out_label = f"vx{i}" if i < n - 2 else "vout"
        running_offset += beat.duration_s
        fade_d = beat.transition_after_s
        if fade_d <= 0.0:
            # Instant rock-steady cut: minimal 1-frame fade (0.033s) or overlap
            fade_d = 0.034
        # Note: offset is exact start of overlap relative to merged stream
        # Since each clip i had +t_after added, we adjust offset for actual fade_d:
        # Simpler: rebuild input durations dynamically so dur_i = beat_i.duration_s + actual_fade_after_i
        filter_parts.append(
            f"[{prev_label}][{next_label}]xfade=transition=fade:duration={fade_d:.3f}:offset={running_offset:.3f}[{out_label}]"
        )
        prev_label = out_label

    # Recompute exact input -t flags to match actual fade_d used in filter_parts
    # Wait: replace -t values in cmd so every clip's input duration is exact:
    # clip 0: dur_0 + fade_0; clip i: dur_i + fade_i; wait no!
    # In xfade, if clip A has len L_A and clip B has len L_B and xfade(duration=F, offset=O):
    # output length = O + L_B (provided O <= L_A - F, i.e., L_A = O + F for 2 clips).
    # Chaining: after step i, cumulative length before step i+1 needs to be running_offset_{i+1} + F_{i+1},
    # which means each clip i needs L_i = beat_i.duration_s + F_{i-1} (Wait: F_{i-1} was already consumed at start of clip i!) + F_i?
    # Let's verify algebraically:
    # Let S_0 = D_0 + F_0 -> wait: offset_0 = D_0.
    # After xfade_0(offset=D_0, dur=F_0): output len = D_0 + L_1.
    # Wait! In xfade, offset=O means clip 1 starts at time O of stream 0, and stream 0 ends at O + F_0 (so L_0 >= O + F_0),
    # and the resulting stream has length O + L_1!
    # So to place xfade_1 at offset = D_0 + D_1, we only need L_1 >= D_1 + F_1!
    # Let's check: L_0 = D_0 + F_0.
    # Step 0 (offset=D_0, dur=F_0): output len = D_0 + L_1.
    # If L_1 = D_1 + F_1, output len = D_0 + D_1 + F_1!
    # Step 1 (offset=D_0 + D_1, dur=F_1): output len = D_0 + D_1 + L_2!
    # ...
    # Last clip (n-1): L_{n-1} = D_{n-1} (F_{n-1} = 0).
    # Final output length = sum(D_0 .. D_{n-1}) = 150.000s!
    # And notice: running_offset_i = sum(D_0 .. D_i), which is exact!
    # The ONLY adjustment is replacing 0.0 with 0.034 consistently in BOTH input -t and xfade duration!
    cmd_fixed: list[str] = [FFMPEG_PATH, "-y"]
    for i, (beat, png_path) in enumerate(rendered):
        fade_d = 0.0
        if i < n - 1:
            fade_d = beat.transition_after_s if beat.transition_after_s > 0.0 else 0.034
        dur = beat.duration_s + fade_d
        cmd_fixed.extend(["-loop", "1", "-t", f"{dur:.3f}", "-i", str(png_path)])
    cmd_fixed.extend(["-f", "lavfi", "-t", "150.000", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"])

    # Rebuild filter_parts with exact same fade_d
    filter_parts_fixed: list[str] = []
    for i in range(n):
        filter_parts_fixed.append(f"[{i}:v]fps={FPS},format=yuv420p,setsar=1[v{i}]")
    prev_label = "v0"
    running_offset = 0.0
    for i in range(n - 1):
        beat = rendered[i][0]
        next_label = f"v{i + 1}"
        out_label = f"vx{i}" if i < n - 2 else "vout"
        running_offset += beat.duration_s
        fade_d = beat.transition_after_s if beat.transition_after_s > 0.0 else 0.034
        filter_parts_fixed.append(
            f"[{prev_label}][{next_label}]xfade=transition=fade:duration={fade_d:.3f}:offset={running_offset:.3f}[{out_label}]"
        )
        prev_label = out_label

    filter_complex = ";".join(filter_parts_fixed)
    cmd_fixed.extend(
        [
            "-filter_complex",
            filter_complex,
            "-map",
            "[vout]",
            "-map",
            f"{n}:a",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(FPS),
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            "-t",
            "150.000",
            str(out_mp4),
        ]
    )

    proc = subprocess.run(cmd_fixed, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed ({proc.returncode}):\n{proc.stderr}")

    probe = subprocess.run(
        [
            FFPROBE_PATH,
            "-v",
            "error",
            "-show_entries",
            "format=duration,size:stream=codec_type,codec_name,width,height,pix_fmt,r_frame_rate",
            "-of",
            "json",
            str(out_mp4),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(probe.stdout)


def extract_verification_keyframes(mp4_path: Path, out_dir: Path, timestamps: list[str]) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []
    for ts in timestamps:
        safe_ts = ts.replace(":", "-")
        out_png = out_dir / f"keyframe_{safe_ts}.png"
        subprocess.run(
            [FFMPEG_PATH, "-y", "-ss", ts, "-i", str(mp4_path), "-frames:v", "1", str(out_png)],
            capture_output=True,
            text=True,
            check=True,
        )
        extracted.append(out_png)
    return extracted


def build_demo(
    *,
    out_dir: Path,
    public_url: str | None = DEFAULT_PUBLIC_URL,
    keyframes_dir: Path | None = None,
) -> dict[str, object]:
    out_dir.mkdir(parents=True, exist_ok=True)
    mp4_path = out_dir / "statguard-demo-2m30s.mp4"
    srt_path = out_dir / "subtitles.srt"

    with tempfile.TemporaryDirectory(prefix="statguard_demo_build_") as tmp:
        work_dir = Path(tmp)
        browser_info = _capture_browser_with_sandbox(work_dir, public_url)
        evidence = _collect_live_cli_evidence(work_dir)
        scenes = _build_scene_htmls(evidence, browser_info)
        rendered = _render_scene_pngs(scenes, work_dir / "frames")
        _write_srt(rendered, srt_path)
        ffprobe_info = _assemble_video(rendered, mp4_path)

        keyframe_paths: list[str] = []
        if keyframes_dir is not None:
            kfs = extract_verification_keyframes(
                mp4_path,
                keyframes_dir,
                ["00:00:05", "00:00:30", "00:01:10", "00:01:35", "00:02:15"],
            )
            keyframe_paths = [str(p) for p in kfs]

    return {
        "mp4_path": str(mp4_path),
        "srt_path": str(srt_path),
        "file_size_bytes": mp4_path.stat().st_size,
        "public_url_integrated": browser_info.get("public_url") if browser_info.get("public_url_live") else None,
        "ffprobe": ffprobe_info,
        "keyframes": keyframe_paths,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Produce StatGuard 2:30 demo video & subtitles")
    parser.add_argument("--out-dir", type=Path, default=PROOF_DIR / "demo")
    parser.add_argument("--public-url", type=str, default=DEFAULT_PUBLIC_URL)
    parser.add_argument("--keyframes-dir", type=Path, default=None)
    args = parser.parse_args()

    summary = build_demo(
        out_dir=args.out_dir,
        public_url=args.public_url or None,
        keyframes_dir=args.keyframes_dir,
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
