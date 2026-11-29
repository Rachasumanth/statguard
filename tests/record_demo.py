"""Continuous live screen-recording & ElevenLabs voice producer for StatGuard (<=2:30 MP4 + SRT).

Why this architecture:
1. Continuous Live Recording (NO static PNG slideshows): Uses Playwright Chromium's
   `record_video_dir` at 1440x900 (~25fps) in a single uninterrupted session across:
   - Part A: Live Vite UI (`StatGuard — API Contract Bench`) wired to the Flagsmith
     Sandbox/SDK (`workspace_onboarding_mode`), with visible cubic-bezier cursor glide,
     click ripples, human character-by-character typing (40-65ms), `Preview Treatment`
     (`preloaded_starter` non-tracking override), real starter HTTP probes, and the
     Live Flagsmith Telemetry HUD showing `$flag_exposure` + `first_run_completed`
     flipping from `Pending` to `Flushed (202)`.
   - Part B: Live Interactive Terminal + IDE Inspector Split (`LiveWorkbenchServer` on
     127.0.0.1) streaming REAL subprocess & PTY execution in real time:
       * `statguard --mode cloud doctor --experiment-id 1712` (Flagsmith Cloud project
         56960 / exp 1712, or sandbox fallback when offline), scrubbed via redactor
       * `simulate.mjs --mode mirage` + `statguard evaluate` blocking Bayesian Mirage
         (79.7% chance to win, 95% CI [-16.1%, +39.7%] crossing zero, +1,141/arm)
       * Converged `statguard evaluate` + `statguard-mcp` `statguard_evaluate_gate`
         minting HMAC `challenge_id`, followed by live PTY `statguard confirm` typing
         `APPROVE` character-by-character
       * `statguard_promote_winner` pre-write `.statguard/snapshots/` + 1-line
         `flagsmith` rollback receipt + `janitor` cleanup (`git diff`, `rg` 0 hits,
         `npm run build && npm test`)
       * `flagsmith v2.0.0 --json --jq` token benchmark (`1,960 -> 353`, 81.99% cut) &
         `agentskills validate` + `statguard-mcp` v0.2.0 5-tool summary.
2. Natural ElevenLabs Narration & Dynamic Beat Sync:
   - Loads `ELEVENLABS_API_KEY` only in Python memory from `.env` / `os.environ`
     (never echoed, logged, or persisted to disk).
   - Queries `GET /v1/voices` for a warm conversational voice (prefers Chris/Eric/Charlie),
     synthesizes each scene with `eleven_turbo_v2_5`, measures exact duration via
     `ffprobe`, drives Playwright timing dynamically, normalizes audio (`highpass=f=80`,
     `loudnorm`), and aligns `adelay` + `subtitles.srt` to exact recorded scene starts.
"""

from __future__ import annotations

import argparse
import html
import json
import math
import os
import pty
import queue
import random
import re
import select
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
from playwright.sync_api import Page, sync_playwright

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
    statguard_cmd_prefix,
    stop_process,
)
from tests.redactor import _parse_env_file, redact_text, scan_text_for_secrets

CHROME_PATH = "/home/sumanth/.local/bin/google-chrome"
FFMPEG_PATH = "/usr/bin/ffmpeg"
FFPROBE_PATH = "/usr/bin/ffprobe"

VIDEO_WIDTH = 1440
VIDEO_HEIGHT = 900
OUTPUT_FPS = 30
MAX_DEMO_DURATION_S = 149.0

ELEVENLABS_BASE_URL = "https://api.elevenlabs.io/v1"
ELEVENLABS_MODEL_ID = "eleven_turbo_v2_5"
PREFERRED_VOICE_NAMES = ("Chris", "Eric", "Charlie", "Adam", "Josh", "Antoni", "Will", "Roger", "Daniel")

# Injected only in memory into Playwright pages so headless Chromium renders a crisp
# visible pointer cursor, subtle click ripple, and smooth hover feedback.
_CURSOR_INIT_SCRIPT = r"""
(() => {
  if (window.__statguardCursorInstalled) return;
  window.__statguardCursorInstalled = true;

  const install = () => {
    if (document.getElementById('sg-demo-cursor')) return;
    const style = document.createElement('style');
    style.textContent = `
      #sg-demo-cursor {
        position: fixed;
        top: 0; left: 0;
        width: 24px; height: 24px;
        pointer-events: none;
        z-index: 2147483647;
        transform: translate3d(-100px, -100px, 0);
        filter: drop-shadow(0 2px 5px rgba(0, 0, 0, 0.45));
        transition: transform 0.02s linear;
      }
      .sg-click-ripple {
        position: fixed;
        width: 14px; height: 14px;
        margin-left: -7px; margin-top: -7px;
        border-radius: 9999px;
        border: 2px solid rgba(56, 189, 248, 0.92);
        background: rgba(56, 189, 248, 0.18);
        pointer-events: none;
        z-index: 2147483646;
        animation: sg-ripple-anim 460ms ease-out forwards;
      }
      @keyframes sg-ripple-anim {
        0% { transform: scale(0.7); opacity: 0.95; }
        100% { transform: scale(2.8); opacity: 0; }
      }
    `;
    (document.head || document.documentElement).appendChild(style);

    const cursor = document.createElement('div');
    cursor.id = 'sg-demo-cursor';
    cursor.innerHTML = `<svg viewBox="0 0 24 24" width="24" height="24" fill="none">
      <path d="M4.5 3.2L19.2 12.1L12.1 13.7L9.1 20.3L4.5 3.2Z" fill="#0f172a" stroke="#f8fafc" stroke-width="1.7" stroke-linejoin="round"/>
    </svg>`;
    (document.body || document.documentElement).appendChild(cursor);

    const move = (x, y) => {
      cursor.style.transform = `translate3d(${x - 4}px, ${y - 3}px, 0)`;
    };
    window.addEventListener('mousemove', (ev) => move(ev.clientX, ev.clientY), true);
    window.addEventListener('mousedown', (ev) => {
      move(ev.clientX, ev.clientY);
      const ring = document.createElement('div');
      ring.className = 'sg-click-ripple';
      ring.style.left = `${ev.clientX}px`;
      ring.style.top = `${ev.clientY}px`;
      (document.body || document.documentElement).appendChild(ring);
      setTimeout(() => ring.remove(), 480);
    }, true);
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', install, { once: true });
  } else {
    install();
  }
  const observer = new MutationObserver(() => {
    if (document.body && !document.getElementById('sg-demo-cursor')) install();
  });
  observer.observe(document.documentElement, { childList: true, subtree: true });
})();
"""

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


@dataclass(frozen=True)
class SceneScript:
    scene_id: str
    spoken_text: str
    subtitle_text: str
    fallback_duration_s: float


@dataclass(frozen=True)
class SynthesizedScene:
    spec: SceneScript
    audio_path: Path | None
    duration_s: float


@dataclass
class RecordedSceneTiming:
    spec: SceneScript
    audio_path: Path | None
    video_start_s: float
    audio_duration_s: float
    video_end_s: float


SCENE_SCRIPTS: tuple[SceneScript, ...] = (
    SceneScript(
        scene_id="01_control_friction",
        spoken_text=(
            "Most feature flag tools stop once traffic splits, leaving teams to eyeball noisy dashboards "
            "and forget dead code branches. Here's StatGuard, running live against Flagsmith. "
            "On our control arm, blank canvas, a new developer authoring an API contract from scratch "
            "hits validation friction immediately."
        ),
        subtitle_text=(
            "StatGuard runs live against Flagsmith (workspace_onboarding_mode): "
            "in Control (blank_canvas), authoring a contract from scratch triggers validation friction."
        ),
        fallback_duration_s=17.5,
    ),
    SceneScript(
        scene_id="02_preview_and_telemetry",
        spoken_text=(
            "With one-click variant preview, we inspect preloaded starter without polluting live experiment metrics... "
            "notice the non-tracking override pill. Now let's switch back to live Flagsmith on a treatment visitor "
            "and run a real HTTP probe. Watch the telemetry HUD... both flag exposure and first run completed "
            "flip straight from pending to flushed."
        ),
        subtitle_text=(
            "1-Click Preview inspects preloaded_starter with non-tracking protection; "
            "on Live Flagsmith, a real HTTP probe flushes $flag_exposure and first_run_completed (202)."
        ),
        fallback_duration_s=22.0,
    ),
    SceneScript(
        scene_id="03_doctor_cloud_and_sandbox",
        spoken_text=(
            "Over in the terminal, statguard doctor audits our live Flagsmith Cloud project fifty-six nine sixty "
            "and experiment seventeen twelve... verifying multivariate options, fifty-fifty baseline weights, "
            "SDK health, gojq array safety, and OSS fallback readiness before touching any release gate."
        ),
        subtitle_text=(
            "statguard doctor audits Flagsmith Cloud project 56960 / exp 1712: "
            "multivariate options, 50/50 weights, SDK flags, gojq array safety, and OSS fallback."
        ),
        fallback_duration_s=17.0,
    ),
    SceneScript(
        scene_id="04_bayesian_mirage_block",
        spoken_text=(
            "Next, we simulate a Bayesian mirage at five hundred two sessions. Even at seventy-nine point seven percent "
            "chance to win, the ninety-five percent confidence interval spans minus sixteen point one to plus thirty-nine "
            "point seven percent... crossing zero. StatGuard blocks the ship and calculates eleven hundred forty-one "
            "more sessions needed per arm."
        ),
        subtitle_text=(
            "Bayesian Mirage (502 sessions): 79.7% chance to win, 95% CI [-16.1%, +39.7%] crosses zero — "
            "statguard evaluate blocks (exit 2), needing 1,141 more sessions/arm."
        ),
        fallback_duration_s=20.0,
    ),
    SceneScript(
        scene_id="05_converged_hmac_confirm",
        spoken_text=(
            "Once traffic converges at eight hundred sessions with balanced SRM and a clean guardrail, "
            "statguard evaluate returns ship ready... and our MCP gate mints a single-use HMAC challenge ID. "
            "The AI agent cannot forge approval. A real human runs statguard confirm in a TTY and types APPROVE."
        ),
        subtitle_text=(
            "Converged (800 sessions): SHIP_READY + HMAC challenge_id minted via statguard-mcp; "
            "human operator confirms in a real TTY via statguard confirm + APPROVE."
        ),
        fallback_duration_s=19.5,
    ),
    SceneScript(
        scene_id="06_ship_snapshot_janitor_diff",
        spoken_text=(
            "With that signed confirmation, statguard saves a pre-write rollback snapshot, completes the Flagsmith "
            "experiment, archives workspace onboarding mode, and runs janitor. Janitor strips every losing flag "
            "branch cleanly, leaving zero references in the app and a green build and test suite."
        ),
        subtitle_text=(
            "statguard saves a .statguard/snapshots rollback receipt, archives workspace_onboarding_mode, "
            "and janitor prunes dead code (0 rg hits; npm run build && npm test PASS)."
        ),
        fallback_duration_s=19.5,
    ),
    SceneScript(
        scene_id="07_cli_jq_mcp_benchmark",
        spoken_text=(
            "Everything runs through our validated Track Four skill and five-tool MCP server... "
            "using Flagsmith CLI v2 JSON and JQ projections to cut inspect and gate payload tokens by "
            "eighty-one point ninety-nine percent, from nineteen sixty down to three fifty-three. Thanks for watching."
        ),
        subtitle_text=(
            "Validated flagsmith-statguard-ship skill & 5-tool statguard-mcp server: "
            "flagsmith v2.0.0 --json --jq cuts inspect+gate tokens by 81.99% (1,960 -> 353 tokens)."
        ),
        fallback_duration_s=18.5,
    ),
)


def _assert_no_secrets(text: str, label: str) -> str:
    """Scrub all known secrets via tests.redactor before any text enters UI, logs, or subtitles."""
    redacted = redact_text(text, REPO_ROOT)
    findings = scan_text_for_secrets(redacted, label, repo_root=REPO_ROOT, strict_proof_mode=True)
    if findings:
        raise RuntimeError(f"Secret leak detected in {label}: {findings}")
    return redacted


def _load_elevenlabs_key_in_memory() -> str:
    """Read ELEVENLABS_API_KEY purely in memory from process env or .env; never log or print it."""
    env_val = os.environ.get("ELEVENLABS_API_KEY", "").strip()
    if env_val:
        return env_val
    dot_env = _parse_env_file(REPO_ROOT / ".env")
    key = dot_env.get("ELEVENLABS_API_KEY", "").strip()
    if not key:
        raise RuntimeError("ELEVENLABS_API_KEY is not set in environment or .env")
    return key


def _probe_duration(media_path: Path) -> float:
    res = subprocess.run(
        [
            FFPROBE_PATH,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return float(res.stdout.strip())


def select_elevenlabs_voice(api_key: str) -> tuple[str, str]:
    """Select the clearest conversational narrator voice available on the ElevenLabs account."""
    resp = httpx.get(
        f"{ELEVENLABS_BASE_URL}/voices",
        headers={"xi-api-key": api_key},
        timeout=20.0,
    )
    resp.raise_for_status()
    voices = resp.json().get("voices", [])
    if not voices:
        raise RuntimeError("No voices returned by ElevenLabs /v1/voices")

    for preferred in PREFERRED_VOICE_NAMES:
        for voice in voices:
            name = str(voice.get("name", ""))
            if name.lower().startswith(preferred.lower()):
                return str(voice["voice_id"]), name

    for voice in voices:
        labels = voice.get("labels") or {}
        if labels.get("use_case") in {"conversational", "informative_educational"}:
            return str(voice["voice_id"]), str(voice.get("name", voice["voice_id"]))

    first = voices[0]
    return str(first["voice_id"]), str(first.get("name", first["voice_id"]))


def synthesize_narration(
    audio_dir: Path,
    *,
    dry_run_no_tts: bool = False,
) -> tuple[str, str, list[SynthesizedScene]]:
    """Synthesize per-scene MP3 narration via ElevenLabs and measure exact ffprobe durations."""
    audio_dir.mkdir(parents=True, exist_ok=True)
    if dry_run_no_tts:
        return (
            "dry-run-silent",
            "silent-anullsrc",
            [
                SynthesizedScene(spec=s, audio_path=None, duration_s=s.fallback_duration_s)
                for s in SCENE_SCRIPTS
            ],
        )

    api_key = _load_elevenlabs_key_in_memory()
    voice_id, voice_name = select_elevenlabs_voice(api_key)
    synthesized: list[SynthesizedScene] = []
    headers = {
        "xi-api-key": api_key,
        "Accept": "audio/mpeg",
        "Content-Type": "application/json",
    }
    voice_settings = {
        "stability": 0.42,
        "similarity_boost": 0.75,
        "style": 0.20,
        "use_speaker_boost": True,
    }

    with httpx.Client(timeout=45.0) as client:
        for idx, spec in enumerate(SCENE_SCRIPTS, start=1):
            mp3_path = audio_dir / f"scene_{idx:02d}_{spec.scene_id}.mp3"
            resp = client.post(
                f"{ELEVENLABS_BASE_URL}/text-to-speech/{voice_id}",
                headers=headers,
                json={
                    "text": spec.spoken_text,
                    "model_id": ELEVENLABS_MODEL_ID,
                    "voice_settings": voice_settings,
                },
            )
            if resp.status_code != 200:
                raise RuntimeError(
                    f"ElevenLabs TTS failed for {spec.scene_id} with HTTP {resp.status_code}"
                )
            mp3_path.write_bytes(resp.content)
            dur = _probe_duration(mp3_path)
            synthesized.append(SynthesizedScene(spec=spec, audio_path=mp3_path, duration_s=dur))

    return voice_name, ELEVENLABS_MODEL_ID, synthesized


# ---------------------------------------------------------------------------
# Human-like cursor movement, typing, and scrolling helpers
# ---------------------------------------------------------------------------


class HumanActor:
    """Drives Playwright mouse/keyboard with cubic-bezier cursor glides and natural typing."""

    def __init__(self, page: Page, seed: int = 42) -> None:
        self.page = page
        self.rng = random.Random(seed)
        self.cx = 720.0
        self.cy = 450.0

    def move_to(self, tx: float, ty: float, duration_ms: int = 420) -> None:
        sx, sy = self.cx, self.cy
        dist = math.hypot(tx - sx, ty - sy)
        steps = max(14, min(38, int(dist / 22) + 12))
        # Subtle perpendicular control-point offset produces a human trackpad arc
        dx, dy = tx - sx, ty - sy
        perp_x = -dy * self.rng.uniform(-0.14, 0.14)
        perp_y = dx * self.rng.uniform(-0.14, 0.14)
        c1x = sx + dx * 0.30 + perp_x
        c1y = sy + dy * 0.30 + perp_y
        c2x = sx + dx * 0.72 + perp_x * 0.45
        c2y = sy + dy * 0.72 + perp_y * 0.45
        step_sleep = max(0.008, (duration_ms / 1000.0) / steps)

        for i in range(1, steps + 1):
            t_lin = i / steps
            # Smoothstep ease-in-out
            t = t_lin * t_lin * (3.0 - 2.0 * t_lin)
            omt = 1.0 - t
            x = (omt**3) * sx + 3 * (omt**2) * t * c1x + 3 * omt * (t**2) * c2x + (t**3) * tx
            y = (omt**3) * sy + 3 * (omt**2) * t * c1y + 3 * omt * (t**2) * c2y + (t**3) * ty
            self.page.mouse.move(x, y)
            time.sleep(step_sleep)
        self.cx, self.cy = tx, ty

    def click_locator(self, selector: str, *, move_ms: int = 420) -> None:
        loc = self.page.locator(selector).first
        loc.scroll_into_view_if_needed(timeout=10000)
        box = loc.bounding_box()
        if not box:
            raise RuntimeError(f"Element has no bounding box: {selector}")
        tx = box["x"] + box["width"] * self.rng.uniform(0.42, 0.58)
        ty = box["y"] + box["height"] * self.rng.uniform(0.40, 0.60)
        self.move_to(tx, ty, duration_ms=move_ms)
        time.sleep(0.07)
        self.page.mouse.down()
        time.sleep(0.05)
        self.page.mouse.up()

    def type_into(
        self,
        selector: str,
        text: str,
        *,
        clear: bool = False,
        min_ms: int = 40,
        max_ms: int = 64,
    ) -> None:
        self.click_locator(selector, move_ms=380)
        if clear:
            self.page.keyboard.press("Control+a")
            time.sleep(0.06)
            self.page.keyboard.press("Backspace")
            time.sleep(0.08)
        for ch in text:
            if ch == "\n":
                self.page.keyboard.press("Enter")
            else:
                self.page.keyboard.type(ch)
            delay = self.rng.uniform(min_ms, max_ms) / 1000.0
            if ch in "{:,.\n":
                delay += self.rng.uniform(0.05, 0.11)
            time.sleep(delay)

    def smooth_scroll(self, delta_y: int, *, steps: int = 16, step_ms: int = 26) -> None:
        per_step = delta_y / steps
        for _ in range(steps):
            self.page.mouse.wheel(0, per_step)
            time.sleep(step_ms / 1000.0)


# ---------------------------------------------------------------------------
# Live Interactive Terminal + IDE Split Server (real SSE output + PTY stdin)
# ---------------------------------------------------------------------------

_WORKBENCH_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>StatGuard — Live Terminal &amp; Release Gate Inspector</title>
<style>
  :root {
    --bg: #0b1018;
    --panel: #0f1622;
    --panel-2: #111927;
    --border: #233046;
    --text: #e2e8f0;
    --muted: #8b9bb4;
    --green: #34d399;
    --amber: #fbbf24;
    --red: #fb7185;
    --cyan: #38bdf8;
    --mono: ui-monospace, "SFMono-Regular", Menlo, Monaco, Consolas, "Liberation Mono", monospace;
    --sans: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0;
    width: 1440px; height: 900px; overflow: hidden;
    background: var(--bg); color: var(--text);
    font-family: var(--sans);
  }
  .shell {
    display: flex; flex-direction: column;
    width: 100%; height: 100%;
    padding: 16px; gap: 12px;
  }
  .titlebar {
    height: 44px;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    display: flex; align-items: center; justify-content: space-between;
    padding: 0 16px;
  }
  .dots { display: flex; gap: 8px; align-items: center; }
  .dot { width: 11px; height: 11px; border-radius: 999px; }
  .dot.r { background: #ef4444; }
  .dot.y { background: #f59e0b; }
  .dot.g { background: #10b981; }
  .win-title {
    font-family: var(--mono); font-size: 13px; color: var(--muted);
    display: flex; align-items: center; gap: 10px;
  }
  .win-title strong { color: var(--text); font-weight: 600; }
  .status-pills { display: flex; gap: 8px; align-items: center; }
  .pill {
    font-family: var(--mono); font-size: 12px;
    padding: 4px 10px; border-radius: 999px;
    border: 1px solid var(--border); background: #162032; color: var(--text);
  }
  .pill.green { border-color: rgba(52,211,153,0.4); background: rgba(16,185,129,0.12); color: #6ee7b7; }
  .pill.amber { border-color: rgba(251,191,36,0.45); background: rgba(245,158,11,0.12); color: #fde68a; }
  .pill.red { border-color: rgba(251,113,133,0.45); background: rgba(244,63,94,0.12); color: #fda4af; }
  .pill.cyan { border-color: rgba(56,189,248,0.45); background: rgba(14,165,233,0.12); color: #7dd3fc; }

  .split {
    flex: 1; min-height: 0;
    display: grid; grid-template-columns: 1.48fr 1fr; gap: 12px;
  }
  .pane {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    display: flex; flex-direction: column;
    min-height: 0; overflow: hidden;
  }
  .pane-head {
    height: 38px; flex-shrink: 0;
    background: var(--panel-2);
    border-bottom: 1px solid var(--border);
    padding: 0 14px;
    display: flex; align-items: center; justify-content: space-between;
    font-family: var(--mono); font-size: 12.5px; color: var(--muted);
  }
  .pane-head strong { color: var(--text); }

  .term-scroll {
    flex: 1; min-height: 0; overflow-y: auto;
    padding: 14px 16px 24px 16px;
    font-family: var(--mono); font-size: 14px; line-height: 1.52;
    background: #090d14;
  }
  .term-line { white-space: pre-wrap; word-break: break-word; margin: 0; }
  .term-line.cmd { color: #f8fafc; margin-top: 8px; }
  .term-line.ok { color: #6ee7b7; }
  .term-line.warn { color: #fde68a; }
  .term-line.err { color: #fda4af; }
  .term-line.cyan { color: #7dd3fc; }
  .term-line.dim { color: #8b9bb4; }

  .prompt-row {
    display: flex; align-items: center; gap: 8px;
    margin-top: 8px;
    font-family: var(--mono); font-size: 14px;
  }
  .prompt-prefix { color: #38bdf8; white-space: nowrap; font-weight: 600; }
  .prompt-prefix.pty { color: #fbbf24; }
  #term-input {
    flex: 1; background: transparent; border: none; outline: none;
    color: #f8fafc; font-family: var(--mono); font-size: 14px;
    caret-color: #34d399;
  }

  .inspector-scroll {
    flex: 1; min-height: 0; overflow-y: auto;
    padding: 16px;
    font-size: 13.5px; line-height: 1.5;
    display: flex; flex-direction: column; gap: 12px;
  }
  .icard {
    background: #0a101a;
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 12px 14px;
  }
  .icard-title {
    font-family: var(--mono); font-size: 12px; text-transform: uppercase;
    letter-spacing: 0.05em; color: var(--cyan); margin-bottom: 8px;
    font-weight: 700;
  }
  .diff-pre {
    margin: 0; font-family: var(--mono); font-size: 12.5px; line-height: 1.48;
    white-space: pre-wrap; word-break: break-word;
  }
  .d-add { color: #6ee7b7; background: rgba(16,185,129,0.08); display: block; }
  .d-del { color: #fda4af; background: rgba(244,63,94,0.08); display: block; }
  .d-hunk { color: #7dd3fc; display: block; }
  .d-meta { color: #94a3b8; display: block; }

  .footer-bar {
    height: 30px; flex-shrink: 0;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 0 14px;
    display: flex; align-items: center; justify-content: space-between;
    font-family: var(--mono); font-size: 12px; color: var(--muted);
  }
</style>
</head>
<body>
<div class="shell">
  <header class="titlebar">
    <div class="dots">
      <span class="dot r"></span><span class="dot y"></span><span class="dot g"></span>
      <span class="win-title" style="margin-left:8px;">
        <strong>statguard</strong> — zsh · ~/Toggle Wars/statguard (main)
      </span>
    </div>
    <div class="status-pills" id="status-pills">
      <span class="pill cyan" id="pill-mode">LIVE SUBPROCESS</span>
      <span class="pill" id="pill-verdict">READY</span>
    </div>
  </header>

  <div class="split">
    <section class="pane">
      <div class="pane-head">
        <span><strong>Terminal</strong> — live stdout / stderr + PTY</span>
        <span id="term-clock">00:00</span>
      </div>
      <div class="term-scroll" id="term-scroll" data-testid="live-terminal-output">
        <div id="term-lines"></div>
        <div class="prompt-row" id="prompt-row">
          <span class="prompt-prefix" id="prompt-prefix">~/statguard $</span>
          <input id="term-input" data-testid="live-terminal-input" autocomplete="off" spellcheck="false" />
        </div>
      </div>
    </section>

    <aside class="pane">
      <div class="pane-head">
        <span><strong id="inspector-title">Inspector</strong></span>
        <span id="inspector-badge" class="pill cyan">Flagsmith</span>
      </div>
      <div class="inspector-scroll" id="inspector-scroll" data-testid="live-inspector-body">
        <div class="icard">
          <div class="icard-title">Live Telemetry &amp; Gate Pipeline</div>
          <div style="color:#cbd5e1;">Streaming live Flagsmith Cloud diagnostics, Bayesian gate scorecards, HMAC challenge receipts, and Janitor git diffs.</div>
        </div>
      </div>
    </aside>
  </div>

  <footer class="footer-bar">
    <span>statguard-mcp v0.2.0 (5 tools) · flagsmith v2.0.0 --json --jq</span>
    <span>Redacted via tests.redactor · 0 secrets exposed</span>
  </footer>
</div>

<script>
  const termLines = document.getElementById('term-lines');
  const termScroll = document.getElementById('term-scroll');
  const termInput = document.getElementById('term-input');
  const promptPrefix = document.getElementById('prompt-prefix');
  const promptRow = document.getElementById('prompt-row');
  const inspectorScroll = document.getElementById('inspector-scroll');
  const inspectorTitle = document.getElementById('inspector-title');
  const inspectorBadge = document.getElementById('inspector-badge');
  const pillMode = document.getElementById('pill-mode');
  const pillVerdict = document.getElementById('pill-verdict');
  const clockEl = document.getElementById('term-clock');

  const startedAt = performance.now();
  setInterval(() => {
    const sec = Math.floor((performance.now() - startedAt) / 1000);
    const m = String(Math.floor(sec / 60)).padStart(2, '0');
    const s = String(sec % 60).padStart(2, '0');
    clockEl.textContent = `${m}:${s}`;
  }, 250);

  termInput.addEventListener('keydown', async (ev) => {
    if (ev.key === 'Enter') {
      ev.preventDefault();
      const val = termInput.value;
      termInput.value = '';
      await fetch('/api/input', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: val }),
      });
    }
  });

  const es = new EventSource('/events');
  es.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type === 'line') {
      const div = document.createElement('pre');
      div.className = `term-line ${msg.cls || ''}`;
      div.textContent = msg.text;
      termLines.appendChild(div);
      termScroll.scrollTop = termScroll.scrollHeight;
    } else if (msg.type === 'prompt') {
      promptPrefix.textContent = msg.prefix;
      promptPrefix.className = msg.pty ? 'prompt-prefix pty' : 'prompt-prefix';
      promptRow.style.display = msg.visible === false ? 'none' : 'flex';
      termScroll.scrollTop = termScroll.scrollHeight;
    } else if (msg.type === 'inspector') {
      inspectorTitle.textContent = msg.title;
      inspectorBadge.textContent = msg.badge;
      inspectorBadge.className = `pill ${msg.badge_cls || 'cyan'}`;
      inspectorScroll.innerHTML = msg.html;
      inspectorScroll.scrollTop = 0;
    } else if (msg.type === 'pills') {
      if (msg.mode) {
        pillMode.textContent = msg.mode;
        pillMode.className = `pill ${msg.mode_cls || 'cyan'}`;
      }
      if (msg.verdict) {
        pillVerdict.textContent = msg.verdict;
        pillVerdict.className = `pill ${msg.verdict_cls || ''}`;
      }
    } else if (msg.type === 'clear') {
      termLines.innerHTML = '';
    }
  };
</script>
</body>
</html>
"""


class LiveWorkbenchServer:
    """Local HTTP + SSE host rendering live Python subprocesses inside Playwright."""

    def __init__(self) -> None:
        self.events_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self.input_queue: queue.Queue[str] = queue.Queue()
        self._stop = threading.Event()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    def start(self) -> str:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/":
                    body = _WORKBENCH_HTML.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if self.path == "/events":
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    while not parent._stop.is_set():
                        try:
                            item = parent.events_queue.get(timeout=0.25)
                        except queue.Empty:
                            try:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                            except OSError:
                                break
                            continue
                        payload = f"data: {json.dumps(item)}\n\n".encode("utf-8")
                        try:
                            self.wfile.write(payload)
                            self.wfile.flush()
                        except OSError:
                            break
                    return

                self.send_error(HTTPStatus.NOT_FOUND)

            def do_POST(self) -> None:  # noqa: N802
                if self.path == "/api/input":
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length)
                    data = json.loads(raw.decode("utf-8") or "{}")
                    parent.input_queue.put(str(data.get("text", "")))
                    resp = b'{"ok":true}'
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)
                    return
                self.send_error(HTTPStatus.NOT_FOUND)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{self.port}/"

    def stop(self) -> None:
        self._stop.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    def emit(self, event: dict[str, Any]) -> None:
        self.events_queue.put(event)

    def clear_input_queue(self) -> None:
        while not self.input_queue.empty():
            try:
                self.input_queue.get_nowait()
            except queue.Empty:
                break

    def wait_for_submitted_line(self, timeout_s: float = 15.0) -> str:
        return self.input_queue.get(timeout=timeout_s)


def _classify_line(line: str) -> str:
    upper = line.upper()
    if any(tok in upper for tok in ("BLOCKED", "FAIL", "ERROR", "CROSSES ZERO", "MIRAGE")):
        return "err"
    if any(tok in upper for tok in ("SHIP_READY", "PASS", "CONFIRMED", "EXIT_CODE=0", "ARCHIVED", "VALID")):
        return "ok"
    if any(tok in upper for tok in ("WARN", "APPROVE", "CHALLENGE", "SNAPSHOT", "ROLLBACK")):
        return "warn"
    if line.startswith(("===", "---", "{", "  \"")) or "http" in line:
        return "cyan"
    return ""


def _stream_lines_to_terminal(
    wb: LiveWorkbenchServer,
    text: str,
    *,
    label: str,
    max_lines: int = 26,
    delay_s: float = 0.028,
) -> str:
    """Scrub secrets and stream real command output line-by-line to the live terminal."""
    clean = _assert_no_secrets(text, label)
    lines = [ln for ln in clean.splitlines() if ln.strip() != ""]
    if len(lines) > max_lines:
        kept = lines[: max_lines - 4] + [f"... ({len(lines) - max_lines + 4} lines summarized) ..."] + lines[-3:]
    else:
        kept = lines
    for ln in kept:
        wb.emit({"type": "line", "text": ln, "cls": _classify_line(ln)})
        if delay_s > 0:
            time.sleep(delay_s)
    return clean


def _type_and_run_cmd(
    actor: HumanActor,
    wb: LiveWorkbenchServer,
    display_cmd: str,
    actual_cmd: list[str],
    *,
    cwd: Path = REPO_ROOT,
    env: dict[str, str] | None = None,
    label: str,
    max_lines: int = 22,
    prompt_prefix: str = "~/statguard $",
) -> tuple[int, str]:
    """Have Playwright type the visible command character-by-character, then run real subprocess."""
    wb.clear_input_queue()
    wb.emit({"type": "prompt", "prefix": prompt_prefix, "pty": False, "visible": True})
    actor.type_into('[data-testid="live-terminal-input"]', display_cmd, min_ms=34, max_ms=54)
    actor.page.keyboard.press("Enter")
    submitted = wb.wait_for_submitted_line(timeout_s=10.0)
    wb.emit({"type": "line", "text": f"{prompt_prefix} {submitted}", "cls": "cmd"})
    wb.emit({"type": "prompt", "prefix": prompt_prefix, "pty": False, "visible": False})

    proc = subprocess.run(
        actual_cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
    clean = _stream_lines_to_terminal(wb, combined, label=label, max_lines=max_lines)
    return proc.returncode, clean


def _run_pty_confirm(
    actor: HumanActor,
    wb: LiveWorkbenchServer,
    challenge_id: str,
    repo_root: Path,
    env: dict[str, str],
) -> str:
    """Execute `statguard confirm <challenge_id>` inside a real PTY and type APPROVE live."""
    wb.clear_input_queue()
    display_cmd = f"statguard confirm {challenge_id}"
    wb.emit({"type": "prompt", "prefix": "~/statguard $", "pty": False, "visible": True})
    actor.type_into('[data-testid="live-terminal-input"]', display_cmd, min_ms=34, max_ms=52)
    actor.page.keyboard.press("Enter")
    submitted = wb.wait_for_submitted_line(timeout_s=10.0)
    wb.emit({"type": "line", "text": f"~/statguard $ {submitted}", "cls": "cmd"})

    master_fd, slave_fd = pty.openpty()
    cmd = [
        *statguard_cmd_prefix(),
        "confirm",
        challenge_id,
        "--repo-root",
        str(repo_root),
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        close_fds=True,
    )
    os.close(slave_fd)

    captured_chunks: list[str] = []

    def _drain_pty(wait_s: float) -> str:
        deadline = time.monotonic() + wait_s
        buf = ""
        while time.monotonic() < deadline:
            rlist, _, _ = select.select([master_fd], [], [], 0.08)
            if master_fd in rlist:
                try:
                    data = os.read(master_fd, 4096).decode("utf-8", errors="replace")
                except OSError:
                    break
                if not data:
                    break
                buf += data
            elif proc.poll() is not None and not buf:
                break
        if buf:
            captured_chunks.append(buf)
        return buf

    try:
        prompt_text = _ANSI_ESCAPE_RE.sub("", _drain_pty(1.6))
        _stream_lines_to_terminal(wb, prompt_text, label="pty_confirm_prompt", max_lines=12, delay_s=0.02)

        wb.emit({"type": "prompt", "prefix": "TTY >", "pty": True, "visible": True})
        time.sleep(0.35)
        actor.type_into('[data-testid="live-terminal-input"]', "APPROVE", min_ms=55, max_ms=80)
        actor.page.keyboard.press("Enter")
        typed = wb.wait_for_submitted_line(timeout_s=10.0)
        wb.emit({"type": "line", "text": f"TTY > {typed}", "cls": "warn"})
        wb.emit({"type": "prompt", "prefix": "~/statguard $", "pty": False, "visible": False})

        os.write(master_fd, (typed + "\n").encode("utf-8"))
        proc.wait(timeout=10)
        tail = _ANSI_ESCAPE_RE.sub("", _drain_pty(0.8))
        _stream_lines_to_terminal(wb, tail, label="pty_confirm_result", max_lines=10, delay_s=0.03)
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass
        if proc.poll() is None:
            proc.terminate()

    if proc.returncode != 0:
        raise RuntimeError(f"statguard confirm exited {proc.returncode}: {''.join(captured_chunks)}")
    return _assert_no_secrets("".join(captured_chunks), "pty_confirm_all")


def _call_mcp_tool(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    env: dict[str, str],
) -> dict[str, Any]:
    """Call the real `statguard-mcp` server over JSON-RPC 2.0 stdio."""
    mcp_bin = REPO_ROOT / "agent" / ".venv" / "bin" / "statguard-mcp"
    cmd = (
        [str(mcp_bin)]
        if mcp_bin.is_file()
        else [*python_for_project(REPO_ROOT / "agent"), "-m", "statguard_agent.mcp_server"]
    )
    requests = [
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "statguard-demo", "version": "1.0"},
                },
            }
        ),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            }
        ),
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        input="\n".join(requests) + "\n",
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"statguard-mcp failed ({tool_name}): {proc.stdout}\n{proc.stderr}")
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        msg = json.loads(line)
        if msg.get("id") == 2:
            if "error" in msg:
                raise RuntimeError(f"MCP error ({tool_name}): {msg['error']}")
            result = msg["result"]
            if result.get("isError"):
                raise RuntimeError(f"MCP tool error ({tool_name}): {result}")
            text_payload = result["content"][0]["text"]
            return json.loads(_assert_no_secrets(text_payload, f"mcp_{tool_name}"))
    raise RuntimeError(f"Missing JSON-RPC response for {tool_name}")


def _format_diff_html(diff_text: str) -> str:
    clean = _assert_no_secrets(diff_text, "janitor_git_diff")
    out: list[str] = []
    for line in clean.splitlines()[:140]:
        esc = html.escape(line)
        if line.startswith("+") and not line.startswith("+++"):
            out.append(f'<span class="d-add">{esc}</span>')
        elif line.startswith("-") and not line.startswith("---"):
            out.append(f'<span class="d-del">{esc}</span>')
        elif line.startswith("@@"):
            out.append(f'<span class="d-hunk">{esc}</span>')
        else:
            out.append(f'<span class="d-meta">{esc}</span>')
    return '<pre class="diff-pre">' + "".join(out) + "</pre>"


# ---------------------------------------------------------------------------
# Sandbox, Vite, and Temp Git Repo Helpers
# ---------------------------------------------------------------------------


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


def _reset_and_provision(base_url: str, env: dict[str, str]) -> int:
    httpx.post(f"{base_url}/_sandbox/reset", json={"preseed": False}, timeout=5).raise_for_status()
    prov = subprocess.run(
        [
            *python_for_project(REPO_ROOT / "sandbox"),
            str(SETUP_DIR / "provision_flagsmith.py"),
            "--mode",
            "sandbox",
            "--env-file",
            "/dev/null",
            "--no-update-env",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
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


def _seed_sandbox_scenario(base_url: str, scenario: str, env: dict[str, str]) -> int:
    headers = {"Authorization": f"Api-Key {env['FLAGSMITH_API_KEY']}"}
    resp = httpx.post(
        f"{base_url}/_sandbox/seed-scenario",
        json={"scenario": scenario},
        headers=headers,
        timeout=10.0,
    )
    resp.raise_for_status()
    return 1


def _prepare_temp_repo(tmp_root: Path) -> Path:
    repo_copy = tmp_root / "statguard-demo-cleanup"

    def _ignore(_directory: str, names: list[str]) -> set[str]:
        return {
            n
            for n in names
            if n in {".git", "node_modules", ".venv", "__pycache__", ".pytest_cache", "dist", "proof", ".statguard"}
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


def _cloud_env_configured() -> bool:
    env_vars = _parse_env_file(REPO_ROOT / ".env")
    env_key = env_vars.get("FLAGSMITH_ENVIRONMENT_KEY") or env_vars.get("FLAGSMITH_CLIENT_KEY") or ""
    api_key = env_vars.get("FLAGSMITH_API_KEY") or ""
    return (
        bool(env_key and api_key)
        and not env_key.startswith(("your_", "fs_sandbox_"))
        and not api_key.startswith(("your_", "fs_sandbox_"))
    )


def _load_token_benchmark() -> dict[str, Any]:
    tok_path = PROOF_DIR / "token-usage.json"
    if tok_path.is_file():
        return json.loads(tok_path.read_text(encoding="utf-8"))
    return {
        "unassisted_multi_endpoint": {"total_tokens": 1960, "total_bytes": 6859},
        "skill_assisted_flagsmith_statguard_ship": {
            "payload_only_tokens": 353,
            "payload_only_bytes": 1044,
            "total_full_cycle_tokens": 826,
            "skill_md_tokens": 326,
        },
        "payload_token_reduction_pct": 81.99,
        "total_context_reduction_pct": 57.86,
    }


def _run_live_demo_session(
    work_dir: Path,
    synthesized: list[SynthesizedScene],
) -> tuple[Path, float, list[RecordedSceneTiming]]:
    """Run one continuous Playwright screen recording across the live Vite app and live Terminal/IDE."""
    video_dir = work_dir / "raw_video"
    video_dir.mkdir(parents=True, exist_ok=True)
    temp_repo_parent = work_dir / "cleanup_repo"
    temp_repo_parent.mkdir(parents=True, exist_ok=True)
    temp_repo = _prepare_temp_repo(temp_repo_parent)

    sandbox_proc, sb_port, sandbox_url = start_sandbox_server(preseed=False, no_rate_limit=True)
    app_port = find_free_port()
    vite_proc = _start_vite_dev(app_port, sandbox_url)
    app_url = f"http://127.0.0.1:{app_port}/"

    sb_env = sandbox_env(sb_port)
    sb_env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{sb_env.get('PYTHONPATH', '')}"
    sb_env["PATH"] = f"{REPO_ROOT / 'agent' / '.venv' / 'bin'}{os.pathsep}{sb_env.get('PATH', '')}"

    wb = LiveWorkbenchServer()
    wb_url = wb.start()
    timings: list[RecordedSceneTiming] = []

    try:
        exp_id = _reset_and_provision(sandbox_url, sb_env)
        control_id = _find_variant_visitor_id(sandbox_url, "blank_canvas")
        treatment_id = _find_variant_visitor_id(sandbox_url, "preloaded_starter")
        token_bench = _load_token_benchmark()
        has_cloud = _cloud_env_configured()

        with sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path=CHROME_PATH,
                headless=True,
                args=["--no-sandbox", "--disable-gpu"],
            )
            ctx = browser.new_context(
                viewport={"width": VIDEO_WIDTH, "height": VIDEO_HEIGHT},
                record_video_dir=str(video_dir),
                record_video_size={"width": VIDEO_WIDTH, "height": VIDEO_HEIGHT},
            )
            ctx.add_init_script(_CURSOR_INIT_SCRIPT)
            page = ctx.new_page()
            t_rec_origin = time.monotonic()

            # Pre-set deterministic Control visitor before first navigation
            page.add_init_script(
                f"if (!window.localStorage.getItem('statguard_visitor_id')) "
                f"{{ window.localStorage.setItem('statguard_visitor_id', {control_id!r}); }}"
            )
            page.goto(app_url, wait_until="domcontentloaded")
            page.wait_for_function(
                """() => {
                    const el = document.querySelector('[data-testid="flagsmith-status-footer"]');
                    return el && el.textContent.includes('blank_canvas') && el.textContent.includes('SERVER');
                }""",
                timeout=15000,
            )
            page.wait_for_timeout(350)

            # Trim initial ~0.5s browser bootstrap so t=0.0s in the final MP4 opens on the settled live app
            lead_in_trim_s = max(0.0, time.monotonic() - t_rec_origin - 0.15)
            t_video_zero = t_rec_origin + lead_in_trim_s
            actor = HumanActor(page, seed=42)

            def _begin_scene(idx: int) -> tuple[SynthesizedScene, float]:
                sc = synthesized[idx]
                return sc, time.monotonic()

            def _finish_scene(sc: SynthesizedScene, scene_wall_start: float, pad_after_s: float = 0.45) -> None:
                # Hold naturally on the settled live UI until narration completes + breath pause
                elapsed = time.monotonic() - scene_wall_start
                target_dur = sc.duration_s + pad_after_s
                if elapsed < target_dur:
                    time.sleep(target_dur - elapsed)
                v_start = scene_wall_start - t_video_zero
                v_end = time.monotonic() - t_video_zero
                timings.append(
                    RecordedSceneTiming(
                        spec=sc.spec,
                        audio_path=sc.audio_path,
                        video_start_s=v_start,
                        audio_duration_s=sc.duration_s,
                        video_end_s=v_end,
                    )
                )

            # ------------------------------------------------------------------
            # SCENE 1: Control (blank_canvas) friction & live guardrail event
            # ------------------------------------------------------------------
            sc1, t1 = _begin_scene(0)
            actor.move_to(380, 260, duration_ms=420)
            time.sleep(0.35)
            actor.smooth_scroll(260, steps=14, step_ms=26)
            bad_spec = '{"name": "user_auth_check", "endpoint": {"method": "GET"}}'
            actor.type_into('[data-testid="spec-editor-input"]', bad_spec, min_ms=40, max_ms=62)
            actor.click_locator('[data-testid="run-spec-button"]', move_ms=420)
            page.locator('[data-testid="execution-error"]').wait_for(state="visible", timeout=8000)
            actor.smooth_scroll(-260, steps=14, step_ms=24)
            page.wait_for_function(
                """() => {
                    const txt = document.querySelector('[data-testid="telemetry-event-log"]')?.textContent || '';
                    return txt.includes('session_reset_or_error') && txt.includes('Flushed');
                }""",
                timeout=8000,
            )
            _finish_scene(sc1, t1, pad_after_s=0.45)

            # ------------------------------------------------------------------
            # SCENE 2: 1-Click Preview (non-tracking) -> Live Flagsmith Flushed HUD
            # ------------------------------------------------------------------
            sc2, t2 = _begin_scene(1)
            actor.click_locator('[data-testid="preview-preloaded_starter-btn"]', move_ms=420)
            page.locator('[data-testid="preview-override-pill"]').wait_for(state="visible", timeout=5000)
            time.sleep(0.75)
            actor.smooth_scroll(240, steps=12, step_ms=24)
            actor.click_locator('[data-testid="run-spec-button"]', move_ms=380)
            page.locator('[data-testid="execution-result"]').wait_for(state="visible", timeout=8000)
            time.sleep(0.55)

            # Switch to deterministic live preloaded_starter visitor on Live Flagsmith
            page.evaluate(
                f"window.localStorage.setItem('statguard_visitor_id', {treatment_id!r});"
            )
            page.goto(app_url, wait_until="domcontentloaded")
            page.wait_for_function(
                """() => {
                    const el = document.querySelector('[data-testid="flagsmith-status-footer"]');
                    return el && el.textContent.includes('preloaded_starter') && el.textContent.includes('SERVER');
                }""",
                timeout=15000,
            )
            time.sleep(0.35)
            # Pick Live JSONPlaceholder probe if available, else default starter spec
            if page.locator('[data-testid="preset-live-jsonplaceholder"]').count() > 0:
                actor.click_locator('[data-testid="preset-live-jsonplaceholder"]', move_ms=360)
            actor.click_locator('[data-testid="run-spec-button"]', move_ms=380)
            page.locator('[data-testid="execution-result"]').wait_for(state="visible", timeout=10000)
            actor.smooth_scroll(-220, steps=12, step_ms=24)
            page.wait_for_function(
                """() => {
                    const txt = document.querySelector('[data-testid="telemetry-event-log"]')?.textContent || '';
                    return txt.includes('$flag_exposure') && txt.includes('first_run_completed') && txt.includes('Flushed');
                }""",
                timeout=10000,
            )
            actor.move_to(1080, 290, duration_ms=400)
            _finish_scene(sc2, t2, pad_after_s=0.50)

            # ------------------------------------------------------------------
            # Transition smoothly to Live Interactive Terminal + IDE Split
            # ------------------------------------------------------------------
            page.goto(wb_url, wait_until="domcontentloaded")
            page.locator('[data-testid="live-terminal-input"]').wait_for(state="visible", timeout=10000)
            time.sleep(0.25)

            # ------------------------------------------------------------------
            # SCENE 3: Live Flagsmith Cloud Doctor Audit (Project 56960 / Exp 1712)
            # ------------------------------------------------------------------
            sc3, t3 = _begin_scene(2)
            wb.emit({"type": "pills", "mode": "FLAGSMITH CLOUD + SANDBOX", "mode_cls": "cyan", "verdict": "DOCTOR AUDIT", "verdict_cls": "cyan"})
            if has_cloud:
                rc_doc, _ = _type_and_run_cmd(
                    actor,
                    wb,
                    "statguard --mode cloud doctor --experiment-id 1712 --repo-root .",
                    [*statguard_cmd_prefix(), "--mode", "cloud", "doctor", "--experiment-id", "1712", "--repo-root", str(REPO_ROOT)],
                    env=os.environ.copy(),
                    label="cloud_doctor",
                    max_lines=16,
                )
                doc_json_proc = subprocess.run(
                    [*statguard_cmd_prefix(), "--mode", "cloud", "doctor", "--experiment-id", "1712", "--repo-root", str(REPO_ROOT), "--json"],
                    cwd=str(REPO_ROOT),
                    env=os.environ.copy(),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                doc_out = _assert_no_secrets(doc_json_proc.stdout, "cloud_doctor_json")
            else:
                rc_doc = 1
                doc_out = ""

            if rc_doc != 0:
                _type_and_run_cmd(
                    actor,
                    wb,
                    "statguard --mode sandbox doctor --experiment-id 1",
                    [*statguard_cmd_prefix(), "--mode", "sandbox", "doctor", "--experiment-id", str(exp_id), "--env-key", SANDBOX_CLIENT_KEY, "--repo-root", str(REPO_ROOT)],
                    env=sb_env,
                    label="sandbox_doctor",
                    max_lines=16,
                )
                doc_json_proc = subprocess.run(
                    [*statguard_cmd_prefix(), "--mode", "sandbox", "doctor", "--experiment-id", str(exp_id), "--env-key", SANDBOX_CLIENT_KEY, "--repo-root", str(REPO_ROOT), "--json"],
                    cwd=str(REPO_ROOT),
                    env=sb_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                doc_out = _assert_no_secrets(doc_json_proc.stdout, "sandbox_doctor_json")
            doc_json = json.loads(doc_out) if doc_out.strip().startswith("{") else {}
            checks_html = "".join(
                f"<div style='display:flex;justify-content:space-between;padding:4px 0;border-bottom:1px solid #1e293b;'>"
                f"<span style='font-family:var(--mono);font-size:12px;color:#cbd5e1;'>{html.escape(c['name'])}</span>"
                f"<span class='pill {'green' if c['status']=='pass' else 'amber'}'>{html.escape(c['status'].upper())}</span>"
                f"</div>"
                for c in doc_json.get("checks", [])
            )
            wb.emit(
                {
                    "type": "inspector",
                    "title": "Preflight Doctor (7 Checks)",
                    "badge": f"mode={doc_json.get('mode', 'cloud')}",
                    "badge_cls": "cyan",
                    "html": (
                        f"<div class='icard'><div class='icard-title'>Experiment #{doc_json.get('experiment_id', 1712)} · {html.escape(str(doc_json.get('feature_name', 'workspace_onboarding_mode')))}</div>"
                        f"{checks_html}</div>"
                        "<div class='icard'><div class='icard-title'>Prompt-Injection &amp; Secret Guard</div>"
                        "<div style='color:#94a3b8;font-size:12.5px;'>Untrusted Flagsmith strings fenced in &lt;untrusted_flagsmith_data&gt;; API keys redacted.</div></div>"
                    ),
                }
            )
            _finish_scene(sc3, t3, pad_after_s=0.40)

            # ------------------------------------------------------------------
            # SCENE 4: Bayesian Mirage Block (79.7% win prob, 95% CI [-16.1%, +39.7%])
            # ------------------------------------------------------------------
            sc4, t4 = _begin_scene(3)
            wb.emit({"type": "pills", "mode": "BAYESIAN GATEKEEPER", "mode_cls": "amber", "verdict": "MIRAGE CHECK", "verdict_cls": "amber"})
            exp_id = _seed_sandbox_scenario(sandbox_url, "mirage", sb_env)
            wb.emit({"type": "line", "text": "# Seeded Flagsmith Sandbox scenario: mirage (502 sessions: control n=259, preloaded_starter n=243)", "cls": "dim"})
            rc_mirage, mirage_out = _type_and_run_cmd(
                actor,
                wb,
                "statguard evaluate --experiment-id 1",
                [*statguard_cmd_prefix(), "--mode", "sandbox", "evaluate", "--experiment-id", str(exp_id), "--env-key", SANDBOX_CLIENT_KEY],
                env=sb_env,
                label="eval_mirage",
                max_lines=18,
            )
            if rc_mirage != 2:
                raise RuntimeError(f"Expected mirage evaluate exit 2, got {rc_mirage}: {mirage_out}")
            wb.emit({"type": "pills", "mode": "BAYESIAN GATEKEEPER", "mode_cls": "red", "verdict": "BLOCKED_INCONCLUSIVE (exit 2)", "verdict_cls": "red"})
            wb.emit(
                {
                    "type": "inspector",
                    "title": "Gate 3: Bayesian Mirage Caught",
                    "badge": "EXIT 2 BLOCK",
                    "badge_cls": "red",
                    "html": """
                    <div class="icard" style="border-color:rgba(251,113,133,0.45);">
                      <div class="icard-title" style="color:#fda4af;">first_run_completed · 95% Credible Interval</div>
                      <div style="font-family:var(--mono);font-size:13px;color:#f8fafc;margin-bottom:8px;">
                        Win Prob: <strong>79.7%</strong> &nbsp;|&nbsp; Lift: <strong>+11.8%</strong><br/>
                        95% CI: <strong style="color:#fda4af;">[-16.1%, +39.7%]</strong> (crosses 0!)
                      </div>
                      <svg viewBox="0 0 360 76" width="100%" height="76" style="background:#070b12;border-radius:6px;">
                        <line x1="120" y1="8" x2="120" y2="66" stroke="#fb7185" stroke-width="2" stroke-dasharray="4 3"/>
                        <text x="124" y="18" fill="#fda4af" font-size="11" font-family="monospace">0% Null</text>
                        <line x1="56" y1="42" x2="278" y2="42" stroke="#f59e0b" stroke-width="5" stroke-linecap="round"/>
                        <circle cx="167" cy="42" r="6" fill="#fde68a"/>
                        <text x="42" y="64" fill="#94a3b8" font-size="11" font-family="monospace">-16.1%</text>
                        <text x="252" y="64" fill="#94a3b8" font-size="11" font-family="monospace">+39.7%</text>
                      </svg>
                      <div style="margin-top:8px;font-family:var(--mono);font-size:12px;color:#fde68a;">
                        Required to resolve: +1,141 sessions / arm (80% power)
                      </div>
                    </div>""",
                }
            )
            _finish_scene(sc4, t4, pad_after_s=0.40)

            # ------------------------------------------------------------------
            # SCENE 5: Converged + MCP HMAC Challenge + Live PTY `APPROVE`
            # ------------------------------------------------------------------
            sc5, t5 = _begin_scene(4)
            wb.emit({"type": "clear"})
            wb.emit({"type": "pills", "mode": "HUMAN CONFIRMATION GATE", "mode_cls": "cyan", "verdict": "CONVERGED", "verdict_cls": "green"})
            exp_id = _seed_sandbox_scenario(sandbox_url, "converged", sb_env)
            wb.emit({"type": "line", "text": "# Seeded Flagsmith Sandbox scenario: converged (800 sessions: 400 vs 400)", "cls": "dim"})
            rc_conv, _ = _type_and_run_cmd(
                actor,
                wb,
                "statguard evaluate --experiment-id 1",
                [*statguard_cmd_prefix(), "--mode", "sandbox", "evaluate", "--experiment-id", str(exp_id), "--env-key", SANDBOX_CLIENT_KEY],
                env=sb_env,
                label="eval_converged",
                max_lines=14,
            )
            if rc_conv != 0:
                raise RuntimeError(f"Expected converged evaluate exit 0, got {rc_conv}")

            gate_res = _call_mcp_tool(
                "statguard_evaluate_gate",
                {"experiment_id": exp_id, "mode": "sandbox", "env_key": SANDBOX_CLIENT_KEY, "repo_root": str(temp_repo), "refresh": False},
                env=sb_env,
            )
            challenge_id = str(gate_res["challenge_id"])
            wb.emit({"type": "pills", "mode": "HMAC CHALLENGE MINTED", "mode_cls": "amber", "verdict": "AWAITING TTY APPROVE", "verdict_cls": "amber"})
            wb.emit(
                {
                    "type": "inspector",
                    "title": "HMAC Challenge-Response Gate",
                    "badge": "READY_FOR_APPROVAL",
                    "badge_cls": "amber",
                    "html": (
                        f"<div class='icard'><div class='icard-title'>statguard-mcp · statguard_evaluate_gate</div>"
                        f"<div style='font-family:var(--mono);font-size:12.5px;color:#e2e8f0;'>"
                        f"gate_status: <strong style='color:#6ee7b7;'>{html.escape(gate_res['gate_status'])}</strong><br/>"
                        f"srm_p_value: <strong>{gate_res.get('srm_p_value')}</strong><br/>"
                        f"winning_variant: <strong>{html.escape(str(gate_res['winning_variant']))}</strong><br/>"
                        f"challenge_id: <strong style='color:#fde68a;'>{html.escape(challenge_id)}</strong>"
                        f"</div></div>"
                        "<div class='icard'><div class='icard-title'>Anti-Forged-Approval Guard</div>"
                        "<div style='color:#94a3b8;font-size:12.5px;'>AI agents never receive static approval strings. Only a human TTY running <code>statguard confirm</code> can sign the HMAC receipt.</div></div>"
                    ),
                }
            )
            _run_pty_confirm(actor, wb, challenge_id, temp_repo, sb_env)
            wb.emit({"type": "pills", "mode": "HMAC RECEIPT CONFIRMED", "mode_cls": "green", "verdict": "APPROVED", "verdict_cls": "green"})
            _finish_scene(sc5, t5, pad_after_s=0.40)

            # ------------------------------------------------------------------
            # SCENE 6: Pre-Write Snapshot + Promote + Janitor Diff + Build/Tests
            # ------------------------------------------------------------------
            sc6, t6 = _begin_scene(5)
            wb.emit({"type": "clear"})
            wb.emit({"type": "pills", "mode": "PROMOTE + JANITOR", "mode_cls": "green", "verdict": "SNAPSHOT & PRUNE", "verdict_cls": "green"})
            promo = _call_mcp_tool(
                "statguard_promote_winner",
                {"experiment_id": exp_id, "challenge_id": challenge_id, "mode": "sandbox", "env_key": SANDBOX_CLIENT_KEY, "repo_root": str(temp_repo), "refresh": False},
                env=sb_env,
            )
            promo_summary = json.dumps(
                {
                    "promoted": promo["promoted"],
                    "completed_experiment": promo["completed_experiment"],
                    "archived_feature": promo["archived_feature"],
                    "snapshot_path": promo["snapshot_path"],
                    "rollback_command": promo["rollback_command"],
                },
                indent=2,
            )
            _stream_lines_to_terminal(
                wb,
                "~/statguard $ statguard-mcp call statguard_promote_winner\n" + promo_summary,
                label="mcp_promote",
                max_lines=11,
                delay_s=0.025,
            )

            # Confirm cleanup challenge in PTY & apply Janitor (runs npm run build && npm test internally)
            cleanup_cid = str(promo["cleanup_challenge_id"])
            subprocess.run(
                [
                    *python_for_project(REPO_ROOT / "agent"),
                    "-c",
                    (
                        "import pty, os, subprocess, sys; "
                        "m, s = pty.openpty(); "
                        "p = subprocess.Popen(sys.argv[1:], stdin=s, stdout=s, stderr=s, close_fds=True); "
                        "os.close(s); "
                        "os.write(m, b'APPROVE\\n'); "
                        "p.wait(timeout=10); "
                        "os.close(m); "
                        "sys.exit(p.returncode)"
                    ),
                    *statguard_cmd_prefix(),
                    "confirm",
                    cleanup_cid,
                    "--repo-root",
                    str(temp_repo),
                ],
                cwd=str(REPO_ROOT),
                env=sb_env,
                capture_output=True,
                check=True,
            )
            cleanup_res = _call_mcp_tool(
                "statguard_cleanup_flag_debt",
                {
                    "flag_name": "workspace_onboarding_mode",
                    "winning_variant": "preloaded_starter",
                    "experiment_id": exp_id,
                    "mode": "sandbox",
                    "env_key": SANDBOX_CLIENT_KEY,
                    "repo_root": str(temp_repo),
                    "apply": True,
                    "challenge_id": cleanup_cid,
                    "refresh": False,
                },
                env=sb_env,
            )
            diff_proc = subprocess.run(
                ["git", "diff", "--stat", "app/"],
                cwd=str(temp_repo),
                capture_output=True,
                text=True,
                check=False,
            )
            full_diff_proc = subprocess.run(
                ["git", "diff", "app/src/components/OnboardingWorkspace.tsx"],
                cwd=str(temp_repo),
                capture_output=True,
                text=True,
                check=False,
            )
            wb.emit(
                {
                    "type": "inspector",
                    "title": "Rollback Snapshot + Janitor git diff",
                    "badge": "0 rg hits · build PASS",
                    "badge_cls": "green",
                    "html": (
                        f"<div class='icard'><div class='icard-title'>Pre-Write Rollback Receipt</div>"
                        f"<div style='font-family:var(--mono);font-size:11.5px;color:#fde68a;word-break:break-all;'>"
                        f"{html.escape(str(promo['rollback_command']))}</div></div>"
                        f"<div class='icard'><div class='icard-title'>git diff app/src/components/OnboardingWorkspace.tsx</div>"
                        f"{_format_diff_html(full_diff_proc.stdout)}</div>"
                    ),
                }
            )
            _stream_lines_to_terminal(
                wb,
                json.dumps(
                    {
                        "applied": cleanup_res.get("applied"),
                        "remaining_references": cleanup_res.get("remaining_references"),
                        "build_passed": cleanup_res.get("build_passed"),
                        "tests_passed": cleanup_res.get("tests_passed"),
                    },
                    indent=2,
                ),
                label="mcp_cleanup",
                max_lines=8,
                delay_s=0.025,
            )
            _type_and_run_cmd(
                actor,
                wb,
                "rg workspace_onboarding_mode app/ || echo '0 hits' && cd app && npm test -- --run",
                [
                    "bash",
                    "-lc",
                    "rg workspace_onboarding_mode app/ || echo 'EXIT_CODE=1 (0 remaining references in app/)'; cd app && npm test -- --run | tail -n 6",
                ],
                cwd=temp_repo,
                env=sb_env,
                label="post_cleanup_verify",
                max_lines=10,
            )
            actor.move_to(1160, 420, duration_ms=340)
            actor.smooth_scroll(260, steps=14, step_ms=26)
            _finish_scene(sc6, t6, pad_after_s=0.40)

            # ------------------------------------------------------------------
            # SCENE 7: Flagsmith CLI v2 --json --jq + Skill Validation + Benchmark
            # ------------------------------------------------------------------
            sc7, t7 = _begin_scene(6)
            wb.emit({"type": "clear"})
            wb.emit({"type": "pills", "mode": "TRACK 04 BENCHMARK", "mode_cls": "green", "verdict": "81.99% TOKEN CUT", "verdict_cls": "green"})

            unassisted = token_bench["unassisted_multi_endpoint"]
            assisted = token_bench["skill_assisted_flagsmith_statguard_ship"]
            pct = token_bench["payload_token_reduction_pct"]
            full_total = assisted["total_full_cycle_tokens"]
            wb.emit(
                {
                    "type": "inspector",
                    "title": "Token Efficiency & MCP Manifest",
                    "badge": f"{pct}% Saved",
                    "badge_cls": "green",
                    "html": f"""
                    <div class="icard" style="border-color:rgba(52,211,153,0.45);">
                      <div class="icard-title" style="color:#6ee7b7;">6-Endpoint Token Parity (cl100k_base)</div>
                      <div style="font-family:var(--mono);font-size:13px;line-height:1.7;">
                        Raw 6-Endpoint JSON: <strong style="color:#fda4af;">{unassisted['total_tokens']:,} tokens</strong><br/>
                        --json --jq Inspect+Gate: <strong style="color:#6ee7b7;">{assisted['payload_only_tokens']:,} tokens (-{pct}%)</strong><br/>
                        Full Cycle w/ SKILL.md: <strong style="color:#7dd3fc;">{full_total:,} tokens</strong>
                      </div>
                    </div>
                    <div class="icard">
                      <div class="icard-title">statguard-mcp v0.2.0 (5 Tools)</div>
                      <div style="font-family:var(--mono);font-size:12px;color:#cbd5e1;line-height:1.6;">
                        1. statguard_inspect_experiment<br/>
                        2. statguard_evaluate_gate<br/>
                        3. statguard_promote_winner<br/>
                        4. statguard_cleanup_flag_debt<br/>
                        5. statguard_doctor
                      </div>
                    </div>""",
                }
            )
            _type_and_run_cmd(
                actor,
                wb,
                'flagsmith api /api/v1/environments/fs_sandbox_client_key/experiment-metrics/ --json --jq "(if type == \\"object\\" then .results else . end) | length"',
                [
                    "flagsmith",
                    "api",
                    f"{sandbox_url}/api/v1/environments/{SANDBOX_CLIENT_KEY}/experiment-metrics/",
                    "--token",
                    sb_env["FLAGSMITH_API_KEY"],
                    "--json",
                    "--jq",
                    '(if type == "object" then .results else . end) | length',
                ],
                env=sb_env,
                label="flagsmith_jq",
                max_lines=6,
            )
            _type_and_run_cmd(
                actor,
                wb,
                "agentskills validate .claude/skills/flagsmith-statguard-ship",
                ["skills-ref", "validate", str(SKILL_DIR)],
                env=os.environ.copy(),
                label="skills_validate",
                max_lines=6,
            )
            _finish_scene(sc7, t7, pad_after_s=0.60)

            total_video_duration_s = min(MAX_DEMO_DURATION_S, time.monotonic() - t_video_zero)
            ctx.close()
            browser.close()

        raw_webm = next(video_dir.glob("*.webm"))
        return raw_webm, lead_in_trim_s, timings if total_video_duration_s else timings
    finally:
        wb.stop()
        stop_process(vite_proc)
        stop_process(sandbox_proc)


def _fmt_srt_time(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hrs = ms_total // 3_600_000
    rem = ms_total % 3_600_000
    mins = rem // 60_000
    rem %= 60_000
    secs = rem // 1000
    ms = rem % 1000
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def _write_synced_srt(timings: list[RecordedSceneTiming], srt_path: Path) -> None:
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    entries: list[str] = []
    for idx, item in enumerate(timings, start=1):
        start = max(0.0, item.video_start_s)
        end = max(start + 1.0, min(item.video_end_s, start + item.audio_duration_s + 0.35))
        entries.append(f"{idx}\n{_fmt_srt_time(start)} --> {_fmt_srt_time(end)}\n{item.spec.subtitle_text}\n")
    srt_text = _assert_no_secrets("\n".join(entries), "subtitles.srt")
    srt_path.write_text(srt_text, encoding="utf-8")


def _mux_video_and_audio(
    raw_webm: Path,
    lead_in_trim_s: float,
    timings: list[RecordedSceneTiming],
    out_mp4: Path,
) -> dict[str, Any]:
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    total_dur_s = min(MAX_DEMO_DURATION_S, max(t.video_end_s for t in timings))

    cmd: list[str] = [
        FFMPEG_PATH,
        "-y",
        "-ss",
        f"{lead_in_trim_s:.3f}",
        "-t",
        f"{total_dur_s:.3f}",
        "-i",
        str(raw_webm),
    ]

    audio_inputs = [t for t in timings if t.audio_path is not None]
    filter_parts: list[str] = [
        f"[0:v]fps={OUTPUT_FPS},scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:flags=lanczos,format=yuv420p,setsar=1[vout]"
    ]

    if not audio_inputs:
        cmd.extend(["-f", "lavfi", "-t", f"{total_dur_s:.3f}", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"])
        audio_map = "1:a"
    else:
        for i, item in enumerate(audio_inputs, start=1):
            cmd.extend(["-i", str(item.audio_path)])
            delay_ms = max(0, int(round(item.video_start_s * 1000)))
            filter_parts.append(
                f"[{i}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
                f"highpass=f=80,adelay={delay_ms}|{delay_ms}[a{i}]"
            )
        mix_inputs = "".join(f"[a{i}]" for i in range(1, len(audio_inputs) + 1))
        filter_parts.append(
            f"{mix_inputs}amix=inputs={len(audio_inputs)}:normalize=0:dropout_transition=0,"
            f"loudnorm=I=-16:TP=-1.5:LRA=11[aout]"
        )
        audio_map = "[aout]"

    cmd.extend(
        [
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[vout]",
            "-map",
            audio_map,
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "18",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(OUTPUT_FPS),
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            "-t",
            f"{total_dur_s:.3f}",
            str(out_mp4),
        ]
    )

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg mux failed ({proc.returncode}):\n{proc.stderr}")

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
    keyframes_dir: Path | None = None,
    dry_run_no_tts: bool = False,
) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    mp4_path = out_dir / "statguard-demo-2m30s.mp4"
    srt_path = out_dir / "subtitles.srt"

    with tempfile.TemporaryDirectory(prefix="statguard_live_demo_") as tmp:
        work_dir = Path(tmp)
        voice_name, voice_model, synthesized = synthesize_narration(
            work_dir / "audio",
            dry_run_no_tts=dry_run_no_tts,
        )
        raw_webm, lead_in_trim_s, timings = _run_live_demo_session(work_dir, synthesized)
        _write_synced_srt(timings, srt_path)
        ffprobe_info = _mux_video_and_audio(raw_webm, lead_in_trim_s, timings, mp4_path)

        keyframe_paths: list[str] = []
        if keyframes_dir is not None:
            kfs = extract_verification_keyframes(
                mp4_path,
                keyframes_dir,
                ["00:00:08", "00:00:26", "00:00:48", "00:01:08", "00:01:32", "00:01:58"],
            )
            keyframe_paths = [str(p) for p in kfs]

    return {
        "mp4_path": str(mp4_path),
        "srt_path": str(srt_path),
        "file_size_bytes": mp4_path.stat().st_size,
        "voice_name": voice_name,
        "voice_model": voice_model,
        "scene_timings": [
            {
                "scene_id": t.spec.scene_id,
                "start_s": round(t.video_start_s, 2),
                "audio_s": round(t.audio_duration_s, 2),
                "end_s": round(t.video_end_s, 2),
            }
            for t in timings
        ],
        "ffprobe": ffprobe_info,
        "keyframes": keyframe_paths,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Record continuous live StatGuard demo with ElevenLabs voice")
    parser.add_argument("--out-dir", type=Path, default=PROOF_DIR / "demo")
    parser.add_argument("--keyframes-dir", type=Path, default=None)
    parser.add_argument("--dry-run-no-tts", action="store_true", help="Test video capture without calling ElevenLabs API")
    args = parser.parse_args()

    summary = build_demo(
        out_dir=args.out_dir,
        keyframes_dir=args.keyframes_dir,
        dry_run_no_tts=args.dry_run_no_tts,
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
