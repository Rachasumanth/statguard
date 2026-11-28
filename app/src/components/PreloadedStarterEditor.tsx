// @statguard-flag-only-for: preloaded_starter
import React, { useMemo, useState } from 'react';
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Code2,
  Play,
  RotateCcw,
  Sparkles,
  Terminal,
} from 'lucide-react';
import {
  DEFAULT_STARTER_SPEC_TEXT,
  ExecutionResult,
  formatHttpPreview,
  simulateSpecExecution,
  STARTER_PRESETS,
  StarterPreset,
  validateSpecText,
} from '../utils/specRunner';
import type { EditorSessionProps } from './editorTypes';

type LeftTab = 'spec' | 'payload' | 'http';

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
  const [leftTab, setLeftTab] = useState<LeftTab>('spec');
  const [errors, setErrors] = useState<string[]>([]);
  const [result, setResult] = useState<ExecutionResult | null>(null);
  const [statusNotice, setStatusNotice] = useState<string | null>(null);

  const validation = useMemo(() => validateSpecText(specText), [specText]);

  const httpPreview = useMemo(() => {
    if (!validation.valid || !validation.spec) {
      return '// Fix specification JSON to render live HTTP request envelope';
    }
    return formatHttpPreview(validation.spec);
  }, [validation]);

  const compiledPromptPreview = useMemo(() => {
    if (!validation.valid || !validation.spec) {
      return null;
    }
    const { prompt, endpoint } = validation.spec;
    return `MODEL: ${prompt.model ?? 'gpt-4.1-mini'} (temp=${prompt.temperature ?? 0.1})\nROUTE: ${endpoint.method} ${endpoint.path}\nSYSTEM: ${prompt.system}`;
  }, [validation]);

  const selectPreset = (preset: StarterPreset) => {
    setActivePresetId(preset.id);
    setSpecText(JSON.stringify(preset.spec, null, 2));
    setPayloadText(JSON.stringify(preset.spec.payload ?? {}, null, 2));
    setErrors([]);
    setResult(null);
    setStatusNotice(`Loaded "${preset.label}" starter spec.`);
  };

  const handleSpecTextChange = (nextText: string) => {
    setSpecText(nextText);
    const parsed = validateSpecText(nextText);
    if (parsed.valid && parsed.spec?.payload) {
      setPayloadText(JSON.stringify(parsed.spec.payload, null, 2));
    }
  };

  const handlePayloadChange = (nextPayloadText: string) => {
    setPayloadText(nextPayloadText);
    try {
      const nextPayloadObj = JSON.parse(nextPayloadText);
      if (typeof nextPayloadObj === 'object' && nextPayloadObj !== null && !Array.isArray(nextPayloadObj)) {
        const current = JSON.parse(specText) as Record<string, unknown>;
        current.payload = nextPayloadObj;
        setSpecText(JSON.stringify(current, null, 2));
        setErrors([]);
      }
    } catch {
      // Allow incremental typing inside payload editor without clobbering specText
    }
  };

  const handleRun = () => {
    setStatusNotice(null);
    let textToValidate = specText;

    if (leftTab === 'payload') {
      try {
        const parsedPayload = JSON.parse(payloadText);
        if (typeof parsedPayload !== 'object' || parsedPayload === null || Array.isArray(parsedPayload)) {
          setErrors(['Payload must be a JSON object.']);
          setResult(null);
          onResetOrError('invalid_spec');
          return;
        }
        const currentSpec = JSON.parse(specText) as Record<string, unknown>;
        currentSpec.payload = parsedPayload;
        textToValidate = JSON.stringify(currentSpec, null, 2);
        setSpecText(textToValidate);
      } catch (err) {
        const message = err instanceof Error ? err.message : 'Invalid payload JSON';
        setErrors([`Payload JSON parse error: ${message}`]);
        setResult(null);
        onResetOrError('invalid_spec');
        return;
      }
    }

    const checked = validateSpecText(textToValidate);
    if (!checked.valid || !checked.spec) {
      setErrors(checked.errors);
      setResult(null);
      onResetOrError('invalid_spec');
      return;
    }

    setErrors([]);
    const execution = simulateSpecExecution(checked.spec);
    setResult(execution);

    if (!execution.ok) {
      setErrors([execution.errorMessage ?? 'Spec execution failed.']);
      onResetOrError('runtime_error');
      return;
    }

    onValidRun(execution.specName);
  };

  const handleReset = () => {
    const preset = STARTER_PRESETS.find((item) => item.id === activePresetId) ?? STARTER_PRESETS[0];
    setSpecText(JSON.stringify(preset.spec, null, 2));
    setPayloadText(JSON.stringify(preset.spec.payload ?? {}, null, 2));
    setErrors([]);
    setResult(null);
    setStatusNotice('Workspace reset to starter template. Session reset event recorded.');
    onResetOrError('workspace_reset');
  };

  return (
    <section className="main-workspace" data-testid="preloaded-starter-editor">
      <div className="workspace-header-card treatment">
        <div>
          <span className="mode-badge treatment">
            <Sparkles size={12} />
            Preloaded Interactive Starter
          </span>
          <h2 className="workspace-heading">Runnable Webhook &amp; Prompt Spec Ready to Execute</h2>
          <p className="workspace-description">
            Edit the pre-populated JSON spec or webhook payload, inspect the live HTTP + prompt envelope, and run a simulated execution trace.
          </p>
        </div>
        <div className="workspace-actions">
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
            onClick={handleRun}
            data-testid="run-spec-button"
          >
            <Play size={15} />
            Run Spec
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
            <Code2 size={13} />
            <span>{preset.label}</span>
          </button>
        ))}
      </div>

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
              Live Preview &amp; Execution Simulator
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
                      {result.ok ? `HTTP ${result.statusCode} OK · ${result.specName}` : `HTTP ${result.statusCode} Failed`}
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
                    Ready to Execute — Click &ldquo;Run Spec&rdquo; to simulate trace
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
                    LIVE HTTP REQUEST PREVIEW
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
