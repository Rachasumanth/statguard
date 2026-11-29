/**
 * Track 01 Telemetry Wire Observer.
 *
 * Wraps the `fetch` implementation passed to Flagsmith so the in-app Telemetry HUD
 * mirrors real `/v1/events` network flushes (`Pending` -> `Flushed (202)` or
 * `Flush queued (...)` on offline/non-2xx) without mocking or suppressing real SDK HTTP calls.
 */
import type { IInitConfig } from '@flagsmith/flagsmith/types';

export type TelemetryFlushStatus = 'Pending' | 'Flushed' | 'Preview Only';

export interface TelemetryEventEntry {
  id: string;
  timestamp: string;
  event: string;
  identifier: string;
  value?: string | null;
  metadata?: Record<string, unknown>;
  status: TelemetryFlushStatus;
  source: 'flagsmith' | 'app' | 'preview';
  httpStatus?: number;
  note?: string;
}

export interface WireFlagsmithEvent {
  event: string;
  feature_name?: string | null;
  identifier?: string | null;
  value?: string | null;
  metadata?: Record<string, unknown> | null;
  timestamp?: number;
}

export interface ObservedFetchHandlers {
  onEventsSending?: (events: WireFlagsmithEvent[]) => void;
  onEventsFlushed?: (events: WireFlagsmithEvent[], httpStatus: number) => void;
  onEventsPending?: (events: WireFlagsmithEvent[], reason: string) => void;
}

export function formatClockTime(date: Date = new Date()): string {
  const hh = String(date.getHours()).padStart(2, '0');
  const mm = String(date.getMinutes()).padStart(2, '0');
  const ss = String(date.getSeconds()).padStart(2, '0');
  const ms = String(date.getMilliseconds()).padStart(3, '0');
  return `${hh}:${mm}:${ss}.${ms}`;
}

export function formatEventMetadata(metadata?: Record<string, unknown>): string {
  if (!metadata || Object.keys(metadata).length === 0) {
    return '—';
  }
  return Object.entries(metadata)
    .map(([k, v]) => `${k}=${typeof v === 'string' ? v : JSON.stringify(v)}`)
    .join(' · ');
}

function extractUrlString(input: unknown): string {
  if (typeof input === 'string') return input;
  if (typeof URL !== 'undefined' && input instanceof URL) return input.toString();
  if (typeof input === 'object' && input !== null && 'url' in input) {
    return String((input as { url: unknown }).url);
  }
  return String(input);
}

function extractRequestMethod(input: unknown, init?: RequestInit): string {
  if (init?.method) {
    return init.method.toUpperCase();
  }
  if (typeof input === 'object' && input !== null && 'method' in input) {
    const reqMethod = (input as { method?: unknown }).method;
    if (typeof reqMethod === 'string' && reqMethod.trim()) {
      return reqMethod.toUpperCase();
    }
  }
  return 'GET';
}

function parseEventsBatch(init?: RequestInit): WireFlagsmithEvent[] {
  if (!init || typeof init.body !== 'string') {
    return [];
  }
  try {
    const parsed = JSON.parse(init.body) as { events?: unknown };
    if (!Array.isArray(parsed.events)) {
      return [];
    }
    return parsed.events.filter(
      (item): item is WireFlagsmithEvent =>
        typeof item === 'object' && item !== null && typeof (item as WireFlagsmithEvent).event === 'string',
    );
  } catch {
    return [];
  }
}

/**
 * Intercepts Flagsmith `POST .../v1/events` batches to emit live UI lifecycle hooks
 * (`onEventsSending`, `onEventsFlushed`, `onEventsPending`) while forwarding all requests untouched.
 */
export function createObservedFetch(
  baseFetch: IInitConfig['fetch'] | undefined,
  getHandlers: () => ObservedFetchHandlers,
): NonNullable<IInitConfig['fetch']> {
  const underlying: (...args: any[]) => Promise<any> =
    baseFetch ??
    ((input: RequestInfo | URL, init?: RequestInit) => globalThis.fetch(input, init));

  return async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = extractUrlString(input);
    const method = extractRequestMethod(input, init);
    const isEventsPost = method === 'POST' && url.includes('/v1/events');

    if (!isEventsPost) {
      return underlying(input, init);
    }

    const batch = parseEventsBatch(init);
    const handlers = getHandlers();
    if (batch.length > 0) {
      handlers.onEventsSending?.(batch);
    }

    try {
      const response = await underlying(input, init);
      if (batch.length > 0) {
        if (response && response.ok) {
          handlers.onEventsFlushed?.(batch, Number(response.status ?? 202));
        } else {
          const status = response?.status ?? 'error';
          handlers.onEventsPending?.(batch, `HTTP ${status}`);
        }
      }
      return response;
    } catch (err) {
      if (batch.length > 0) {
        const msg = err instanceof Error ? err.message : 'network error';
        handlers.onEventsPending?.(batch, msg);
      }
      throw err;
    }
  };
}
