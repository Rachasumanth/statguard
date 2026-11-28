export type HttpMethod = 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';

export interface PlaygroundSpec {
  name: string;
  version?: string;
  endpoint: {
    method: HttpMethod;
    path: string;
    headers?: Record<string, string>;
  };
  prompt: {
    system: string;
    model?: string;
    temperature?: number;
  };
  payload?: Record<string, unknown>;
  assertions?: string[];
  simulate_error?: boolean;
}

export interface ValidationResult {
  valid: boolean;
  spec?: PlaygroundSpec;
  errors: string[];
}

export interface ExecutionStep {
  id: string;
  label: string;
  status: 'passed' | 'failed';
  durationMs: number;
  detail: string;
}

export interface AssertionResult {
  expression: string;
  passed: boolean;
  actual: string;
}

export interface ExecutionResult {
  ok: boolean;
  specName: string;
  statusCode: number;
  totalDurationMs: number;
  requestId: string;
  compiledPrompt: string;
  steps: ExecutionStep[];
  assertions: AssertionResult[];
  responseBody: Record<string, unknown>;
  errorMessage?: string;
}

const ALLOWED_METHODS = new Set<HttpMethod>(['GET', 'POST', 'PUT', 'PATCH', 'DELETE']);

export interface StarterPreset {
  id: string;
  label: string;
  summary: string;
  spec: PlaygroundSpec;
}

export const STARTER_PRESETS: StarterPreset[] = [
  {
    id: 'stripe-webhook',
    label: 'Stripe Webhook Verifier',
    summary: 'Verify checkout signatures and extract idempotent fulfillment payload',
    spec: {
      name: 'stripe-webhook-verifier',
      version: '1.0',
      endpoint: {
        method: 'POST',
        path: '/v1/webhooks/checkout',
        headers: {
          'Content-Type': 'application/json',
          'X-Webhook-Signature': 't=1795872000,v1=sig_sandbox_9f2a',
        },
      },
      prompt: {
        system: 'Validate checkout webhook authenticity, confirm idempotency key, and emit normalized order event.',
        model: 'gpt-4.1-mini',
        temperature: 0.1,
      },
      payload: {
        event: 'checkout.session.completed',
        order_id: 'ord_94821',
        amount_cents: 4900,
        currency: 'usd',
      },
      assertions: ['status == 200', 'body.verified == true', 'latency_ms < 250'],
    },
  },
  {
    id: 'github-pr-triage',
    label: 'GitHub PR Triage Hook',
    summary: 'Classify incoming pull requests and check release-gate labels',
    spec: {
      name: 'github-pr-triage',
      version: '1.0',
      endpoint: {
        method: 'POST',
        path: '/v1/hooks/pull-request',
        headers: {
          'Content-Type': 'application/json',
          'X-GitHub-Event': 'pull_request',
        },
      },
      prompt: {
        system: 'Inspect PR metadata and diff summary; flag missing release notes or risky config mutations.',
        model: 'gpt-4.1-mini',
        temperature: 0.0,
      },
      payload: {
        action: 'opened',
        pr_number: 418,
        branch: 'feat/webhook-retry-backoff',
        files_changed: 4,
      },
      assertions: ['status == 200', 'body.verified == true', 'latency_ms < 250'],
    },
  },
];

export const DEFAULT_STARTER_SPEC_TEXT = JSON.stringify(STARTER_PRESETS[0].spec, null, 2);

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function validateSpecText(rawText: string): ValidationResult {
  const trimmed = rawText.trim();
  if (!trimmed) {
    return {
      valid: false,
      errors: ['Specification cannot be empty. Provide a valid JSON API & prompt spec.'],
    };
  }

  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch (err) {
    const message = err instanceof Error ? err.message : 'Invalid JSON syntax';
    return {
      valid: false,
      errors: [`JSON parse error: ${message}`],
    };
  }

  if (!isPlainObject(parsed)) {
    return {
      valid: false,
      errors: ['Root specification must be a JSON object.'],
    };
  }

  const errors: string[] = [];

  if (typeof parsed.name !== 'string' || parsed.name.trim().length === 0) {
    errors.push('Field "name" is required and must be a non-empty string.');
  }

  if (!isPlainObject(parsed.endpoint)) {
    errors.push('Field "endpoint" is required and must be an object with "method" and "path".');
  } else {
    const method = typeof parsed.endpoint.method === 'string' ? parsed.endpoint.method.toUpperCase() : '';
    if (!ALLOWED_METHODS.has(method as HttpMethod)) {
      errors.push('Field "endpoint.method" must be one of GET, POST, PUT, PATCH, DELETE.');
    }
    if (typeof parsed.endpoint.path !== 'string' || !parsed.endpoint.path.startsWith('/')) {
      errors.push('Field "endpoint.path" must be a string starting with "/".');
    }
  }

  if (!isPlainObject(parsed.prompt)) {
    errors.push('Field "prompt" is required and must be an object with a "system" instruction.');
  } else if (typeof parsed.prompt.system !== 'string' || parsed.prompt.system.trim().length < 4) {
    errors.push('Field "prompt.system" must be a string with at least 4 characters.');
  }

  const methodUpper = isPlainObject(parsed.endpoint) && typeof parsed.endpoint.method === 'string'
    ? parsed.endpoint.method.toUpperCase()
    : '';
  if (methodUpper && methodUpper !== 'GET' && parsed.payload !== undefined && !isPlainObject(parsed.payload)) {
    errors.push('Field "payload" must be a JSON object when supplied.');
  }

  if (parsed.assertions !== undefined && !Array.isArray(parsed.assertions)) {
    errors.push('Field "assertions" must be an array of assertion strings.');
  }

  if (errors.length > 0) {
    return { valid: false, errors };
  }

  const specObj = parsed as unknown as PlaygroundSpec;
  const normalizedMethod = specObj.endpoint.method.toUpperCase() as HttpMethod;

  return {
    valid: true,
    errors: [],
    spec: {
      ...specObj,
      name: specObj.name.trim(),
      endpoint: {
        ...specObj.endpoint,
        method: normalizedMethod,
      },
    },
  };
}

function deterministicHash(input: string): number {
  let hash = 2166136261;
  for (let i = 0; i < input.length; i += 1) {
    hash ^= input.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return hash >>> 0;
}

export function simulateSpecExecution(spec: PlaygroundSpec): ExecutionResult {
  const seedInput = JSON.stringify(spec);
  const hash = deterministicHash(seedInput);
  const requestId = `req_${hash.toString(16).padStart(8, '0')}`;
  const model = spec.prompt.model || 'gpt-4.1-mini';
  const payload = spec.payload ?? {};

  const validationDuration = 4 + (hash % 5);
  const promptDuration = 11 + (hash % 9);
  const dispatchDuration = spec.simulate_error ? 185 : 52 + (hash % 36);
  const totalDurationMs = validationDuration + promptDuration + dispatchDuration;

  const compiledPrompt = [
    `[MODEL ${model} | temp=${spec.prompt.temperature ?? 0.1}]`,
    `SYSTEM: ${spec.prompt.system.trim()}`,
    `TARGET: ${spec.endpoint.method} ${spec.endpoint.path}`,
    `PAYLOAD_KEYS: ${Object.keys(payload).length ? Object.keys(payload).join(', ') : 'none'}`,
  ].join('\n');

  if (spec.simulate_error) {
    return {
      ok: false,
      specName: spec.name,
      statusCode: 500,
      totalDurationMs,
      requestId,
      compiledPrompt,
      errorMessage: 'Simulated runtime failure (`simulate_error: true`): upstream handler returned 500.',
      steps: [
        {
          id: 'validate',
          label: 'Schema & Contract Validation',
          status: 'passed',
          durationMs: validationDuration,
          detail: `Validated "${spec.name}" contract`,
        },
        {
          id: 'prompt',
          label: 'Prompt Context Assembly',
          status: 'passed',
          durationMs: promptDuration,
          detail: `Compiled ${compiledPrompt.length} chars for ${model}`,
        },
        {
          id: 'dispatch',
          label: 'Simulated HTTP Dispatch',
          status: 'failed',
          durationMs: dispatchDuration,
          detail: `${spec.endpoint.method} ${spec.endpoint.path} returned HTTP 500`,
        },
      ],
      assertions: [
        {
          expression: 'status == 200',
          passed: false,
          actual: '500',
        },
      ],
      responseBody: {
        error: 'upstream_runtime_error',
        verified: false,
        request_id: requestId,
        endpoint: `${spec.endpoint.method} ${spec.endpoint.path}`,
      },
    };
  }

  const responseBody: Record<string, unknown> = {
    verified: true,
    request_id: requestId,
    spec: spec.name,
    route: `${spec.endpoint.method} ${spec.endpoint.path}`,
    model_used: model,
    echoed_payload_keys: Object.keys(payload),
    decision: 'accepted',
  };

  const assertionsInput = spec.assertions?.length
    ? spec.assertions
    : ['status == 200', 'body.verified == true', 'latency_ms < 250'];

  const assertions: AssertionResult[] = assertionsInput.map((expr) => {
    const normalized = expr.trim();
    if (normalized === 'status == 200') {
      return { expression: expr, passed: true, actual: '200' };
    }
    if (normalized === 'body.verified == true') {
      return { expression: expr, passed: true, actual: 'true' };
    }
    if (normalized === 'latency_ms < 250') {
      return {
        expression: expr,
        passed: totalDurationMs < 250,
        actual: `${totalDurationMs}ms`,
      };
    }
    if (normalized === 'status == 500' || normalized.includes('== false')) {
      return { expression: expr, passed: false, actual: 'mismatch' };
    }
    return { expression: expr, passed: true, actual: 'ok' };
  });

  const allPassed = assertions.every((a) => a.passed);

  return {
    ok: allPassed,
    specName: spec.name,
    statusCode: 200,
    totalDurationMs,
    requestId,
    compiledPrompt,
    errorMessage: allPassed ? undefined : 'One or more contract assertions failed during execution.',
    steps: [
      {
        id: 'validate',
        label: 'Schema & Contract Validation',
        status: 'passed',
        durationMs: validationDuration,
        detail: `Verified ${spec.endpoint.method} ${spec.endpoint.path}`,
      },
      {
        id: 'prompt',
        label: 'Prompt Context Assembly',
        status: 'passed',
        durationMs: promptDuration,
        detail: `Compiled system instruction for ${model}`,
      },
      {
        id: 'dispatch',
        label: 'Simulated HTTP Dispatch',
        status: 'passed',
        durationMs: dispatchDuration,
        detail: `HTTP 200 OK · ${requestId}`,
      },
      {
        id: 'assertions',
        label: 'Contract Assertions',
        status: allPassed ? 'passed' : 'failed',
        durationMs: 2,
        detail: `${assertions.filter((a) => a.passed).length}/${assertions.length} assertions passed`,
      },
    ],
    assertions,
    responseBody,
  };
}

export function formatHttpPreview(spec: PlaygroundSpec): string {
  const headers = spec.endpoint.headers ?? { 'Content-Type': 'application/json' };
  const headerLines = Object.entries(headers)
    .map(([key, value]) => `${key}: ${value}`)
    .join('\n');
  const bodyBlock = spec.payload ? `\n\n${JSON.stringify(spec.payload, null, 2)}` : '';
  return `${spec.endpoint.method} ${spec.endpoint.path} HTTP/1.1\nHost: sandbox.api.local\n${headerLines}${bodyBlock}`;
}
