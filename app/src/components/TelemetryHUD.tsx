import React, { useEffect, useRef, useState } from 'react';
import { Activity, ChevronDown, ChevronUp, Eye, Radio, RefreshCw, ShieldAlert } from 'lucide-react';
import type { FlagsmithConnectionLabel } from '../config/flagsmithConfig';
import { formatEventMetadata, TelemetryEventEntry } from '../utils/telemetry';

/**
 * Live Flagsmith Telemetry HUD (Track 01 Observability & Non-Tracking Judge Preview).
 *
 * Surfaces Flagsmith connection target, active bucketing identity, non-tracking
 * `?variant=` override controls, and a bounded chronological stream of `$flag_exposure`
 * + `trackEvent()` flush states observed directly on the Flagsmith fetch wire.
 */
export interface TelemetryHUDProps {
  connectionLabel: FlagsmithConnectionLabel;
  apiUrl: string;
  flagName: string | null;
  value: string;
  variant: string;
  source: string;
  visitorId: string;
  events: TelemetryEventEntry[];
  onNewVisitorId: () => void;
  availableVariants?: readonly string[];
  previewVariant?: string | null;
  onSelectPreview?: (variant: string | null) => void;
}

export const TelemetryHUD: React.FC<TelemetryHUDProps> = ({
  connectionLabel,
  apiUrl,
  flagName,
  value,
  variant,
  source,
  visitorId,
  events,
  onNewVisitorId,
  availableVariants,
  previewVariant = null,
  onSelectPreview,
}) => {
  const [expanded, setExpanded] = useState<boolean>(true);
  const eventLogRef = useRef<HTMLDivElement | null>(null);
  const isPreviewOverride = previewVariant !== null;

  // Keep the latest chronological Flagsmith/preview event visible inside the bounded scroll container.
  useEffect(() => {
    if (!expanded || !eventLogRef.current) {
      return;
    }
    eventLogRef.current.scrollTop = eventLogRef.current.scrollHeight;
  }, [events.length, expanded]);

  const connectionBadgeClass =
    connectionLabel === 'Fallback Default'
      ? 'hud-badge warn'
      : connectionLabel === 'Cloud edge.api.flagsmith.com'
        ? 'hud-badge live'
        : 'hud-badge oss';

  const flushedCount = events.filter((e) => e.status === 'Flushed').length;
  const pendingCount = events.filter((e) => e.status === 'Pending').length;

  return (
    <section
      className={`telemetry-hud ${isPreviewOverride ? 'preview-active' : ''}`}
      aria-label="Live Flagsmith Experiment Telemetry HUD"
      data-testid="flagsmith-telemetry-hud"
    >
      <div className="telemetry-hud-bar">
        <div className="telemetry-hud-bar-left">
          <span className="hud-title">
            <Radio size={14} />
            Live Flagsmith Telemetry HUD
          </span>
          <span className={connectionBadgeClass} data-testid="hud-connection-label">
            <span className="hud-dot" />
            {connectionLabel}
          </span>
          <span className="hud-chip" data-testid="hud-flag-key">
            Flag: <strong>{flagName ?? 'shipped'}</strong>
          </span>
          <span className="hud-chip" data-testid="hud-variation">
            Variation: <strong>{value}</strong>
            {variant && variant !== value ? ` (${variant})` : ''}
          </span>
          <span className="hud-chip" data-testid="hud-eval-source">
            Source: <strong>{source}</strong>
          </span>
          {isPreviewOverride && (
            <span className="hud-preview-pill" data-testid="preview-override-pill">
              <Eye size={12} />
              PREVIEW OVERRIDE (non-tracking)
            </span>
          )}
        </div>

        <div className="telemetry-hud-bar-right">
          <span className="hud-chip" data-testid="hud-event-counts">
            <Activity size={12} />
            {events.length} events ({flushedCount} Flushed{pendingCount > 0 ? ` · ${pendingCount} Pending` : ''})
          </span>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={() => setExpanded((prev) => !prev)}
            aria-expanded={expanded}
            data-testid="toggle-telemetry-hud"
          >
            {expanded ? <ChevronUp size={14} /> : <ChevronDown size={14} />}
            {expanded ? 'Collapse' : 'Expand'}
          </button>
        </div>
      </div>

      {expanded && (
        <div className="telemetry-hud-body" data-testid="telemetry-hud-body">
          <div className="hud-grid">
            <div className="hud-card">
              <div className="hud-card-label">Flagsmith Bucketing &amp; Connection</div>
              <div className="hud-kv-list">
                <div className="hud-kv-row">
                  <span className="hud-kv-k">Endpoint</span>
                  <span className="hud-kv-v" title={apiUrl}>
                    {connectionLabel === 'Fallback Default' ? `Fallback (${apiUrl})` : apiUrl}
                  </span>
                </div>
                <div className="hud-kv-row">
                  <span className="hud-kv-k">Visitor ID</span>
                  <span className="hud-kv-v hud-visitor-row">
                    <span data-testid="hud-visitor-id">{visitorId}</span>
                    <button
                      type="button"
                      className="btn btn-ghost btn-xs"
                      onClick={onNewVisitorId}
                      data-testid="hud-new-visitor-btn"
                      title="Rotate Visitor ID and re-bucket via Flagsmith identify()"
                    >
                      <RefreshCw size={11} />
                      Rotate
                    </button>
                  </span>
                </div>
                <div className="hud-kv-row">
                  <span className="hud-kv-k">Eval Mode</span>
                  <span className="hud-kv-v">
                    {isPreviewOverride
                      ? `Previewing "${previewVariant}" (Flagsmith events suppressed)`
                      : `Live Flagsmith (${source})`}
                  </span>
                </div>
              </div>
            </div>

            {onSelectPreview && availableVariants && availableVariants.length > 0 && (
              <div className="hud-card">
                <div className="hud-card-label">1-Click Variant Preview (?variant=)</div>
                <div className="preview-btn-group" role="group" aria-label="1-Click Variant Preview">
                  <button
                    type="button"
                    className={`preview-btn ${previewVariant === null ? 'active live' : ''}`}
                    onClick={() => onSelectPreview(null)}
                    data-testid="preview-live-btn"
                  >
                    Live Flagsmith
                  </button>
                  {availableVariants.map((variantOption) => (
                    <button
                      key={variantOption}
                      type="button"
                      className={`preview-btn ${previewVariant === variantOption ? 'active override' : ''}`}
                      onClick={() => onSelectPreview(variantOption)}
                      data-testid={`preview-${variantOption}-btn`}
                    >
                      {variantOption}
                    </button>
                  ))}
                </div>
                <p className="hud-preview-note">
                  {isPreviewOverride ? (
                    <span className="hud-preview-warn">
                      <ShieldAlert size={12} />
                      PREVIEW OVERRIDE (non-tracking): exposures &amp; conversions will not pollute experiment data.
                    </span>
                  ) : (
                    'Inspect both arms instantly via ?variant= without random UUID rerolls, or stay on Live Flagsmith for real bucketing.'
                  )}
                </p>
              </div>
            )}

            <div className="hud-card hud-card-events">
              <div className="hud-card-label">
                Live Chronological Event Log ($flag_exposure &amp; Conversions)
              </div>
              {events.length === 0 ? (
                <div className="hud-events-empty" data-testid="telemetry-events-empty">
                  Awaiting Flagsmith $flag_exposure or trackEvent() calls...
                </div>
              ) : (
                <div ref={eventLogRef} className="hud-event-list" data-testid="telemetry-event-log">
                  {events.map((entry) => (
                    <div key={entry.id} className="hud-event-row" data-testid="telemetry-event-row">
                      <span className="hud-ev-time">{entry.timestamp}</span>
                      <span
                        className={`hud-ev-name ${
                          entry.event === '$flag_exposure'
                            ? 'exposure'
                            : entry.event === 'first_run_completed'
                              ? 'conversion'
                              : 'guardrail'
                        }`}
                      >
                        {entry.event}
                      </span>
                      <span className="hud-ev-meta" title={entry.note}>
                        {entry.value ? `value=${entry.value} · ` : ''}
                        {formatEventMetadata(entry.metadata)}
                      </span>
                      <span
                        className={`hud-ev-status ${
                          entry.status === 'Flushed'
                            ? 'flushed'
                            : entry.status === 'Preview Only'
                              ? 'preview'
                              : 'pending'
                        }`}
                        title={entry.note}
                      >
                        {entry.status}
                        {entry.httpStatus ? ` (${entry.httpStatus})` : ''}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </section>
  );
};
