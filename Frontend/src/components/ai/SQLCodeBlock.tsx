import { useCopyStatus } from './useCopyStatus';

/** A code block (SQL by default) with a Copy button. */
export function SQLCodeBlock({ code, language = 'SQL' }: { code: string; language?: string }) {
  const [status, run] = useCopyStatus();
  const copy = () => run(() => (navigator.clipboard ? navigator.clipboard.writeText(code) : Promise.reject()));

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
