// @statguard-flag-only-for: preloaded_starter
import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Code2,
  Globe,
  Play,
  RotateCcw,
  ShieldCheck,
  Sparkles,
  Terminal,
} from 'lucide-react';
import {
  DEFAULT_STARTER_SPEC_TEXT,
  executeLiveHttpProbe,
  ExecutionMode,
  ExecutionResult,
  formatHttpPreview,
  LIVE_PROBE_TARGETS,
  runSchemaDryRun,
  STARTER_PRESETS,
  StarterPreset,
  validateSpecText,
} from '../utils/specRunner';
import type { EditorSessionProps } from './editorTypes';

type LeftTab = 'spec' | 'payload' | 'http';

/**
 * Treatment Arm (`preloaded_starter`): Pre-populates runnable API contract presets,
 * synchronized payload editor, and live HTTP envelope preview to reduce onboarding
 * friction while allowing live verification via Schema Dry-Run or Live HTTP Probe.
 */
export const PreloadedStarterEditor: React.FC<EditorSessionProps> = ({
  onValidRun,
  onResetOrError,
  runCount,
  firstRunTracked,
}) => {
  const [activePresetId, setActivePresetId] = useState<string>(STARTER_PRESETS[0].id);
  const [specText, setSpecText] = useState<string>(DEFAULT_STARTER_SPEC_TEXT);
  const [payloadText, setPayloadText] = useState<string>(
    JSON.stringify(STARTER_PRESETS[0].spec.payload ?? {}, null, 2),
  );
  const [executionMode, setExecutionMode] = useState<ExecutionMode>(
    STARTER_PRESETS[0].recommendedMode,
  );
  const [probeUrl, setProbeUrl] = useState<string>(LIVE_PROBE_TARGETS[0].url);
  const [isRunning, setIsRunning] = useState<boolean>(false);
  const [leftTab, setLeftTab] = useState<LeftTab>('spec');
  const [errors, setErrors] = useState<string[]>([]);
  const [result, setResult] = useState<ExecutionResult | null>(null);
  const [statusNotice, setStatusNotice] = useState<string | null>(null);
  const lastActionWasResetRef = useRef<boolean>(false);
  const isMountedRef = useRef<boolean>(true);
  const runSeqRef = useRef<number>(0);
  const probeAbortRef = useRef<AbortController | null>(null);

  // Abort any in-flight Live HTTP Probe on unmount (e.g., visitor rotation or variant switch)
  // so stale async results never emit conversion/error events for the next session.
  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
      probeAbortRef.current?.abort();
    };
  }, []);

  const validation = useMemo(() => validateSpecText(specText), [specText]);

  const httpPreview = useMemo(() => {
    if (!validation.valid || !validation.spec) {
      return '// Fix specification JSON to render HTTP request envelope';
    }
    return formatHttpPreview(
      validation.spec,
      executionMode === 'live-http' ? probeUrl : undefined,
    );
  }, [validation, executionMode, probeUrl]);

  const compiledPromptPreview = useMemo(() => {
    if (!validation.valid || !validation.spec) {
      return null;
    }
    const { prompt, endpoint } = validation.spec;
    const route = endpoint.baseUrl ? `${endpoint.method} ${endpoint.baseUrl}${endpoint.path}` : `${endpoint.method} ${endpoint.path}`;
    return `MODEL: ${prompt.model ?? 'gpt-4.1-mini'} (temp=${prompt.temperature ?? 0.1})\nROUTE: ${route}\nSYSTEM: ${prompt.system}`;
  }, [validation]);

  const selectPreset = (preset: StarterPreset) => {
    runSeqRef.current += 1;
    probeAbortRef.current?.abort();
    probeAbortRef.current = null;
    setIsRunning(false);
    lastActionWasResetRef.current = false;
    setActivePresetId(preset.id);
    setSpecText(JSON.stringify(preset.spec, null, 2));
    setPayloadText(JSON.stringify(preset.spec.payload ?? {}, null, 2));
    setExecutionMode(preset.recommendedMode);
    if (preset.spec.endpoint.baseUrl) {
      setProbeUrl(`${preset.spec.endpoint.baseUrl}${preset.spec.endpoint.path}`);
    }
    setErrors([]);
    setResult(null);
    setStatusNotice(
      `Loaded "${preset.label}" (${preset.recommendedMode === 'live-http' ? 'Live HTTP Probe' : 'Schema Dry-Run'}).`,
    );
  };

  const handleSpecTextChange = (nextText: string) => {
    lastActionWasResetRef.current = false;
    setSpecText(nextText);
    const parsed = validateSpecText(nextText);
    if (parsed.valid && parsed.spec) {
      setPayloadText(JSON.stringify(parsed.spec.payload ?? {}, null, 2));
      if (parsed.spec.endpoint.baseUrl) {
        setProbeUrl(`${parsed.spec.endpoint.baseUrl}${parsed.spec.endpoint.path}`);
      }
    }
  };

  const handlePayloadChange = (nextPayloadText: string) => {
    lastActionWasResetRef.current = false;
    setPayloadText(nextPayloadText);
    try {
      const nextPayloadObj = JSON.parse(nextPayloadText);
      if (typeof nextPayloadObj === 'object' && nextPayloadObj !== null && !Array.isArray(nextPayloadObj)) {
        const current = JSON.parse(specText) as unknown;
        if (typeof current === 'object' && current !== null && !Array.isArray(current)) {
          (current as Record<string, unknown>).payload = nextPayloadObj;
          setSpecText(JSON.stringify(current, null, 2));
          setErrors([]);
        }
      }
    } catch {
      // Allow incremental typing inside payload editor without clobbering specText
    }
  };

  const handleRun = async () => {
    lastActionWasResetRef.current = false;
    setStatusNotice(null);
    let textToValidate = specText;

    if (leftTab === 'payload') {
      let parsedPayload: unknown;
      try {
        parsedPayload = JSON.parse(payloadText);
      } catch (err) {
        const message = err instanceof Error ? err.message : 'Invalid payload JSON';
        const formatted = `Payload JSON parse error: ${message}`;
        setErrors([formatted]);
        setResult(null);
        onResetOrError('invalid_spec', `payload-parse:${payloadText.trim()}:${formatted}`);
        return;
      }

      if (typeof parsedPayload !== 'object' || parsedPayload === null || Array.isArray(parsedPayload)) {
        const msg = 'Payload must be a JSON object.';
        setErrors([msg]);
        setResult(null);
        onResetOrError('invalid_spec', `payload:${payloadText.trim()}:${msg}`);
        return;
      }

      try {
        const currentSpec = JSON.parse(specText) as unknown;
        if (typeof currentSpec !== 'object' || currentSpec === null || Array.isArray(currentSpec)) {
          const msg = 'Cannot merge payload because Spec JSON root must be a JSON object.';
          setErrors([msg]);
          setResult(null);
          onResetOrError('invalid_spec', `spec-merge:${specText.trim()}:${msg}`);
          return;
        }
        (currentSpec as Record<string, unknown>).payload = parsedPayload;
        textToValidate = JSON.stringify(currentSpec, null, 2);
        setSpecText(textToValidate);
      } catch (err) {
        const message = err instanceof Error ? err.message : 'Invalid Spec JSON';
        const formatted = `Cannot merge payload because Spec JSON is invalid: ${message}`;
        setErrors([formatted]);
        setResult(null);
        onResetOrError('invalid_spec', `spec-parse:${specText.trim()}:${formatted}`);
        return;
      }
    }

    const checked = validateSpecText(textToValidate);
    if (!checked.valid || !checked.spec) {
      setErrors(checked.errors);
      setResult(null);
      onResetOrError('invalid_spec', `spec:${textToValidate.trim()}:${checked.errors.join('|')}`);
      return;
    }

    setErrors([]);

    if (executionMode === 'dry-run') {
      const execution = runSchemaDryRun(checked.spec);
      setResult(execution);

      if (!execution.ok) {
        const msg = execution.errorMessage ?? 'Schema Dry-Run check failed.';
        setErrors([msg]);
        onResetOrError('runtime_error', `dry-run:${textToValidate.trim()}:${msg}`);
        return;
      }

      onValidRun(execution.specName, 'Schema Dry-Run');
      return;
    }

    runSeqRef.current += 1;
    const activeRunSeq = runSeqRef.current;
    probeAbortRef.current?.abort();
    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    probeAbortRef.current = controller;

    setIsRunning(true);
    try {
      const execution = await executeLiveHttpProbe(checked.spec, {
        targetUrl: probeUrl,
        ...(controller ? { signal: controller.signal } : {}),
      });
      if (!isMountedRef.current || runSeqRef.current !== activeRunSeq) {
        return;
      }
      setResult(execution);

      if (!execution.ok) {
        const msg = execution.errorMessage ?? 'Live HTTP Probe failed.';
        setErrors([msg]);
        onResetOrError('runtime_error', `live-http:${probeUrl}:${execution.statusCode}:${msg}`);
        return;
      }

      onValidRun(execution.specName, `Live HTTP Probe (${execution.statusCode})`);
    } finally {
      if (probeAbortRef.current === controller) {
        probeAbortRef.current = null;
      }
      if (isMountedRef.current && runSeqRef.current === activeRunSeq) {
        setIsRunning(false);
      }
    }
  };

  const handleReset = () => {
    runSeqRef.current += 1;
    probeAbortRef.current?.abort();
    probeAbortRef.current = null;
    setIsRunning(false);
    const preset = STARTER_PRESETS.find((item) => item.id === activePresetId) ?? STARTER_PRESETS[0];
    setSpecText(JSON.stringify(preset.spec, null, 2));
    setPayloadText(JSON.stringify(preset.spec.payload ?? {}, null, 2));
    setExecutionMode(preset.recommendedMode);
    if (preset.spec.endpoint.baseUrl) {
      setProbeUrl(`${preset.spec.endpoint.baseUrl}${preset.spec.endpoint.path}`);
    }
    setErrors([]);
    setResult(null);
    if (lastActionWasResetRef.current) {
      setStatusNotice('Workspace already at starter template.');
      return;
    }
    lastActionWasResetRef.current = true;
    setStatusNotice('Workspace reset to starter template. Session reset event recorded.');
    onResetOrError('workspace_reset', `reset:${preset.id}:${Date.now()}`);
  };

  return (
    <section className="main-workspace" data-testid="preloaded-starter-editor">
      <div className="workspace-header-card treatment">
        <div>
          <span className="mode-badge treatment">
            <Sparkles size={12} />
            Preloaded Interactive Starter
          </span>
          <h2 className="workspace-heading">Runnable API Contract &amp; Live HTTP Probe Ready</h2>
          <p className="workspace-description">
            Edit the pre-populated contract or webhook payload, inspect the HTTP + prompt envelope, and run Schema Dry-Run or a real Live HTTP Probe.
          </p>
        </div>
        <div className="workspace-actions">
          <div className="mode-switch" role="group" aria-label="Execution mode">
            <button
              type="button"
              className={`mode-switch-btn ${executionMode === 'dry-run' ? 'active' : ''}`}
              onClick={() => setExecutionMode('dry-run')}
              data-testid="exec-mode-dry-run"
            >
              <ShieldCheck size={13} />
              Schema Dry-Run
            </button>
            <button
              type="button"
              className={`mode-switch-btn ${executionMode === 'live-http' ? 'active' : ''}`}
              onClick={() => setExecutionMode('live-http')}
              data-testid="exec-mode-live-http"
            >
              <Globe size={13} />
              Live HTTP Probe
            </button>
          </div>

          <button
            type="button"
            className="btn btn-secondary"
            onClick={handleReset}
            data-testid="reset-workspace-button"
          >
            <RotateCcw size={15} />
            Reset Workspace
          </button>
          <button
            type="button"
            className="btn btn-treatment"
            onClick={() => void handleRun()}
            disabled={isRunning}
            data-testid="run-spec-button"
          >
            <Play size={15} />
            {isRunning ? 'Probing...' : executionMode === 'live-http' ? 'Run Live Probe' : 'Run Spec'}
          </button>
        </div>
      </div>

      <div className="preset-strip" aria-label="Starter specification presets">
        {STARTER_PRESETS.map((preset) => (
          <button
            key={preset.id}
            type="button"
            className={`preset-chip ${activePresetId === preset.id ? 'active' : ''}`}
            onClick={() => selectPreset(preset)}
            data-testid={`preset-${preset.id}`}
          >
            {preset.recommendedMode === 'live-http' ? <Globe size={13} /> : <Code2 size={13} />}
            <span>{preset.label}</span>
          </button>
        ))}
      </div>

      {executionMode === 'live-http' && (
        <div className="live-probe-bar" data-testid="live-probe-config-bar">
          <label className="live-probe-label" htmlFor="starter-probe-url">
            <Globe size={13} />
            Target Endpoint:
          </label>
          <input
            id="starter-probe-url"
            type="text"
            className="live-probe-input"
            value={probeUrl}
            onChange={(e) => {
              lastActionWasResetRef.current = false;
              setProbeUrl(e.target.value);
            }}
            placeholder="https://jsonplaceholder.typicode.com/todos/1 or /health"
            data-testid="live-probe-url-input"
          />
          <div className="live-probe-chips">
            {LIVE_PROBE_TARGETS.map((target) => (
              <button
                key={target.id}
                type="button"
                className={`probe-target-chip ${probeUrl === target.url ? 'active' : ''}`}
                onClick={() => {
                  lastActionWasResetRef.current = false;
                  setProbeUrl(target.url);
                }}
                data-testid={`probe-target-${target.id}`}
              >
                {target.label}
              </button>
            ))}
          </div>
        </div>
      )}

      <div className="split-grid">
        <div className="panel">
          <div className="panel-header">
            <div className="tab-group" role="tablist" aria-label="Specification editor views">
              <button
                type="button"
                role="tab"
                aria-selected={leftTab === 'spec'}
                className={`tab-btn ${leftTab === 'spec' ? 'active' : ''}`}
                onClick={() => setLeftTab('spec')}
                data-testid="tab-spec"
              >
                Spec JSON
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={leftTab === 'payload'}
                className={`tab-btn ${leftTab === 'payload' ? 'active' : ''}`}
                onClick={() => setLeftTab('payload')}
                data-testid="tab-payload"
              >
                Editable Payload
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={leftTab === 'http'}
                className={`tab-btn ${leftTab === 'http' ? 'active' : ''}`}
                onClick={() => setLeftTab('http')}
                data-testid="tab-http"
              >
                HTTP Preview
              </button>
            </div>
            <span className="panel-meta">
              {validation.valid && validation.spec
                ? `${validation.spec.endpoint.method} ${validation.spec.endpoint.path}`
                : 'invalid spec'}
            </span>
          </div>

          {leftTab === 'spec' && (
            <textarea
              className="spec-textarea"
              aria-label="Preloaded API and prompt specification editor"
              data-testid="spec-editor-input"
              value={specText}
              onChange={(e) => handleSpecTextChange(e.target.value)}
              spellCheck={false}
            />
          )}

          {leftTab === 'payload' && (
            <textarea
              className="spec-textarea"
              aria-label="Editable webhook JSON payload"
              data-testid="payload-editor-input"
              value={payloadText}
              onChange={(e) => handlePayloadChange(e.target.value)}
              spellCheck={false}
            />
          )}

          {leftTab === 'http' && (
            <pre className="code-preview" data-testid="http-spec-preview" style={{ flex: 1 }}>
              {httpPreview}
            </pre>
          )}
        </div>

        <div className="panel">
          <div className="panel-header">
            <span className="panel-title">
              <Activity size={15} />
              Contract Verification &amp; Live HTTP Bench
            </span>
            <span className="panel-meta">
              Runs: {runCount} {firstRunTracked ? '· First run tracked' : ''}
            </span>
          </div>

          <div className="panel-body">
            {statusNotice && (
              <div className="alert alert-info" data-testid="workspace-notice">
                {statusNotice}
              </div>
            )}

            {errors.length > 0 && (
              <div className="alert alert-error" data-testid="execution-error">
                <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600, marginBottom: 4 }}>
                  <AlertTriangle size={14} />
                  Execution Blocked
                </div>
                <ul style={{ margin: 0, paddingLeft: 18 }}>
                  {errors.map((err) => (
                    <li key={err}>{err}</li>
                  ))}
                </ul>
              </div>
            )}

            {result ? (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }} data-testid="execution-result">
                <div className={result.ok ? 'alert alert-success' : 'alert alert-error'}>
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', fontWeight: 600 }}>
                    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                      <CheckCircle2 size={14} />
                      {result.executionMode === 'dry-run'
                        ? result.ok
                          ? `${result.modeLabel} · Contract Valid (${result.statusCode}) · ${result.specName}`
                          : `${result.modeLabel} · Failed (${result.statusCode})`
                        : result.ok
                          ? `${result.modeLabel} · HTTP ${result.statusCode} OK · ${result.specName}`
                          : `${result.modeLabel} · ${result.corsOrNetworkError ? 'CORS / Network Error' : `HTTP ${result.statusCode} Failed`}`}
                    </span>
                    <span style={{ fontFamily: 'var(--font-mono)', fontSize: 12 }}>
                      {result.totalDurationMs} ms · {result.requestId}
                    </span>
                  </div>
                </div>

                <div className="trace-list">
                  {result.steps.map((step) => (
                    <div key={step.id} className="trace-step">
                      <span className="trace-step-left">
                        <span className={`status-dot ${step.status}`} />
                        <span>
                          <strong>{step.label}</strong>
                          <span style={{ color: 'var(--text-muted)', marginLeft: 8 }}>{step.detail}</span>
                        </span>
                      </span>
                      <span className="panel-meta">{step.durationMs}ms</span>
                    </div>
                  ))}
                </div>

                <pre className="code-preview" style={{ borderRadius: 8, border: '1px solid var(--border-subtle)' }}>
                  {JSON.stringify(
                    {
                      mode: result.modeLabel,
                      ...(result.targetUrl ? { target_url: result.targetUrl } : {}),
                      response: result.responseBody,
                      assertions: result.assertions,
                    },
                    null,
                    2,
                  )}
                </pre>
              </div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                <div className="alert alert-info" data-testid="starter-ready-banner">
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600 }}>
                    <Terminal size={14} />
                    {executionMode === 'live-http'
                      ? 'Live HTTP Probe Ready — Click "Run Live Probe" to dispatch fetch()'
                      : 'Schema Dry-Run Ready — Click "Run Spec" to verify contract offline'}
                  </div>
                </div>
                {compiledPromptPreview && (
                  <div>
                    <div className="panel-meta" style={{ marginBottom: 5 }}>
                      COMPILED PROMPT ENVELOPE
                    </div>
                    <pre className="code-preview" style={{ borderRadius: 8, border: '1px solid var(--border-subtle)' }}>
                      {compiledPromptPreview}
                    </pre>
                  </div>
                )}
                <div>
                  <div className="panel-meta" style={{ marginBottom: 5 }}>
                    HTTP REQUEST PREVIEW
                  </div>
                  <pre
                    className="code-preview"
                    data-testid="live-http-preview-card"
                    style={{ borderRadius: 8, border: '1px solid var(--border-subtle)' }}
                  >
                    {httpPreview}
                  </pre>
                </div>
              </div>
            )}
          </div>
        </div>
      </div>
    </section>
  );
};
