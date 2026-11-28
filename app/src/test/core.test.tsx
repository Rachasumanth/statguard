import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createFlagsmithInstance } from '@flagsmith/flagsmith';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { StatusFooter } from '../components/StatusFooter';
import {
  DEFAULT_STARTER_SPEC_TEXT,
  formatHttpPreview,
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
  it('validates starter specification and simulates deterministic execution', () => {
    const validation = validateSpecText(DEFAULT_STARTER_SPEC_TEXT);
    expect(validation.valid).toBe(true);
    expect(validation.spec).toBeDefined();

    const execution = simulateSpecExecution(validation.spec!);
    expect(execution.ok).toBe(true);
    expect(execution.statusCode).toBe(200);
    expect(execution.steps.length).toBeGreaterThanOrEqual(3);
    expect(execution.assertions.every((a) => a.passed)).toBe(true);

    const preview = formatHttpPreview(validation.spec!);
    expect(preview).toContain('POST /v1/webhooks/checkout HTTP/1.1');
  });

  it('rejects empty or malformed specs cleanly', () => {
    expect(validateSpecText('').valid).toBe(false);
    expect(validateSpecText('{not-json').valid).toBe(false);
    expect(validateSpecText('{"name": "x"}').valid).toBe(false);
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
      />,
    );

    const footer = screen.getByTestId('flagsmith-status-footer');
    expect(footer).toHaveTextContent('SHIPPED_DEFAULT');
    expect(footer).toHaveTextContent('vis_test_123456');

    fireEvent.click(screen.getByTestId('new-visitor-id-button'));
    expect(onNewVisitorId).toHaveBeenCalledTimes(1);
  });

  it('mounts App shell, renders workspace actions, and rotates Visitor ID', async () => {
    const client = createFlagsmithInstance();
    const offlineFetch = vi.fn().mockRejectedValue(new Error('offline in unit test'));

    render(<App client={client} fetchImpl={offlineFetch} />);

    expect(screen.getByText('Workspace Sandbox')).toBeInTheDocument();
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
