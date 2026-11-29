/**
 * Flagsmith SDK runtime & multivariate experiment configuration.
 *
 * Track 01 Wiring Check #4 — Flag Initialized as Multivariate From the Start:
 * `EXPERIMENT_FLAG_NAME` and `DEFAULT_FLAGS` stay wrapped inside `@statguard-flag-select`
 * markers so `janitor.py` deterministically retires the flag to either winning
 * variant (`preloaded_starter` or `blank_canvas`) with zero remaining flag references.
 */
import type { IInitConfig } from '@flagsmith/flagsmith/types';

const DEFAULT_CLOUD_API_URL = 'https://edge.api.flagsmith.com/api/v1/';
const DEFAULT_CLOUD_EVENTS_URL = 'https://events.api.flagsmith.com/';

// @statguard-flag-select-start: workspace_onboarding_mode
// @statguard-flag-variant: active
const ACTIVE_FLAG_NAME: string =
  import.meta.env.VITE_FLAGSMITH_FLAG_NAME?.trim() || 'workspace_onboarding_mode';

export const EXPERIMENT_FLAG_NAME: string | null = ACTIVE_FLAG_NAME;

// Safe offline fallback so Flagsmith outages never break onboarding or pollute exposures.
export const DEFAULT_FLAGS: IInitConfig['defaultFlags'] = {
  [ACTIVE_FLAG_NAME]: { enabled: true, value: 'blank_canvas' },
};
// @statguard-flag-variant-end
// @statguard-flag-variant: preloaded_starter
// export const EXPERIMENT_FLAG_NAME: string | null = null;
// export const DEFAULT_FLAGS: IInitConfig['defaultFlags'] = {};
// @statguard-flag-variant-end
// @statguard-flag-variant: blank_canvas
// export const EXPERIMENT_FLAG_NAME: string | null = null;
// export const DEFAULT_FLAGS: IInitConfig['defaultFlags'] = {};
// @statguard-flag-variant-end
// @statguard-flag-select-end: workspace_onboarding_mode

export type FlagsmithConnectionLabel =
  | 'Cloud edge.api.flagsmith.com'
  | 'OSS Flagsmith'
  | 'Fallback Default';

export interface FlagsmithRuntimeInfo {
  hasEnvKey: boolean;
  apiUrl: string;
  eventsApiUrl: string;
}

/**
 * Derives the Flagsmith events ingestion URL from the configured API URL.
 * Self-hosted OSS & local sandbox mount events under `/api/v1/events` (base `/api/`),
 * whereas Flagsmith Cloud routes events to `events.api.flagsmith.com`.
 */
function deriveEventsUrl(apiUrl: string): string {
  if (apiUrl.includes('edge.api.flagsmith.com')) {
    return DEFAULT_CLOUD_EVENTS_URL;
  }
  if (/\/api\/v1\/?$/.test(apiUrl)) {
    return apiUrl.replace(/\/api\/v1\/?$/, '/api/');
  }
  return DEFAULT_CLOUD_EVENTS_URL;
}

/**
 * Reads runtime Flagsmith connection metadata without exposing raw keys to UI state.
 */
export function getFlagsmithRuntimeInfo(): FlagsmithRuntimeInfo {
  const envKey = import.meta.env.VITE_FLAGSMITH_ENV_KEY?.trim() ?? '';
  const apiUrl = import.meta.env.VITE_FLAGSMITH_API_URL?.trim() || DEFAULT_CLOUD_API_URL;
  const eventsApiUrl = import.meta.env.VITE_FLAGSMITH_EVENTS_URL?.trim() || deriveEventsUrl(apiUrl);

  return {
    hasEnvKey: Boolean(envKey),
    apiUrl,
    eventsApiUrl,
  };
}

/**
 * Maps Flagsmith evaluation source + API endpoint to a human-readable Telemetry HUD badge.
 */
export function getFlagsmithConnectionLabel(
  source: string,
  runtimeInfo: FlagsmithRuntimeInfo = getFlagsmithRuntimeInfo(),
): FlagsmithConnectionLabel {
  if (source === 'DEFAULT_FLAGS' || source === 'NONE' || source === 'SHIPPED_DEFAULT') {
    return 'Fallback Default';
  }
  if (runtimeInfo.apiUrl.includes('edge.api.flagsmith.com')) {
    return 'Cloud edge.api.flagsmith.com';
  }
  return 'OSS Flagsmith';
}

/**
 * Builds single-init `<FlagsmithProvider>` options:
 * - Enables Flagsmith's `EventProcessor` (`enableEvents: true`) for `$flag_exposure` + `trackEvent`.
 * - Falls back to `'offline-fallback-env-key'` + `DEFAULT_FLAGS` when no key is configured,
 *   ensuring zero crashes in local or offline evaluations.
 */
export function buildFlagsmithOptions(
  identity: string,
  fetchImpl?: IInitConfig['fetch'],
): IInitConfig {
  const envKey = import.meta.env.VITE_FLAGSMITH_ENV_KEY?.trim();
  const apiUrl = import.meta.env.VITE_FLAGSMITH_API_URL?.trim();
  const eventsApiUrl = import.meta.env.VITE_FLAGSMITH_EVENTS_URL?.trim();

  return {
    environmentID: envKey || 'offline-fallback-env-key',
    ...(apiUrl ? { api: apiUrl } : {}),
    enableEvents: true,
    ...(eventsApiUrl ? { eventProcessorConfig: { eventsApiUrl } } : {}),
    ...(fetchImpl ? { fetch: fetchImpl } : {}),
    identity,
    defaultFlags: DEFAULT_FLAGS,
  };
}
