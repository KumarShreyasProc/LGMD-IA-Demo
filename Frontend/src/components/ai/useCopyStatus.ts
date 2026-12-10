import { useEffect, useState } from 'react';

export type CopyStatus = 'idle' | 'copied' | 'failed';

/** Runs a copy and reports it ('copied' / 'failed') for a moment before returning to 'idle'. */
export function useCopyStatus(): [CopyStatus, (copy: () => Promise<void>) => void] {
  const [status, setStatus] = useState<CopyStatus>('idle');
  useEffect(() => {
    if (status === 'idle') return;
    const t = setTimeout(() => setStatus('idle'), 1800);
    return () => clearTimeout(t);
  }, [status]);
  const run = (copy: () => Promise<void>) => {
    copy().then(() => setStatus('copied'), () => setStatus('failed'));
  };
  return [status, run];
}
