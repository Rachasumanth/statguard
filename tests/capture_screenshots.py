"""Headless Chrome screenshot capture for StatGuard — API Contract Bench UI verification."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import time
from pathlib import Path

import httpx
from playwright.sync_api import BrowserContext, Page, sync_playwright

from tests.conftest import (
    APP_DIR,
    PROOF_DIR,
    REPO_ROOT,
    SANDBOX_CLIENT_KEY,
    find_free_port,
    start_sandbox_server,
    stop_process,
)

CHROME_PATH = "/home/sumanth/.local/bin/google-chrome"
DEFAULT_VIEWPORT = {"width": 1440, "height": 900}


def _find_variant_visitor_id(sandbox_url: str, target_value: str) -> str:
    headers = {"X-Environment-Key": SANDBOX_CLIENT_KEY}
    for idx in range(1, 200):
        visitor_id = f"vis_proof_{idx}"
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
    raise RuntimeError(f"Could not find deterministic visitor_id for variant {target_value}")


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
    cmd = [
        "npx",
        "vite",
        "--mode",
        "sandbox",
        "--host",
        "127.0.0.1",
        "--port",
        str(app_port),
        "--strictPort",
    ]
    proc = subprocess.Popen(
        cmd,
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


def _capture_mode(
    context: BrowserContext,
    app_url: str,
    visitor_id: str,
    expected_value: str,
    expected_source: str,
    out_path: Path,
    *,
    offline: bool = False,
) -> None:
    if offline:
        context.route("**/api/v1/**", lambda route: route.abort("failed"))
        context.route("**/api/v1/events", lambda route: route.abort("failed"))
        context.route("**/v1/events", lambda route: route.abort("failed"))

    page: Page = context.new_page()
    page.add_init_script(f"window.localStorage.setItem('statguard_visitor_id', {visitor_id!r});")
    page.goto(app_url, wait_until="domcontentloaded")
    footer = page.locator('[data-testid="flagsmith-status-footer"]')
    footer.wait_for(state="visible", timeout=15000)

    # Wait until the expected onboarding mode & source settle in the verification footer
    page.wait_for_function(
        """([val, src]) => {
            const el = document.querySelector('[data-testid="flagsmith-status-footer"]');
            if (!el) return false;
            const txt = el.textContent || '';
            return txt.includes(val) && txt.includes(src);
        }""",
        arg=[expected_value, expected_source],
        timeout=15000,
    )
    page.wait_for_timeout(300)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(out_path), full_page=False)
    page.close()


def capture_all_screenshots(
    proof_screenshots_dir: Path,
    artifact_dir: Path | None = None,
) -> list[tuple[Path, Path | None, str]]:
    """Capture control, treatment, and offline-fallback 1440x900 screenshots."""
    sandbox_proc, _sb_port, sandbox_url = start_sandbox_server(preseed=True, no_rate_limit=True)
    app_port = find_free_port()
    vite_proc: subprocess.Popen[str] | None = None

    try:
        vite_proc = _start_vite_dev(app_port, sandbox_url)
        app_url = f"http://127.0.0.1:{app_port}/"

        control_id = _find_variant_visitor_id(sandbox_url, "blank_canvas")
        treatment_id = _find_variant_visitor_id(sandbox_url, "preloaded_starter")

        targets = [
            (
                "control-blank-canvas.png",
                control_id,
                "blank_canvas",
                "SERVER",
                False,
                "Control arm (blank_canvas) rendered with Flagsmith SERVER source and footer",
            ),
            (
                "treatment-preloaded-starter.png",
                treatment_id,
                "preloaded_starter",
                "SERVER",
                False,
                "Treatment arm (preloaded_starter) rendered with runnable starter spec and footer",
            ),
            (
                "offline-fallback.png",
                "vis_offline_fallback",
                "blank_canvas",
                "DEFAULT_FLAGS",
                True,
                "Offline resilience mode falling back cleanly to DEFAULT_FLAGS (blank_canvas)",
            ),
        ]

        captured: list[tuple[Path, Path | None, str]] = []
        with sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path=CHROME_PATH,
                headless=True,
                args=["--no-sandbox", "--disable-gpu"],
            )
            try:
                for filename, vid, exp_val, exp_src, offline, desc in targets:
                    context = browser.new_context(viewport=DEFAULT_VIEWPORT)
                    try:
                        proof_path = proof_screenshots_dir / filename
                        _capture_mode(
                            context,
                            app_url,
                            vid,
                            exp_val,
                            exp_src,
                            proof_path,
                            offline=offline,
                        )
                        art_path: Path | None = None
                        if artifact_dir is not None:
                            artifact_dir.mkdir(parents=True, exist_ok=True)
                            art_path = artifact_dir / filename
                            shutil.copy2(proof_path, art_path)
                        captured.append((proof_path, art_path, desc))
                    finally:
                        context.close()
            finally:
                browser.close()
        return captured
    finally:
        if vite_proc is not None:
            stop_process(vite_proc)
        stop_process(sandbox_proc)


def main() -> None:
    parser = argparse.ArgumentParser(description="Capture StatGuard API Contract Bench UI screenshots")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=PROOF_DIR / "screenshots",
        help="Destination directory for proof screenshots",
    )
    parser.add_argument(
        "--artifact-dir",
        type=Path,
        default=None,
        help="Optional conversation artifact directory for Swarm UI screenshot copies",
    )
    args = parser.parse_args()

    results = capture_all_screenshots(args.out_dir, args.artifact_dir)
    for proof_path, art_path, desc in results:
        print(f"Captured {proof_path} (artifact copy: {art_path}) — {desc}")


if __name__ == "__main__":
    main()
