import React from 'react';
import { RefreshCw } from 'lucide-react';

export interface StatusFooterProps {
  flagName: string | null;
  value: string;
  variant: string;
  source: string;
  visitorId: string;
  lastEvent: string | null;
  onNewVisitorId: () => void;
}

export const StatusFooter: React.FC<StatusFooterProps> = ({
  flagName,
  value,
  variant,
  source,
  visitorId,
  lastEvent,
  onNewVisitorId,
}) => {
  const sourceClass =
    source === 'SERVER'
      ? 'source-server'
      : source === 'DEFAULT_FLAGS'
        ? 'source-default'
        : '';

  return (
    <footer className="status-footer" data-testid="flagsmith-status-footer">
      <div className="status-footer-inner">
        <div className="footer-kv-group">
          <span className="footer-kv" data-testid="footer-flag">
            <span className="footer-kv-label">{flagName ? 'Flag:' : 'Mode:'}</span>
            <span className="footer-kv-value">{flagName ?? 'shipped'}</span>
          </span>
          <span className="footer-kv" data-testid="footer-value">
            <span className="footer-kv-label">Value:</span>
            <span className="footer-kv-value">{value}</span>
          </span>
          <span className="footer-kv" data-testid="footer-variant">
            <span className="footer-kv-label">Variant:</span>
            <span className="footer-kv-value">{variant}</span>
          </span>
          <span className="footer-kv" data-testid="footer-source">
            <span className="footer-kv-label">Source:</span>
            <span className={`footer-kv-value ${sourceClass}`}>{source}</span>
          </span>
          <span className="footer-kv" data-testid="footer-visitor-id">
            <span className="footer-kv-label">Visitor ID:</span>
            <span className="footer-kv-value">{visitorId}</span>
          </span>
          {lastEvent && (
            <span className="footer-kv" data-testid="footer-last-event">
              <span className="footer-kv-label">Last Event:</span>
              <span className="footer-kv-value">{lastEvent}</span>
            </span>
          )}
        </div>

        <div className="footer-actions">
          <span className="footer-note">
            {flagName
              ? 'Bucketed by Flagsmith from Visitor ID (?visitor_id=vis_... supported)'
              : 'Permanent shipped onboarding experience'}
          </span>
          <button
            type="button"
            className="btn btn-ghost btn-sm"
            onClick={onNewVisitorId}
            data-testid="new-visitor-id-button"
          >
            <RefreshCw size={13} />
            New Visitor ID
          </button>
        </div>
      </div>
    </footer>
  );
};
