import { useEffect, useState } from 'react';

/** A code block (SQL by default) with a Copy button. */
export function SQLCodeBlock({ code, language = 'SQL' }: { code: string; language?: string }) {
  const [status, setStatus] = useState<'idle' | 'copied' | 'failed'>('idle');
  useEffect(() => {
    if (status === 'idle') return;
    const t = setTimeout(() => setStatus('idle'), 1800);
    return () => clearTimeout(t);
  }, [status]);

  const copy = () => {
    if (!navigator.clipboard) return setStatus('failed');
    navigator.clipboard.writeText(code).then(() => setStatus('copied'), () => setStatus('failed'));
  };

  return (
    <div className="ai-code">
      <div className="ai-code-bar">
        <span>{language}</span>
        <button type="button" onClick={copy} aria-label={`Copy ${language}`}>
          {status === 'copied' ? 'Copied' : status === 'failed' ? 'Copy failed: select the text' : 'Copy'}
        </button>
      </div>
      <pre><code>{code}</code></pre>
    </div>
  );
}
