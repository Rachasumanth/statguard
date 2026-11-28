"""Unit tests for Dead-Code Janitor against fixture apps and a temporary copy of real `app/`."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from statguard_agent.janitor import (
    JanitorError,
    apply_dead_code_cleanup,
    plan_dead_code_cleanup,
    scan_dead_code,
    verify_plan_clears_references,
)

REAL_APP_DIR = Path(__file__).resolve().parents[2] / "app"


def _create_fixture_app(root: Path) -> Path:
    app_dir = root / "app"
    comp_dir = app_dir / "src" / "components"
    cfg_dir = app_dir / "src" / "config"
    comp_dir.mkdir(parents=True)
    cfg_dir.mkdir(parents=True)

    (cfg_dir / "flagsmithConfig.ts").write_text(
        "\n".join(
            [
                "// @statguard-flag-select-start: workspace_onboarding_mode",
                "// @statguard-flag-variant: active",
                "export const DEFAULT_FLAGS = { workspace_onboarding_mode: { enabled: true, value: 'blank_canvas' } };",
                "// @statguard-flag-variant-end",
                "// @statguard-flag-variant: preloaded_starter",
                "// export const DEFAULT_FLAGS = {};",
                "// @statguard-flag-variant-end",
                "// @statguard-flag-variant: blank_canvas",
                "// export const DEFAULT_FLAGS = {};",
                "// @statguard-flag-variant-end",
                "// @statguard-flag-select-end: workspace_onboarding_mode",
                "",
            ]
        ),
        encoding="utf-8",
    )

    (comp_dir / "OnboardingWorkspace.tsx").write_text(
        "\n".join(
            [
                "import React from 'react';",
                "// @statguard-flag-select-start: workspace_onboarding_mode",
                "// @statguard-flag-variant: active",
                "import { useExperiment } from '@flagsmith/flagsmith/react';",
                "import { BlankCanvasEditor } from './BlankCanvasEditor';",
                "import { PreloadedStarterEditor } from './PreloadedStarterEditor';",
                "// @statguard-flag-variant-end",
                "// @statguard-flag-variant: preloaded_starter",
                "// import { PreloadedStarterEditor } from './PreloadedStarterEditor';",
                "// @statguard-flag-variant-end",
                "// @statguard-flag-variant: blank_canvas",
                "// import { BlankCanvasEditor } from './BlankCanvasEditor';",
                "// @statguard-flag-variant-end",
                "// @statguard-flag-select-end: workspace_onboarding_mode",
                "",
                "export const OnboardingWorkspace = () => {",
                "  // @statguard-flag-select-start: workspace_onboarding_mode",
                "  // @statguard-flag-variant: active",
                "  const flag = useExperiment('workspace_onboarding_mode');",
                "  const mode = flag.value === 'preloaded_starter' ? 'preloaded_starter' : 'blank_canvas';",
                "  // @statguard-flag-variant-end",
                "  // @statguard-flag-variant: preloaded_starter",
                "  // const mode = 'preloaded_starter';",
                "  // @statguard-flag-variant-end",
                "  // @statguard-flag-variant: blank_canvas",
                "  // const mode = 'blank_canvas';",
                "  // @statguard-flag-variant-end",
                "  // @statguard-flag-select-end: workspace_onboarding_mode",
                "  return (",
                "    <main data-mode={mode}>",
                "      {/* @statguard-flag-select-start: workspace_onboarding_mode */}",
                "      {/* @statguard-flag-variant: active */}",
                "      {mode === 'preloaded_starter' ? <PreloadedStarterEditor /> : <BlankCanvasEditor />}",
                "      {/* @statguard-flag-variant-end */}",
                "      {/* @statguard-flag-variant: preloaded_starter */}",
                "      {/* <PreloadedStarterEditor /> */}",
                "      {/* @statguard-flag-variant-end */}",
                "      {/* @statguard-flag-variant: blank_canvas */}",
                "      {/* <BlankCanvasEditor /> */}",
                "      {/* @statguard-flag-variant-end */}",
                "      {/* @statguard-flag-select-end: workspace_onboarding_mode */}",
                "    </main>",
                "  );",
                "};",
                "",
            ]
        ),
        encoding="utf-8",
    )

    (comp_dir / "BlankCanvasEditor.tsx").write_text(
        "// @statguard-flag-only-for: blank_canvas\nexport const BlankCanvasEditor = () => <div>Blank</div>;\n",
        encoding="utf-8",
    )
    (comp_dir / "PreloadedStarterEditor.tsx").write_text(
        "// @statguard-flag-only-for: preloaded_starter\nexport const PreloadedStarterEditor = () => <div>Starter</div>;\n",
        encoding="utf-8",
    )
    (comp_dir / "Experiment.test.tsx").write_text(
        "// @statguard-flag-only-during-experiment: workspace_onboarding_mode\ntest('flag', () => {});\n",
        encoding="utf-8",
    )
    return app_dir


def test_scan_and_clean_preloaded_starter_winner(tmp_path: Path) -> None:
    app_dir = _create_fixture_app(tmp_path)

    scan_before = scan_dead_code("workspace_onboarding_mode", app_dir)
    assert scan_before.marker_blocks == 4
    assert scan_before.total_hits > 0
    assert len(scan_before.only_for_files) == 2
    assert len(scan_before.experiment_test_files) == 1

    plan = plan_dead_code_cleanup(
        app_dir,
        "workspace_onboarding_mode",
        "preloaded_starter",
        known_variants={"blank_canvas", "preloaded_starter", "control"},
    )
    verify_plan_clears_references(plan)

    assert "src/components/BlankCanvasEditor.tsx" in plan.deleted_files
    assert "src/components/Experiment.test.tsx" in plan.deleted_files
    assert "src/components/PreloadedStarterEditor.tsx" in plan.modified_files
    assert "src/components/OnboardingWorkspace.tsx" in plan.modified_files
    assert "src/config/flagsmithConfig.ts" in plan.modified_files
    assert "--- a/app/src/components/OnboardingWorkspace.tsx" in plan.diff_preview

    remaining = apply_dead_code_cleanup(plan)
    assert remaining == 0

    assert not (app_dir / "src/components/BlankCanvasEditor.tsx").exists()
    assert not (app_dir / "src/components/Experiment.test.tsx").exists()

    starter_text = (app_dir / "src/components/PreloadedStarterEditor.tsx").read_text(encoding="utf-8")
    assert "@statguard-flag-only-for" not in starter_text
    assert "PreloadedStarterEditor" in starter_text

    ws_text = (app_dir / "src/components/OnboardingWorkspace.tsx").read_text(encoding="utf-8")
    assert "workspace_onboarding_mode" not in ws_text
    assert "BlankCanvasEditor" not in ws_text
    assert "const mode = 'preloaded_starter';" in ws_text
    assert "      <PreloadedStarterEditor />" in ws_text

    scan_after = scan_dead_code("workspace_onboarding_mode", app_dir)
    assert scan_after.total_hits == 0
    assert scan_after.marker_blocks == 0


def test_clean_blank_canvas_winner_also_works(tmp_path: Path) -> None:
    app_dir = _create_fixture_app(tmp_path)
    plan = plan_dead_code_cleanup(
        app_dir,
        "workspace_onboarding_mode",
        "blank_canvas",
        known_variants={"blank_canvas", "preloaded_starter"},
    )
    apply_dead_code_cleanup(plan)

    assert not (app_dir / "src/components/PreloadedStarterEditor.tsx").exists()
    assert (app_dir / "src/components/BlankCanvasEditor.tsx").exists()
    ws_text = (app_dir / "src/components/OnboardingWorkspace.tsx").read_text(encoding="utf-8")
    assert "const mode = 'blank_canvas';" in ws_text
    assert "      <BlankCanvasEditor />" in ws_text


def test_unmarked_reference_raises_janitor_error(tmp_path: Path) -> None:
    app_dir = _create_fixture_app(tmp_path)
    (app_dir / "src/stray.ts").write_text(
        "export const stale = 'workspace_onboarding_mode';\n",
        encoding="utf-8",
    )
    plan = plan_dead_code_cleanup(app_dir, "workspace_onboarding_mode", "preloaded_starter")
    with pytest.raises(JanitorError, match="remaining|would leave"):
        verify_plan_clears_references(plan)
    with pytest.raises(JanitorError, match="remaining"):
        apply_dead_code_cleanup(plan)


def test_unclosed_marker_block_raises_janitor_error(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    (app_dir / "src").mkdir(parents=True)
    (app_dir / "src/Broken.tsx").write_text(
        "// @statguard-flag-select-start: workspace_onboarding_mode\n// @statguard-flag-variant: active\n",
        encoding="utf-8",
    )
    with pytest.raises(JanitorError, match="Unclosed"):
        plan_dead_code_cleanup(app_dir, "workspace_onboarding_mode", "preloaded_starter")


def test_real_app_temp_copy_cleanup_if_available(tmp_path: Path) -> None:
    """Safely test Janitor against an isolated temporary copy of `app/` (never mutating real `app/`)."""
    if not (REAL_APP_DIR / "src/components/OnboardingWorkspace.tsx").is_file():
        pytest.skip("app/src/components/OnboardingWorkspace.tsx not present yet")

    temp_app = tmp_path / "app"
    shutil.copytree(
        REAL_APP_DIR,
        temp_app,
        ignore=shutil.ignore_patterns("node_modules", "dist", ".vite"),
    )
    plan = plan_dead_code_cleanup(
        temp_app,
        "workspace_onboarding_mode",
        "preloaded_starter",
        known_variants={"blank_canvas", "preloaded_starter", "control"},
    )
    verify_plan_clears_references(plan)
    assert apply_dead_code_cleanup(plan) == 0
    assert scan_dead_code("workspace_onboarding_mode", temp_app).total_hits == 0
