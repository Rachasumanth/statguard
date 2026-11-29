export type FailureReason = 'workspace_reset' | 'invalid_spec' | 'runtime_error';

export interface EditorSessionProps {
  onValidRun: (specName: string, detail?: string) => void;
  onResetOrError: (reason: FailureReason, signature?: string) => void;
  runCount: number;
  firstRunTracked: boolean;
}
