import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import flagsmith from '@flagsmith/flagsmith';
import { FlagsmithProvider } from '@flagsmith/flagsmith/react';
import type { IFlagsmith, IInitConfig } from '@flagsmith/flagsmith/types';
import { OnboardingWorkspace } from './components/OnboardingWorkspace';
import { buildFlagsmithOptions } from './config/flagsmithConfig';
import {
  createObservedFetch,
  formatClockTime,
  ObservedFetchHandlers,
  TelemetryEventEntry,
  WireFlagsmithEvent,
} from './utils/telemetry';
import { getOrCreateVisitorId } from './utils/visitorId';

export interface AppProps {
  client?: IFlagsmith;
  initialVisitorId?: string;
  fetchImpl?: IInitConfig['fetch'];
}

const MAX_TELEMETRY_LOG = 40;

export const App: React.FC<AppProps> = ({ client, initialVisitorId, fetchImpl }) => {
  const [visitorId, setVisitorId] = useState<string>(
    () => initialVisitorId ?? getOrCreateVisitorId(),
  );
  // Keep FlagsmithProvider `options` identity frozen across visitor rotations so the provider
  // does not re-init; live rotations call `flagsmith.identify(nextVisitorId)` directly.
  const initialIdentityRef = useRef<string>(visitorId);
  const [telemetryEvents, setTelemetryEvents] = useState<TelemetryEventEntry[]>([]);
  const eventSeqRef = useRef<number>(0);
  const isMountedRef = useRef<boolean>(true);

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  const nextEventId = useCallback(() => {
    eventSeqRef.current += 1;
    return `ev_${eventSeqRef.current}`;
  }, []);

  const recordTelemetryEvent = useCallback(
    (entry: Omit<TelemetryEventEntry, 'id' | 'timestamp'>) => {
      if (!isMountedRef.current) return;
      const created: TelemetryEventEntry = {
        ...entry,
        id: nextEventId(),
        timestamp: formatClockTime(),
      };
      setTelemetryEvents((prev) => [...prev, created].slice(-MAX_TELEMETRY_LOG));
    },
    [nextEventId],
  );

  const handlersRef = useRef<ObservedFetchHandlers>({});
  handlersRef.current = {
    onEventsSending: (batch: WireFlagsmithEvent[]) => {
      if (!isMountedRef.current) return;
      setTelemetryEvents((prev) => {
        const next = [...prev];
        const claimed = new Set<number>();

        for (const wire of batch) {
          const targetId = wire.identifier ?? '';
          const matchIdx = next.findIndex(
            (item, idx) =>
              !claimed.has(idx) &&
              item.status === 'Pending' &&
              item.event === wire.event &&
              (!targetId || item.identifier === targetId),
          );
          if (matchIdx !== -1) {
            claimed.add(matchIdx);
            continue;
          }
          next.push({
            id: nextEventId(),
            timestamp: formatClockTime(
              typeof wire.timestamp === 'number' ? new Date(wire.timestamp) : new Date(),
            ),
            event: wire.event,
            identifier: targetId || initialIdentityRef.current,
            value: wire.value ?? undefined,
            metadata: wire.metadata ?? undefined,
            status: 'Pending',
            source: 'flagsmith',
          });
        }
        return next.slice(-MAX_TELEMETRY_LOG);
      });
    },
    onEventsFlushed: (batch: WireFlagsmithEvent[], httpStatus: number) => {
      if (!isMountedRef.current) return;
      setTelemetryEvents((prev) => {
        const next = [...prev];
        const claimed = new Set<number>();

        for (const wire of batch) {
          const targetId = wire.identifier ?? '';
          const matchIdx = next.findIndex(
            (item, idx) =>
              !claimed.has(idx) &&
              item.status === 'Pending' &&
              item.event === wire.event &&
              (!targetId || item.identifier === targetId),
          );
          if (matchIdx !== -1) {
            claimed.add(matchIdx);
            next[matchIdx] = {
              ...next[matchIdx],
              status: 'Flushed',
              httpStatus,
              note: undefined,
            };
          } else {
            next.push({
              id: nextEventId(),
              timestamp: formatClockTime(
                typeof wire.timestamp === 'number' ? new Date(wire.timestamp) : new Date(),
              ),
              event: wire.event,
              identifier: targetId || initialIdentityRef.current,
              value: wire.value ?? undefined,
              metadata: wire.metadata ?? undefined,
              status: 'Flushed',
              source: 'flagsmith',
              httpStatus,
            });
          }
        }
        return next.slice(-MAX_TELEMETRY_LOG);
      });
    },
    onEventsPending: (batch: WireFlagsmithEvent[], reason: string) => {
      if (!isMountedRef.current) return;
      setTelemetryEvents((prev) => {
        const next = [...prev];
        for (const wire of batch) {
          const targetId = wire.identifier ?? '';
          const matchIdx = next.findIndex(
            (item) =>
              item.status === 'Pending' &&
              item.event === wire.event &&
              (!targetId || item.identifier === targetId),
          );
          if (matchIdx !== -1) {
            next[matchIdx] = {
              ...next[matchIdx],
              note: `Flush queued (${reason})`,
            };
          }
        }
        return next;
      });
    },
  };

  const observedFetch = useMemo(
    () => createObservedFetch(fetchImpl, () => handlersRef.current),
    [fetchImpl],
  );

  const options = useMemo(
    () => buildFlagsmithOptions(initialIdentityRef.current, observedFetch),
    [observedFetch],
  );

  return (
    <FlagsmithProvider flagsmith={client ?? flagsmith} options={options}>
      <OnboardingWorkspace
        visitorId={visitorId}
        onVisitorIdChange={setVisitorId}
        telemetryEvents={telemetryEvents}
        onRecordTelemetryEvent={recordTelemetryEvent}
      />
    </FlagsmithProvider>
  );
};

export default App;
