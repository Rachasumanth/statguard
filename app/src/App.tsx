import React, { useMemo, useState } from 'react';
import flagsmith from '@flagsmith/flagsmith';
import { FlagsmithProvider } from '@flagsmith/flagsmith/react';
import type { IFlagsmith, IInitConfig } from '@flagsmith/flagsmith/types';
import { OnboardingWorkspace } from './components/OnboardingWorkspace';
import { buildFlagsmithOptions } from './config/flagsmithConfig';
import { getOrCreateVisitorId } from './utils/visitorId';

export interface AppProps {
  client?: IFlagsmith;
  initialVisitorId?: string;
  fetchImpl?: IInitConfig['fetch'];
}

export const App: React.FC<AppProps> = ({ client, initialVisitorId, fetchImpl }) => {
  const [visitorId, setVisitorId] = useState<string>(
    () => initialVisitorId ?? getOrCreateVisitorId(),
  );

  const options = useMemo(
    () => buildFlagsmithOptions(visitorId, fetchImpl),
    [visitorId, fetchImpl],
  );

  return (
    <FlagsmithProvider flagsmith={client ?? flagsmith} options={options}>
      <OnboardingWorkspace visitorId={visitorId} onVisitorIdChange={setVisitorId} />
    </FlagsmithProvider>
  );
};

export default App;
