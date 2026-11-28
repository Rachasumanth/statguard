import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Terminal } from 'lucide-react';
import { rotateVisitorId } from '../utils/visitorId';
import type { FailureReason } from './editorTypes';
import { StatusFooter } from './StatusFooter';

// @statguard-flag-select-start: workspace_onboarding_mode
// @statguard-flag-variant: active
import { FlagSource } from '@flagsmith/flagsmith';
import { useExperiment, useFlagsmith, useFlagsmithLoading } from '@flagsmith/flagsmith/react';
import { BlankCanvasEditor } from './BlankCanvasEditor';
import { PreloadedStarterEditor } from './PreloadedStarterEditor';
// @statguard-flag-variant-end
// @statguard-flag-variant: preloaded_starter
// import { useFlagsmith } from '@flagsmith/flagsmith/react';
// import { PreloadedStarterEditor } from './PreloadedStarterEditor';
// @statguard-flag-variant-end
// @statguard-flag-variant: blank_canvas
// import { useFlagsmith } from '@flagsmith/flagsmith/react';
// import { BlankCanvasEditor } from './BlankCanvasEditor';
// @statguard-flag-variant-end
// @statguard-flag-select-end: workspace_onboarding_mode

export interface OnboardingWorkspaceProps {
  visitorId: string;
  onVisitorIdChange: (nextVisitorId: string) => void;
}

export const OnboardingWorkspace: React.FC<OnboardingWorkspaceProps> = ({
  visitorId,
  onVisitorIdChange,
}) => {
  const flagsmith = useFlagsmith();
  const [runCount, setRunCount] = useState<number>(0);
  const [firstRunTracked, setFirstRunTracked] = useState<boolean>(false);
  const [sessionEpoch, setSessionEpoch] = useState<number>(0);
  const [lastEvent, setLastEvent] = useState<string | null>(null);
  const firstRunTrackedRef = useRef<boolean>(false);

  // @statguard-flag-select-start: workspace_onboarding_mode
  // @statguard-flag-variant: active
  const experimentFlag = useExperiment('workspace_onboarding_mode');
  const loadingState = useFlagsmithLoading();
  const resolvedValue =
    experimentFlag?.value === 'preloaded_starter' ? 'preloaded_starter' : 'blank_canvas';
  const resolvedSource =
    loadingState?.source && loadingState.source !== FlagSource.NONE
      ? String(loadingState.source)
      : String(FlagSource.DEFAULT_FLAGS);
  const resolvedVariant =
    experimentFlag?.variant ??
    (resolvedSource === String(FlagSource.DEFAULT_FLAGS)
      ? 'fallback'
      : resolvedValue === 'preloaded_starter'
        ? 'preloaded_starter'
        : 'control');
  const flagName: string | null = 'workspace_onboarding_mode';

  useEffect(() => {
    if (experimentFlag?.experiment?.inExperiment && resolvedSource === String(FlagSource.SERVER)) {
      void flagsmith.flushEvents();
    }
  }, [
    flagsmith,
    experimentFlag?.experiment?.inExperiment,
    experimentFlag?.variant,
    resolvedSource,
    visitorId,
  ]);
  // @statguard-flag-variant-end
  // @statguard-flag-variant: preloaded_starter
  // const resolvedValue = 'preloaded_starter' as const;
  // const resolvedSource = 'SHIPPED_DEFAULT';
  // const resolvedVariant = 'preloaded_starter';
  // const flagName: string | null = null;
  // @statguard-flag-variant-end
  // @statguard-flag-variant: blank_canvas
  // const resolvedValue = 'blank_canvas' as const;
  // const resolvedSource = 'SHIPPED_DEFAULT';
  // const resolvedVariant = 'control';
  // const flagName: string | null = null;
  // @statguard-flag-variant-end
  // @statguard-flag-select-end: workspace_onboarding_mode

  useEffect(() => {
    const flushOnLeave = () => {
      void flagsmith.flushEvents();
    };
    window.addEventListener('beforeunload', flushOnLeave);
    window.addEventListener('pagehide', flushOnLeave);
    return () => {
      window.removeEventListener('beforeunload', flushOnLeave);
      window.removeEventListener('pagehide', flushOnLeave);
    };
  }, [flagsmith]);

  const handleValidRun = useCallback(
    (specName: string) => {
      setRunCount((prev) => prev + 1);
      if (firstRunTrackedRef.current) {
        return;
      }
      firstRunTrackedRef.current = true;
      setFirstRunTracked(true);
      setLastEvent('first_run_completed');
      flagsmith.trackEvent('first_run_completed', {
        identifier: visitorId,
        metadata: {
          mode: resolvedValue,
          spec_name: specName,
        },
      });
      void flagsmith.flushEvents();
    },
    [flagsmith, resolvedValue, visitorId],
  );

  const handleResetOrError = useCallback(
    (reason: FailureReason) => {
      setLastEvent(`session_reset_or_error (${reason})`);
      flagsmith.trackEvent('session_reset_or_error', {
        identifier: visitorId,
        metadata: {
          mode: resolvedValue,
          reason,
        },
      });
      void flagsmith.flushEvents();
    },
    [flagsmith, resolvedValue, visitorId],
  );

  const handleNewVisitorId = useCallback(async () => {
    const nextVisitorId = rotateVisitorId();
    firstRunTrackedRef.current = false;
    setFirstRunTracked(false);
    setRunCount(0);
    setLastEvent(null);
    setSessionEpoch((prev) => prev + 1);
    onVisitorIdChange(nextVisitorId);
    try {
      await flagsmith.identify(nextVisitorId);
    } catch {
      // Unreachable Flagsmith retains safe defaultFlags fallback
    }
  }, [flagsmith, onVisitorIdChange]);

  // @statguard-flag-select-start: workspace_onboarding_mode
  // @statguard-flag-variant: active
  const activeEditor =
    resolvedValue === 'preloaded_starter' ? (
      <PreloadedStarterEditor
        key={sessionEpoch}
        onValidRun={handleValidRun}
        onResetOrError={handleResetOrError}
        runCount={runCount}
        firstRunTracked={firstRunTracked}
      />
    ) : (
      <BlankCanvasEditor
        key={sessionEpoch}
        onValidRun={handleValidRun}
        onResetOrError={handleResetOrError}
        runCount={runCount}
        firstRunTracked={firstRunTracked}
      />
    );
  // @statguard-flag-variant-end
  // @statguard-flag-variant: preloaded_starter
  // const activeEditor = (
  //   <PreloadedStarterEditor
  //     key={sessionEpoch}
  //     onValidRun={handleValidRun}
  //     onResetOrError={handleResetOrError}
  //     runCount={runCount}
  //     firstRunTracked={firstRunTracked}
  //   />
  // );
  // @statguard-flag-variant-end
  // @statguard-flag-variant: blank_canvas
  // const activeEditor = (
  //   <BlankCanvasEditor
  //     key={sessionEpoch}
  //     onValidRun={handleValidRun}
  //     onResetOrError={handleResetOrError}
  //     runCount={runCount}
  //     firstRunTracked={firstRunTracked}
  //   />
  // );
  // @statguard-flag-variant-end
  // @statguard-flag-select-end: workspace_onboarding_mode

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="topbar-inner">
          <div className="brand">
            <div className="brand-mark">
              <Terminal size={18} />
            </div>
            <div>
              <h1 className="brand-title">Workspace Sandbox</h1>
              <p className="brand-subtitle">Developer Prompt &amp; API Spec Playground</p>
            </div>
          </div>

          <div className="topbar-telemetry">
            <span className="telemetry-pill" data-testid="header-mode-pill">
              Mode: <strong>{resolvedValue}</strong>
            </span>
            <span
              className={`telemetry-pill ${firstRunTracked ? 'ok' : ''}`}
              data-testid="header-run-pill"
            >
              {firstRunTracked ? 'First Run Completed' : 'Ready for First Run'}
            </span>
          </div>
        </div>
      </header>

      <main style={{ flex: 1, display: 'flex', flexDirection: 'column' }}>
        {activeEditor}
      </main>

      <StatusFooter
        flagName={flagName}
        value={resolvedValue}
        variant={resolvedVariant}
        source={resolvedSource}
        visitorId={visitorId}
        lastEvent={lastEvent}
        onNewVisitorId={handleNewVisitorId}
      />
    </div>
  );
};
