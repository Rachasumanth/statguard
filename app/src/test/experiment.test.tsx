// @statguard-flag-only-during-experiment: workspace_onboarding_mode
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createFlagsmithInstance } from '@flagsmith/flagsmith';
import { beforeEach, describe, expect, it } from 'vitest';
import { App } from '../App';
import { DEFAULT_STARTER_SPEC_TEXT } from '../utils/specRunner';

interface RecordedEvent {
  event: string;
  feature_name: string | null;
  identifier: string | null;
  value: string | null;
}

function createMockFlagsmithFetch(options: {
  variantValue: 'blank_canvas' | 'preloaded_starter';
  variantKey: 'control' | 'preloaded_starter';
  offline?: boolean;
}) {
  const capturedEvents: RecordedEvent[] = [];

  const mockFetch = async (input: Partial<RequestInfo>, init?: Partial<RequestInit>) => {
    const url = String(input);
    if (options.offline) {
      throw new Error('Simulated Flagsmith network outage');
    }

    if (url.includes('/identities/')) {
      const parsed = new URL(url, 'https://edge.api.flagsmith.com');
      const identifier = parsed.searchParams.get('identifier') ?? 'vis_unknown';
      const body = {
        identifier,
        traits: [],
        flags: [
          {
            id: 1,
            feature: {
              id: 10,
              name: 'workspace_onboarding_mode',
              type: 'MULTIVARIATE',
            },
            enabled: true,
            feature_state_value: options.variantValue,
            variant: options.variantKey,
            reason: 'SPLIT; weight=50.0',
            metadata: {
              experiment: {
                id: 1,
                name: 'Workspace Onboarding Mode Test',
                in_experiment: true,
              },
            },
          },
        ],
      };
      return {
        ok: true,
        status: 200,
        json: async () => body,
        text: async () => JSON.stringify(body),
      };
    }

    if (url.includes('/v1/events')) {
      const parsedBody = JSON.parse(String(init?.body ?? '{}')) as { events?: RecordedEvent[] };
      if (Array.isArray(parsedBody.events)) {
        capturedEvents.push(...parsedBody.events);
      }
      const ack = { accepted: parsedBody.events?.length ?? 0, rejected: [] };
      return {
        ok: true,
        status: 202,
        json: async () => ack,
        text: async () => JSON.stringify(ack),
      };
    }

    throw new Error(`Unexpected fetch URL in test: ${url}`);
  };

  return { mockFetch, capturedEvents };
}

describe('workspace_onboarding_mode experiment integration', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.history.replaceState({}, '', '/');
  });

  it('falls back cleanly to blank_canvas with DEFAULT_FLAGS when Flagsmith is offline', async () => {
    const client = createFlagsmithInstance();
    const { mockFetch } = createMockFlagsmithFetch({
      variantValue: 'preloaded_starter',
      variantKey: 'preloaded_starter',
      offline: true,
    });

    render(<App client={client} initialVisitorId="vis_offline_001" fetchImpl={mockFetch} />);

    expect(await screen.findByTestId('blank-canvas-editor')).toBeInTheDocument();
    const footer = screen.getByTestId('flagsmith-status-footer');
    expect(footer).toHaveTextContent('Flag:workspace_onboarding_mode');
    expect(footer).toHaveTextContent('Value:blank_canvas');
    expect(footer).toHaveTextContent('Source:DEFAULT_FLAGS');
    expect(footer).toHaveTextContent('Visitor ID:vis_offline_001');
  });

  it('renders control blank_canvas, tracks session_reset_or_error on empty run and reset, and tracks first_run_completed once', async () => {
    const client = createFlagsmithInstance();
    const { mockFetch, capturedEvents } = createMockFlagsmithFetch({
      variantValue: 'blank_canvas',
      variantKey: 'control',
    });

    render(<App client={client} initialVisitorId="vis_control_001" fetchImpl={mockFetch} />);

    await waitFor(() => {
      expect(screen.getByTestId('footer-source')).toHaveTextContent('SERVER');
    });
    expect(screen.getByTestId('blank-canvas-editor')).toBeInTheDocument();
    expect(screen.getByTestId('footer-variant')).toHaveTextContent('control');

    await waitFor(() => {
      expect(capturedEvents.some((e) => e.event === '$flag_exposure' && e.value === 'control')).toBe(true);
    });

    // Empty editor run triggers validation error + session_reset_or_error
    fireEvent.click(screen.getByTestId('run-spec-button'));
    expect(screen.getByTestId('execution-error')).toBeInTheDocument();
    await waitFor(() => {
      expect(capturedEvents.filter((e) => e.event === 'session_reset_or_error')).toHaveLength(1);
    });

    // Write valid spec and run twice -> first_run_completed emitted strictly once
    fireEvent.change(screen.getByTestId('spec-editor-input'), {
      target: { value: DEFAULT_STARTER_SPEC_TEXT },
    });
    fireEvent.click(screen.getByTestId('run-spec-button'));
    expect(screen.getByTestId('execution-result')).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('run-spec-button'));
    await waitFor(() => {
      const firstRuns = capturedEvents.filter((e) => e.event === 'first_run_completed');
      expect(firstRuns).toHaveLength(1);
      expect(firstRuns[0].identifier).toBe('vis_control_001');
    });

    // Reset Workspace emits session_reset_or_error
    fireEvent.click(screen.getByTestId('reset-workspace-button'));
    await waitFor(() => {
      expect(capturedEvents.filter((e) => e.event === 'session_reset_or_error')).toHaveLength(2);
    });
  });

  it('renders treatment preloaded_starter with live preview, editable payload, trace, and unload flush', async () => {
    const client = createFlagsmithInstance();
    const { mockFetch, capturedEvents } = createMockFlagsmithFetch({
      variantValue: 'preloaded_starter',
      variantKey: 'preloaded_starter',
    });

    render(<App client={client} initialVisitorId="vis_treat_001" fetchImpl={mockFetch} />);

    await waitFor(() => {
      expect(screen.getByTestId('preloaded-starter-editor')).toBeInTheDocument();
      expect(screen.getByTestId('footer-source')).toHaveTextContent('SERVER');
    });

    expect(screen.getByTestId('footer-value')).toHaveTextContent('preloaded_starter');
    expect(screen.getByTestId('footer-variant')).toHaveTextContent('preloaded_starter');
    expect(screen.getByTestId('live-http-preview-card')).toHaveTextContent('POST /v1/webhooks/checkout');

    // Edit payload tab and verify live spec sync + execution
    fireEvent.click(screen.getByTestId('tab-payload'));
    const payloadInput = screen.getByTestId('payload-editor-input');
    fireEvent.change(payloadInput, {
      target: { value: JSON.stringify({ event: 'invoice.paid', amount_cents: 9900 }, null, 2) },
    });

    fireEvent.click(screen.getByTestId('run-spec-button'));
    expect(screen.getByTestId('execution-result')).toBeInTheDocument();

    await waitFor(() => {
      expect(capturedEvents.some((e) => e.event === '$flag_exposure' && e.value === 'preloaded_starter')).toBe(true);
      expect(capturedEvents.filter((e) => e.event === 'first_run_completed')).toHaveLength(1);
    });

    // Verify beforeunload/pagehide trigger flushEvents without throwing
    window.dispatchEvent(new Event('pagehide'));
    window.dispatchEvent(new Event('beforeunload'));
  });
});
