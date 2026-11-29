import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createFlagsmithInstance } from '@flagsmith/flagsmith';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { StatusFooter } from '../components/StatusFooter';
import {
  DEFAULT_STARTER_SPEC_TEXT,
  executeLiveHttpProbe,
  formatHttpPreview,
  runSchemaDryRun,
  simulateSpecExecution,
  validateSpecText,
} from '../utils/specRunner';
import {
  getOrCreateVisitorId,
  isValidVisitorId,
  rotateVisitorId,
  VISITOR_ID_STORAGE_KEY,
} from '../utils/visitorId';

describe('specRunner core engine', () => {
  it('validates starter specification and runs honest Schema Dry-Run', () => {
    const validation = validateSpecText(DEFAULT_STARTER_SPEC_TEXT);
    expect(validation.valid).toBe(true);
    expect(validation.spec).toBeDefined();

    const execution = simulateSpecExecution(validation.spec!);
    expect(execution.ok).toBe(true);
    expect(execution.executionMode).toBe('dry-run');
    expect(execution.modeLabel).toBe('Schema Dry-Run');
    expect(execution.statusCode).toBe(200);
    expect(execution.steps.length).toBeGreaterThanOrEqual(3);
    expect(execution.assertions.every((a) => a.passed)).toBe(true);
    expect(execution.responseBody.network_dispatched).toBe(false);

    const dryRunAlias = runSchemaDryRun(validation.spec!);
    expect(dryRunAlias.modeLabel).toBe('Schema Dry-Run');

    const preview = formatHttpPreview(validation.spec!);
    expect(preview).toContain('POST /v1/webhooks/checkout HTTP/1.1');
  });

  it('rejects empty, malformed, or unsafe baseUrl specs cleanly', () => {
    expect(validateSpecText('').valid).toBe(false);
    expect(validateSpecText('{not-json').valid).toBe(false);
    expect(validateSpecText('{"name": "x"}').valid).toBe(false);
    expect(
      validateSpecText(
        JSON.stringify({
          name: 'bad-url',
          endpoint: { method: 'GET', path: '/test', baseUrl: 'javascript:alert(1)' },
          prompt: { system: 'Check invalid protocol rejection' },
        }),
      ).valid,
    ).toBe(false);
    expect(
      validateSpecText(
        JSON.stringify({
          name: 'bad-assertions',
          endpoint: { method: 'GET', path: '/test' },
          prompt: { system: 'Reject non-string assertion entries' },
          assertions: [123],
        }),
      ).valid,
    ).toBe(false);
    expect(
      validateSpecText(
        JSON.stringify({
          name: 'bad-headers',
          endpoint: { method: 'GET', path: '/test', headers: { Authorization: 42 } },
          prompt: { system: 'Reject non-string header values' },
        }),
      ).valid,
    ).toBe(false);
  });

  it('does not match prototype properties in body assertions and handles probe timeout/cancel cleanly', async () => {
    const validation = validateSpecText(
      JSON.stringify({
        name: 'proto-and-timeout-probe',
        endpoint: {
          method: 'GET',
          baseUrl: 'https://jsonplaceholder.typicode.com',
          path: '/todos/1',
        },
        prompt: { system: 'Ensure prototype keys fail and timeouts abort cleanly.' },
        assertions: ['body.toString exists'],
      }),
    );
    expect(validation.valid).toBe(true);

    const dryRun = runSchemaDryRun(validation.spec!);
    expect(dryRun.ok).toBe(false);
    expect(dryRun.assertions[0].passed).toBe(false);

    const hangingFetch = vi.fn((_url: string, init?: RequestInit) => {
      return new Promise((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () => {
          const err = new Error('The operation was aborted.');
          err.name = 'AbortError';
          reject(err);
        });
      });
    });

    const timeoutResult = await executeLiveHttpProbe(validation.spec!, {
      fetchImpl: hangingFetch as unknown as typeof fetch,
      timeoutMs: 20,
    });
    expect(timeoutResult.ok).toBe(false);
    expect(timeoutResult.responseBody.error).toBe('request_timeout');
    expect(timeoutResult.errorMessage).toContain('timed out');

    const externalAbort = new AbortController();
    externalAbort.abort();
    const cancelledResult = await executeLiveHttpProbe(validation.spec!, {
      fetchImpl: hangingFetch as unknown as typeof fetch,
      signal: externalAbort.signal,
    });
    expect(cancelledResult.ok).toBe(false);
    expect(cancelledResult.responseBody.error).toBe('request_cancelled');
  });

  it('reports runtime errors when simulate_error is set', () => {
    const validation = validateSpecText(
      JSON.stringify({
        name: 'error-probe',
        endpoint: { method: 'POST', path: '/v1/fail' },
        prompt: { system: 'Probe failure behavior cleanly.' },
        payload: { test: true },
        simulate_error: true,
      }),
    );
    expect(validation.valid).toBe(true);
    const execution = simulateSpecExecution(validation.spec!);
    expect(execution.ok).toBe(false);
    expect(execution.statusCode).toBe(500);
    expect(execution.modeLabel).toBe('Schema Dry-Run');
  });

  it('executes real Live HTTP Probe with fetch(), assertions, and CORS-safe error capture', async () => {
    const validation = validateSpecText(
      JSON.stringify({
        name: 'live-todo-check',
        endpoint: {
          method: 'GET',
          baseUrl: 'https://jsonplaceholder.typicode.com',
          path: '/todos/1',
        },
        prompt: { system: 'Verify live JSON response fields.' },
        assertions: ['status == 200', 'body.userId == 1', 'body.title exists', 'latency_ms < 5000'],
      }),
    );
    expect(validation.valid).toBe(true);

    const okFetch = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ id: 1, userId: 1, title: 'delectus aut autem' }),
    });

    const okResult = await executeLiveHttpProbe(validation.spec!, {
      fetchImpl: okFetch as unknown as typeof fetch,
    });
    expect(okFetch).toHaveBeenCalledTimes(1);
    expect(okResult.ok).toBe(true);
    expect(okResult.modeLabel).toBe('Live HTTP Probe');
    expect(okResult.statusCode).toBe(200);
    expect(okResult.assertions.every((a) => a.passed)).toBe(true);

    const corsFetch = vi.fn().mockRejectedValue(new TypeError('Failed to fetch'));
    const corsResult = await executeLiveHttpProbe(validation.spec!, {
      fetchImpl: corsFetch as unknown as typeof fetch,
    });
    expect(corsResult.ok).toBe(false);
    expect(corsResult.corsOrNetworkError).toBe(true);
    expect(corsResult.statusCode).toBe(0);
    expect(corsResult.errorMessage).toContain('CORS');
  });
});

describe('visitorId persistence', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.history.replaceState({}, '', '/');
  });

  it('persists vis_<uuid> across calls and rotates cleanly', () => {
    const first = getOrCreateVisitorId();
    expect(isValidVisitorId(first)).toBe(true);
    expect(window.localStorage.getItem(VISITOR_ID_STORAGE_KEY)).toBe(first);
    expect(getOrCreateVisitorId()).toBe(first);

    const rotated = rotateVisitorId();
    expect(isValidVisitorId(rotated)).toBe(true);
    expect(rotated).not.toBe(first);
    expect(window.localStorage.getItem(VISITOR_ID_STORAGE_KEY)).toBe(rotated);
  });
});

describe('StatusFooter and App smoke integration', () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.history.replaceState({}, '', '/');
  });

  it('renders status footer metadata and invokes New Visitor ID callback', () => {
    const onNewVisitorId = vi.fn();
    render(
      <StatusFooter
        flagName={null}
        value="shipped"
        variant="shipped"
        source="SHIPPED_DEFAULT"
        visitorId="vis_test_123456"
        lastEvent={null}
        onNewVisitorId={onNewVisitorId}
        connectionLabel="Fallback Default"
      />,
    );

    const footer = screen.getByTestId('flagsmith-status-footer');
    expect(footer).toHaveTextContent('SHIPPED_DEFAULT');
    expect(footer).toHaveTextContent('vis_test_123456');

    fireEvent.click(screen.getByTestId('new-visitor-id-button'));
    expect(onNewVisitorId).toHaveBeenCalledTimes(1);
  });

  it('mounts App shell, renders Telemetry HUD, and rotates Visitor ID', async () => {
    const client = createFlagsmithInstance();
    const offlineFetch = vi.fn().mockRejectedValue(new Error('offline in unit test'));

    render(<App client={client} fetchImpl={offlineFetch} />);

    expect(screen.getByText('StatGuard — API Contract Bench')).toBeInTheDocument();
    expect(screen.getByTestId('flagsmith-telemetry-hud')).toBeInTheDocument();
    expect(screen.getByTestId('hud-connection-label')).toHaveTextContent('Fallback Default');
    expect(screen.getByTestId('run-spec-button')).toBeInTheDocument();
    expect(screen.getByTestId('reset-workspace-button')).toBeInTheDocument();

    const footer = screen.getByTestId('flagsmith-status-footer');
    const initialVisitor = screen.getByTestId('footer-visitor-id').textContent;
    expect(footer).toBeInTheDocument();

    fireEvent.click(screen.getByTestId('new-visitor-id-button'));
    await waitFor(() => {
      expect(screen.getByTestId('footer-visitor-id').textContent).not.toBe(initialVisitor);
    });
  });
});
