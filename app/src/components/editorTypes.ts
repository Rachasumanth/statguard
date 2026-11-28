export type FailureReason = 'workspace_reset' | 'invalid_spec' | 'runtime_error';

export interface EditorSessionProps {
  onValidRun: (specName: string) => void;
  onResetOrError: (reason: FailureReason) => void;
  runCount: number;
  firstRunTracked: boolean;
}
