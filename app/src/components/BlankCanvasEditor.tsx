// @statguard-flag-only-for: blank_canvas
import React, { useState } from 'react';
import { AlertTriangle, BookOpen, CheckCircle2, FileCode2, Play, RotateCcw } from 'lucide-react';
import {
  ExecutionResult,
  formatHttpPreview,
  simulateSpecExecution,
  validateSpecText,
} from '../utils/specRunner';
import type { EditorSessionProps } from './editorTypes';

const SCHEMA_PLACEHOLDER = `{
  "name": "my-api-spec",
  "endpoint": { "method": "POST", "path": "/v1/webhooks/order" },
  "prompt": { "system": "Validate incoming event payload and summarize intent." },
  "payload": { "order_id": "ord_101" },
  "assertions": ["status == 200", "body.verified == true"]
}`;

export const BlankCanvasEditor: React.FC<EditorSessionProps> = ({
  onValidRun,
  onResetOrError,
  runCount,
  firstRunTracked,
}) => {
  const [specText, setSpecText] = useState<string>('');
  const [errors, setErrors] = useState<string[]>([]);
  const [result, setResult] = useState<ExecutionResult | null>(null);
  const [statusNotice, setStatusNotice] = useState<string | null>(null);

  const handleRun = () => {
    setStatusNotice(null);
    const validation = validateSpecText(specText);
    if (!validation.valid || !validation.spec) {
      setErrors(validation.errors);
      setResult(null);
      onResetOrError('invalid_spec');
      return;
    }

    setErrors([]);
    const execution = simulateSpecExecution(validation.spec);
    setResult(execution);

    if (!execution.ok) {
      setErrors([execution.errorMessage ?? 'Spec execution failed.']);
      onResetOrError('runtime_error');
      return;
    }

    onValidRun(execution.specName);
  };

  const handleReset = () => {
    setSpecText('');
    setErrors([]);
    setResult(null);
    setStatusNotice('Blank canvas cleared. Session reset event recorded.');
    onResetOrError('workspace_reset');
  };

  const parsedPreview = validateSpecText(specText);

  return (
    <section className="main-workspace" data-testid="blank-canvas-editor">
      <div className="workspace-header-card">
        <div>
          <span className="mode-badge control">Control · Blank Canvas</span>
          <h2 className="workspace-heading">Author Your Prompt &amp; API Spec From Scratch</h2>
          <p className="workspace-description">
            Write a JSON request and system prompt contract in the editor, then validate and execute against the simulator.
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
            className="btn btn-primary"
            onClick={handleRun}
            data-testid="run-spec-button"
          >
            <Play size={15} />
            Run Spec
          </button>
        </div>
      </div>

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
            onChange={(e) => setSpecText(e.target.value)}
            placeholder={SCHEMA_PLACEHOLDER}
            spellCheck={false}
          />
        </div>

        <div className="panel">
          <div className="panel-header">
            <span className="panel-title">
              <BookOpen size={15} />
              Schema Guide &amp; Execution Output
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
                      {result.ok ? `HTTP ${result.statusCode} OK · ${result.specName}` : `HTTP ${result.statusCode} Error`}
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
                        <span>{step.label}</span>
                      </span>
                      <span className="panel-meta">{step.durationMs}ms</span>
                    </div>
                  ))}
                </div>
                <pre className="code-preview" style={{ borderRadius: 8, border: '1px solid var(--border-subtle)' }}>
                  {JSON.stringify(result.responseBody, null, 2)}
                </pre>
              </div>
            ) : (
              <>
                <div className="empty-state" data-testid="empty-output-state">
                  <div style={{ fontWeight: 600, color: 'var(--text-secondary)', marginBottom: 4 }}>
                    Awaiting Specification
                  </div>
                  <div style={{ fontSize: 12.5, maxWidth: 340 }}>
                    No starter template is loaded in this canvas. Author a valid JSON spec using the fields below, then click Run Spec.
                  </div>
                </div>
                <ul className="schema-list">
                  <li className="schema-item">
                    <span className="schema-key">name</span>
                    <span className="schema-desc">Non-empty identifier string</span>
                  </li>
                  <li className="schema-item">
                    <span className="schema-key">endpoint.method &amp; path</span>
                    <span className="schema-desc">GET|POST|PUT|PATCH|DELETE + &quot;/...&quot;</span>
                  </li>
                  <li className="schema-item">
                    <span className="schema-key">prompt.system</span>
                    <span className="schema-desc">Model system prompt instruction</span>
                  </li>
                  <li className="schema-item">
                    <span className="schema-key">payload</span>
                    <span className="schema-desc">JSON request body object</span>
                  </li>
                </ul>
                {parsedPreview.valid && parsedPreview.spec && (
                  <pre className="code-preview" style={{ borderRadius: 8, border: '1px solid var(--border-subtle)' }}>
                    {formatHttpPreview(parsedPreview.spec)}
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
