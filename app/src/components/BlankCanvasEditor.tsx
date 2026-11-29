// @statguard-flag-only-for: blank_canvas
import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  BookOpen,
  CheckCircle2,
  FileCode2,
  Globe,
  Play,
  RotateCcw,
  ShieldCheck,
} from 'lucide-react';
import {
  executeLiveHttpProbe,
  ExecutionMode,
  ExecutionResult,
  formatHttpPreview,
  LIVE_PROBE_TARGETS,
  runSchemaDryRun,
  validateSpecText,
} from '../utils/specRunner';
import type { EditorSessionProps } from './editorTypes';

/**
 * Control Arm (`blank_canvas`): Deliberately starts empty without a pre-populated JSON
 * contract so users author from scratch using the schema guide, measuring natural
 * time-to-first-run conversion (`first_run_completed`) vs reset/validation friction.
 */
export const BlankCanvasEditor: React.FC<EditorSessionProps> = ({
  onValidRun,
  onResetOrError,
  runCount,
  firstRunTracked,
}) => {
  const [specText, setSpecText] = useState<string>('');
  const [executionMode, setExecutionMode] = useState<ExecutionMode>('dry-run');
  const [probeUrl, setProbeUrl] = useState<string>(LIVE_PROBE_TARGETS[0].url);
  const [isRunning, setIsRunning] = useState<boolean>(false);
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

  const parsedPreview = useMemo(() => validateSpecText(specText), [specText]);

  const httpPreview = useMemo(() => {
    if (!parsedPreview.valid || !parsedPreview.spec) {
      return null;
    }
    return formatHttpPreview(
      parsedPreview.spec,
      executionMode === 'live-http' ? probeUrl : undefined,
    );
  }, [parsedPreview, executionMode, probeUrl]);

  const handleSpecChange = (nextValue: string) => {
    lastActionWasResetRef.current = false;
    setSpecText(nextValue);
  };

  const handleRun = async () => {
    lastActionWasResetRef.current = false;
    setStatusNotice(null);
    const validation = validateSpecText(specText);
    if (!validation.valid || !validation.spec) {
      setErrors(validation.errors);
      setResult(null);
      onResetOrError('invalid_spec', `invalid_spec:${specText.trim()}:${validation.errors.join('|')}`);
      return;
    }

    setErrors([]);

    if (executionMode === 'dry-run') {
      const execution = runSchemaDryRun(validation.spec);
      setResult(execution);

      if (!execution.ok) {
        const msg = execution.errorMessage ?? 'Schema Dry-Run check failed.';
        setErrors([msg]);
        onResetOrError('runtime_error', `dry-run:${specText.trim()}:${msg}`);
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
      const execution = await executeLiveHttpProbe(validation.spec, {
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
    setSpecText('');
    setErrors([]);
    setResult(null);
    if (lastActionWasResetRef.current) {
      setStatusNotice('Blank canvas already clear.');
      return;
    }
    lastActionWasResetRef.current = true;
    setStatusNotice('Blank canvas cleared. Session reset event recorded.');
    onResetOrError('workspace_reset', `reset:${Date.now()}`);
  };

  return (
    <section className="main-workspace" data-testid="blank-canvas-editor">
      <div className="workspace-header-card">
        <div>
          <span className="mode-badge control">Control · Blank Canvas</span>
          <h2 className="workspace-heading">Author Your API Contract &amp; Prompt From Scratch</h2>
          <p className="workspace-description">
            Author a JSON API contract from the schema guide below, then verify via Schema Dry-Run or a real Live HTTP Probe.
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
            className="btn btn-primary"
            onClick={() => void handleRun()}
            disabled={isRunning}
            data-testid="run-spec-button"
          >
            <Play size={15} />
            {isRunning ? 'Probing...' : executionMode === 'live-http' ? 'Run Live Probe' : 'Run Spec'}
          </button>
        </div>
      </div>

      {executionMode === 'live-http' && (
        <div className="live-probe-bar" data-testid="live-probe-config-bar">
          <label className="live-probe-label" htmlFor="blank-probe-url">
            <Globe size={13} />
            Target Endpoint:
          </label>
          <input
            id="blank-probe-url"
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
            <span className="panel-title">
              <FileCode2 size={15} />
              Specification Editor (JSON)
            </span>
            <span className="panel-meta">
              {specText.length === 0 ? 'empty canvas' : `${specText.split('\n').length} lines · ${specText.length} chars`}
            </span>
          </div>
          <textarea
            className="spec-textarea"
            aria-label="API and prompt specification editor"
            data-testid="spec-editor-input"
            value={specText}
            onChange={(e) => handleSpecChange(e.target.value)}
            placeholder="Write your JSON API & prompt specification from scratch using the Schema Guide on the right..."
            spellCheck={false}
          />
        </div>

        <div className="panel">
          <div className="panel-header">
            <span className="panel-title">
              <BookOpen size={15} />
              Schema Guide &amp; Verification Output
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
                  Specification Validation Failed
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
                      {result.totalDurationMs} ms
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
                      response: result.responseBody,
                      assertions: result.assertions,
                    },
                    null,
                    2,
                  )}
                </pre>
              </div>
            ) : (
              <>
                <div className="empty-state" data-testid="empty-output-state">
                  <div style={{ fontWeight: 600, color: 'var(--text-secondary)', marginBottom: 4 }}>
                    Awaiting Specification
                  </div>
                  <div style={{ fontSize: 12.5, maxWidth: 360 }}>
                    No starter template is loaded in this canvas. Author a valid JSON spec using the required fields below, then choose Schema Dry-Run or Live HTTP Probe.
                  </div>
                </div>
                <ul className="schema-list">
                  <li className="schema-item">
                    <span className="schema-key">name</span>
                    <span className="schema-desc">Non-empty contract identifier string</span>
                  </li>
                  <li className="schema-item">
                    <span className="schema-key">endpoint.method &amp; path</span>
                    <span className="schema-desc">GET|POST|PUT|PATCH|DELETE + &quot;/...&quot; (+ optional baseUrl)</span>
                  </li>
                  <li className="schema-item">
                    <span className="schema-key">prompt.system</span>
                    <span className="schema-desc">Model system prompt instruction (&gt;= 4 chars)</span>
                  </li>
                  <li className="schema-item">
                    <span className="schema-key">payload &amp; assertions</span>
                    <span className="schema-desc">JSON body object + [&quot;status == 200&quot;, &quot;latency_ms &lt; 2500&quot;]</span>
                  </li>
                </ul>
                {httpPreview && (
                  <pre className="code-preview" style={{ borderRadius: 8, border: '1px solid var(--border-subtle)' }}>
                    {httpPreview}
                  </pre>
                )}
              </>
            )}
          </div>
        </div>
      </div>
    </section>
  );
};
