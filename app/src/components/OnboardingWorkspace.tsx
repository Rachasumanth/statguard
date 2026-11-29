import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Terminal } from 'lucide-react';
import { getFlagsmithConnectionLabel, getFlagsmithRuntimeInfo } from '../config/flagsmithConfig';
import type { TelemetryEventEntry } from '../utils/telemetry';
import { rotateVisitorId } from '../utils/visitorId';
import type { FailureReason } from './editorTypes';
import { StatusFooter } from './StatusFooter';
import { TelemetryHUD } from './TelemetryHUD';

// @statguard-flag-select-start: workspace_onboarding_mode
// @statguard-flag-variant: active
import { FlagSource } from '@flagsmith/flagsmith';
import {
  useExperiment,
  useFlags,
  useFlagsmith,
  useFlagsmithLoading,
} from '@flagsmith/flagsmith/react';
import { EXPERIMENT_FLAG_NAME } from '../config/flagsmithConfig';
import { BlankCanvasEditor } from './BlankCanvasEditor';
import { PreloadedStarterEditor } from './PreloadedStarterEditor';
// @statguard-flag-variant-end
// @statguard-flag-variant: preloaded_starter
// import { FlagSource } from '@flagsmith/flagsmith';
// import { useFlagsmith, useFlagsmithLoading } from '@flagsmith/flagsmith/react';
// import { PreloadedStarterEditor } from './PreloadedStarterEditor';
// @statguard-flag-variant-end
// @statguard-flag-variant: blank_canvas
// import { FlagSource } from '@flagsmith/flagsmith';
// import { useFlagsmith, useFlagsmithLoading } from '@flagsmith/flagsmith/react';
// import { BlankCanvasEditor } from './BlankCanvasEditor';
// @statguard-flag-variant-end
// @statguard-flag-select-end: workspace_onboarding_mode

// @statguard-flag-select-start: workspace_onboarding_mode
// @statguard-flag-variant: active
type OnboardingVariant = 'blank_canvas' | 'preloaded_starter';
const AVAILABLE_VARIANTS: readonly OnboardingVariant[] = ['blank_canvas', 'preloaded_starter'];

function parsePreviewVariantFromUrl(): OnboardingVariant | null {
  if (typeof window === 'undefined') {
    return null;
  }
  const raw = new URLSearchParams(window.location.search).get('variant')?.trim();
  if (raw === 'preloaded_starter') return 'preloaded_starter';
  if (raw === 'blank_canvas' || raw === 'control') return 'blank_canvas';
  return null;
}

/**
 * Track 01 Wiring Check #2 — Balanced Exposures Across Both Variations:
 * Bridges Flagsmith's `useExperiment()` hook (which records `$flag_exposure` only when
 * `FlagSource.SERVER` confirms active enrollment) with an immediate `flushEvents()` once
 * `identify()` settles for `visitorId`, even across consecutive same-variant rotations.
 */
const ActiveExperimentExposure: React.FC<{
  flagName: string;
  source: string;
  visitorId: string;
}> = ({ flagName, source, visitorId }) => {
  const flagsmith = useFlagsmith();
  const experimentFlag = useExperiment(flagName);
  const loadingState = useFlagsmithLoading();
  const sdkIdentity = flagsmith.getContext()?.identity?.identifier ?? null;

  useEffect(() => {
    if (
      !loadingState?.isFetching &&
      experimentFlag?.experiment?.inExperiment &&
      source === String(FlagSource.SERVER) &&
      sdkIdentity === visitorId
    ) {
      void flagsmith.flushEvents();
    }
  }, [
    flagsmith,
    experimentFlag?.experiment?.inExperiment,
    experimentFlag?.variant,
    experimentFlag?.value,
    source,
    visitorId,
    sdkIdentity,
    loadingState?.isFetching,
  ]);

  return null;
};
// @statguard-flag-variant-end
// @statguard-flag-variant: preloaded_starter
// @statguard-flag-variant-end
// @statguard-flag-variant: blank_canvas
// @statguard-flag-variant-end
// @statguard-flag-select-end: workspace_onboarding_mode

export interface OnboardingWorkspaceProps {
  visitorId: string;
  onVisitorIdChange: (nextVisitorId: string) => void;
  telemetryEvents?: TelemetryEventEntry[];
  onRecordTelemetryEvent?: (entry: Omit<TelemetryEventEntry, 'id' | 'timestamp'>) => void;
}

export const OnboardingWorkspace: React.FC<OnboardingWorkspaceProps> = ({
  visitorId,
  onVisitorIdChange,
  telemetryEvents = [],
  onRecordTelemetryEvent,
}) => {
  const flagsmith = useFlagsmith();
  const [runCount, setRunCount] = useState<number>(0);
  const [firstRunTracked, setFirstRunTracked] = useState<boolean>(false);
  const [sessionEpoch, setSessionEpoch] = useState<number>(0);
  const [lastEvent, setLastEvent] = useState<string | null>(null);
  const firstRunTrackedRef = useRef<boolean>(false);
  const lastFailureKeyRef = useRef<string | null>(null);
  const isMountedRef = useRef<boolean>(true);
  const latestVisitorIdRef = useRef<string>(visitorId);
  const identifyInFlightRef = useRef<boolean>(false);

  useEffect(() => {
    latestVisitorIdRef.current = visitorId;
  }, [visitorId]);

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  // @statguard-flag-select-start: workspace_onboarding_mode
  // @statguard-flag-variant: active
  const [previewVariant, setPreviewVariant] = useState<OnboardingVariant | null>(() =>
    parsePreviewVariantFromUrl(),
  );
  const activeFlagKey = EXPERIMENT_FLAG_NAME ?? '';
  const watchedFlags = useMemo(() => [activeFlagKey] as const, [activeFlagKey]);
  const flags = useFlags(watchedFlags);
  const experimentFlag = flags[activeFlagKey];
  const loadingState = useFlagsmithLoading();

  const flagAssignedValue: OnboardingVariant =
    experimentFlag?.value === 'preloaded_starter' ? 'preloaded_starter' : 'blank_canvas';
  const resolvedSource =
    loadingState?.source && loadingState.source !== FlagSource.NONE
      ? String(loadingState.source)
      : String(FlagSource.DEFAULT_FLAGS);
  const resolvedVariant =
    experimentFlag?.variant ??
    (resolvedSource === String(FlagSource.DEFAULT_FLAGS)
      ? 'fallback'
      : flagAssignedValue === 'preloaded_starter'
        ? 'preloaded_starter'
        : 'control');

  const resolvedValue: OnboardingVariant = previewVariant ?? flagAssignedValue;
  const flagName: string | null = EXPERIMENT_FLAG_NAME;
  const isPreviewOverride = previewVariant !== null;
  const availableVariantsForHud: readonly string[] | undefined = AVAILABLE_VARIANTS;

  const handleSelectPreview = useCallback((next: string | null) => {
    const normalized: OnboardingVariant | null =
      next === 'preloaded_starter'
        ? 'preloaded_starter'
        : next === 'blank_canvas' || next === 'control'
          ? 'blank_canvas'
          : null;
    setPreviewVariant(normalized);
    firstRunTrackedRef.current = false;
    lastFailureKeyRef.current = null;
    setFirstRunTracked(false);
    setRunCount(0);
    setLastEvent(null);
    setSessionEpoch((prev) => prev + 1);

    if (typeof window !== 'undefined') {
      try {
        const url = new URL(window.location.href);
        if (normalized) {
          url.searchParams.set('variant', normalized);
        } else {
          url.searchParams.delete('variant');
        }
        window.history.replaceState({}, '', url.toString());
      } catch {
        // Ignore history mutation errors in restricted contexts
      }
    }
  }, []);

  // Keep `?variant=` judge preview synchronized across browser Back/Forward navigation.
  useEffect(() => {
    if (typeof window === 'undefined') {
      return;
    }
    const syncPreviewFromUrl = () => {
      setPreviewVariant(parsePreviewVariantFromUrl());
      firstRunTrackedRef.current = false;
      lastFailureKeyRef.current = null;
      setFirstRunTracked(false);
      setRunCount(0);
      setLastEvent(null);
      setSessionEpoch((prev) => prev + 1);
    };
    window.addEventListener('popstate', syncPreviewFromUrl);
    return () => {
      window.removeEventListener('popstate', syncPreviewFromUrl);
    };
  }, []);
  // @statguard-flag-variant-end
  // @statguard-flag-variant: preloaded_starter
  // const loadingState = useFlagsmithLoading();
  // const resolvedValue = 'preloaded_starter' as const;
  // const resolvedSource =
  //   loadingState?.source && loadingState.source !== FlagSource.NONE
  //     ? String(loadingState.source)
  //     : 'SHIPPED_DEFAULT';
  // const resolvedVariant = 'preloaded_starter';
  // const flagName: string | null = null;
  // const previewVariant: string | null = null;
  // const isPreviewOverride = false;
  // const availableVariantsForHud: readonly string[] | undefined = undefined;
  // const handleSelectPreview: ((next: string | null) => void) | undefined = undefined;
  // @statguard-flag-variant-end
  // @statguard-flag-variant: blank_canvas
  // const loadingState = useFlagsmithLoading();
  // const resolvedValue = 'blank_canvas' as const;
  // const resolvedSource =
  //   loadingState?.source && loadingState.source !== FlagSource.NONE
  //     ? String(loadingState.source)
  //     : 'SHIPPED_DEFAULT';
  // const resolvedVariant = 'control';
  // const flagName: string | null = null;
  // const previewVariant: string | null = null;
  // const isPreviewOverride = false;
  // const availableVariantsForHud: readonly string[] | undefined = undefined;
  // const handleSelectPreview: ((next: string | null) => void) | undefined = undefined;
  // @statguard-flag-variant-end
  // @statguard-flag-select-end: workspace_onboarding_mode

  const runtimeInfo = useMemo(() => getFlagsmithRuntimeInfo(), []);
  const connectionLabel = useMemo(
    () => getFlagsmithConnectionLabel(resolvedSource, runtimeInfo),
    [resolvedSource, runtimeInfo],
  );

  // Guarantee Flagsmith event buffer flush on tab switch, page hide, or unload.
  useEffect(() => {
    const flushOnLeave = () => {
      void flagsmith.flushEvents();
    };
    const flushOnHidden = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
        void flagsmith.flushEvents();
      }
    };
    window.addEventListener('beforeunload', flushOnLeave);
    window.addEventListener('pagehide', flushOnLeave);
    document.addEventListener('visibilitychange', flushOnHidden);
    return () => {
      window.removeEventListener('beforeunload', flushOnLeave);
      window.removeEventListener('pagehide', flushOnLeave);
      document.removeEventListener('visibilitychange', flushOnHidden);
    };
  }, [flagsmith]);

  // Track 01 Wiring Check #3 — Fire conversion once per visitor session under the
  // exact `visitorId`, flushing immediately; suppress completely during `?variant=` preview.
  const handleValidRun = useCallback(
    (specName: string, executionDetail?: string) => {
      lastFailureKeyRef.current = null;
      setRunCount((prev) => prev + 1);
      if (firstRunTrackedRef.current) {
        return;
      }
      firstRunTrackedRef.current = true;
      setFirstRunTracked(true);

      if (isPreviewOverride) {
        setLastEvent('preview_only (first_run_completed suppressed)');
        onRecordTelemetryEvent?.({
          event: 'first_run_completed',
          identifier: visitorId,
          value: resolvedValue,
          metadata: {
            mode: resolvedValue,
            spec_name: specName,
            ...(executionDetail ? { runner: executionDetail } : {}),
            preview_override: true,
          },
          status: 'Preview Only',
          source: 'preview',
          note: 'Preview override active — not sent to Flagsmith',
        });
        return;
      }

      setLastEvent('first_run_completed');
      const metadata: Record<string, unknown> = {
        mode: resolvedValue,
        spec_name: specName,
        ...(executionDetail ? { runner: executionDetail } : {}),
      };
      onRecordTelemetryEvent?.({
        event: 'first_run_completed',
        identifier: visitorId,
        value: resolvedValue,
        metadata,
        status: 'Pending',
        source: 'app',
      });
      flagsmith.trackEvent('first_run_completed', {
        identifier: visitorId,
        metadata,
      });
      void flagsmith.flushEvents();
    },
    [flagsmith, isPreviewOverride, onRecordTelemetryEvent, resolvedValue, visitorId],
  );

  // Track 01 Guardrail Metric — Emit `session_reset_or_error` on reset or new failure signature.
  const handleResetOrError = useCallback(
    (reason: FailureReason, signature?: string) => {
      const dedupeKey = signature ?? `${reason}:default`;
      if (reason !== 'workspace_reset' && lastFailureKeyRef.current === dedupeKey) {
        return;
      }
      lastFailureKeyRef.current = dedupeKey;

      if (isPreviewOverride) {
        setLastEvent(`preview_only (${reason} suppressed)`);
        onRecordTelemetryEvent?.({
          event: 'session_reset_or_error',
          identifier: visitorId,
          value: resolvedValue,
          metadata: {
            mode: resolvedValue,
            reason,
            preview_override: true,
          },
          status: 'Preview Only',
          source: 'preview',
          note: 'Preview override active — not sent to Flagsmith',
        });
        return;
      }

      setLastEvent(`session_reset_or_error (${reason})`);
      const metadata: Record<string, unknown> = {
        mode: resolvedValue,
        reason,
      };
      onRecordTelemetryEvent?.({
        event: 'session_reset_or_error',
        identifier: visitorId,
        value: resolvedValue,
        metadata,
        status: 'Pending',
        source: 'app',
      });
      flagsmith.trackEvent('session_reset_or_error', {
        identifier: visitorId,
        metadata,
      });
      void flagsmith.flushEvents();
    },
    [flagsmith, isPreviewOverride, onRecordTelemetryEvent, resolvedValue, visitorId],
  );

  // Coalesce rapid Visitor ID rotations so out-of-order `identify()` responses never
  // overwrite Flagsmith SDK state with an older visitor's flags.
  const handleNewVisitorId = useCallback(async () => {
    const nextVisitorId = rotateVisitorId();
    latestVisitorIdRef.current = nextVisitorId;
    firstRunTrackedRef.current = false;
    lastFailureKeyRef.current = null;
    setFirstRunTracked(false);
    setRunCount(0);
    setLastEvent(null);
    setSessionEpoch((prev) => prev + 1);
    onVisitorIdChange(nextVisitorId);
    void flagsmith.flushEvents();

    if (identifyInFlightRef.current) {
      return;
    }
    identifyInFlightRef.current = true;
    try {
      while (isMountedRef.current) {
        const targetVisitorId = latestVisitorIdRef.current;
        try {
          await flagsmith.identify(targetVisitorId);
        } catch {
          // Unreachable Flagsmith retains safe defaultFlags fallback
        }
        if (latestVisitorIdRef.current === targetVisitorId) {
          break;
        }
      }
    } finally {
      identifyInFlightRef.current = false;
    }
  }, [flagsmith, onVisitorIdChange]);

  // @statguard-flag-select-start: workspace_onboarding_mode
  // @statguard-flag-variant: active
  const exposureBridge =
    !isPreviewOverride && flagName ? (
      <ActiveExperimentExposure flagName={flagName} source={resolvedSource} visitorId={visitorId} />
    ) : null;

  const activeEditor =
    resolvedValue === 'preloaded_starter' ? (
      <PreloadedStarterEditor
        key={`${sessionEpoch}:${resolvedValue}`}
        onValidRun={handleValidRun}
        onResetOrError={handleResetOrError}
        runCount={runCount}
        firstRunTracked={firstRunTracked}
      />
    ) : (
      <BlankCanvasEditor
        key={`${sessionEpoch}:${resolvedValue}`}
        onValidRun={handleValidRun}
        onResetOrError={handleResetOrError}
        runCount={runCount}
        firstRunTracked={firstRunTracked}
      />
    );
  // @statguard-flag-variant-end
  // @statguard-flag-variant: preloaded_starter
  // const exposureBridge = null;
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
  // const exposureBridge = null;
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
      {exposureBridge}
      <header className="topbar">
        <div className="topbar-inner">
          <div className="brand">
            <div className="brand-mark">
              <Terminal size={18} />
            </div>
            <div>
              <h1 className="brand-title">StatGuard — API Contract Bench</h1>
              <p className="brand-subtitle">
                Live API Contract Bench · Powered by Flagsmith Experimentation
              </p>
            </div>
          </div>

          <div className="topbar-telemetry">
            <span className="telemetry-pill" data-testid="header-mode-pill">
              Mode: <strong>{resolvedValue}</strong>
            </span>
            {isPreviewOverride && (
              <span className="telemetry-pill preview" data-testid="header-preview-pill">
                PREVIEW OVERRIDE (non-tracking)
              </span>
            )}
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
        <div className="hud-container">
          <TelemetryHUD
            connectionLabel={connectionLabel}
            apiUrl={runtimeInfo.apiUrl}
            flagName={flagName}
            value={resolvedValue}
            variant={isPreviewOverride ? `preview:${resolvedValue}` : resolvedVariant}
            source={resolvedSource}
            visitorId={visitorId}
            events={telemetryEvents}
            onNewVisitorId={() => void handleNewVisitorId()}
            availableVariants={availableVariantsForHud}
            previewVariant={previewVariant}
            onSelectPreview={handleSelectPreview}
          />
        </div>
        {activeEditor}
      </main>

      <StatusFooter
        flagName={flagName}
        value={resolvedValue}
        variant={isPreviewOverride ? `preview:${resolvedValue}` : resolvedVariant}
        source={resolvedSource}
        visitorId={visitorId}
        lastEvent={lastEvent}
        onNewVisitorId={() => void handleNewVisitorId()}
        connectionLabel={connectionLabel}
        isPreviewOverride={isPreviewOverride}
      />
    </div>
  );
};
