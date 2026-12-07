import { forwardRef, type KeyboardEvent } from 'react';

const MAX_LENGTH = 4000;

/** Question box: Enter sends, Shift+Enter adds a new line. */
export const AIChatInput = forwardRef<HTMLTextAreaElement, {
  name: string; value: string; busy: boolean; onChange: (value: string) => void; onSend: () => void;
}>(function AIChatInput({ name, value, busy, onChange, onSend }, ref) {
  const canSend = !busy && value.trim().length > 0;
  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      if (canSend) onSend();
    }
  };
  const rows = Math.min(6, Math.max(2, value.split('\n').length));
  return (
    <form className="ai-input" onSubmit={(e) => { e.preventDefault(); if (canSend) onSend(); }}>
      <textarea ref={ref} rows={rows} maxLength={MAX_LENGTH} value={value} placeholder={`Ask ${name} a question…`}
        aria-label={`Question for ${name}`} onChange={(e) => onChange(e.target.value)} onKeyDown={onKeyDown} />
      <button type="submit" disabled={!canSend}>{busy ? 'Working…' : 'Send'}</button>
      <p className="muted ai-hint">Enter to send · Shift+Enter for a new line</p>
    </form>
  );
});
