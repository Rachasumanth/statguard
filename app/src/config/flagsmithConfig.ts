import type { IInitConfig } from '@flagsmith/flagsmith/types';

// @statguard-flag-select-start: workspace_onboarding_mode
// @statguard-flag-variant: active
export const DEFAULT_FLAGS: IInitConfig['defaultFlags'] = {
  workspace_onboarding_mode: { enabled: true, value: 'blank_canvas' },
};
// @statguard-flag-variant-end
// @statguard-flag-variant: preloaded_starter
// export const DEFAULT_FLAGS: IInitConfig['defaultFlags'] = {};
// @statguard-flag-variant-end
// @statguard-flag-variant: blank_canvas
// export const DEFAULT_FLAGS: IInitConfig['defaultFlags'] = {};
// @statguard-flag-variant-end
// @statguard-flag-select-end: workspace_onboarding_mode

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
