import { useEffect, useRef } from 'react';
import type { Assistant } from './assistants';
import type { Chat } from './useAIChats';
import { AIChatMessage } from './AIChatMessage';

/** The conversation, kept scrolled to the latest message; starter questions while it is empty. */
export function AIChatMessages({ assistant, chat, onAsk }: { assistant: Assistant; chat: Chat; onAsk: (question: string) => void }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [chat.messages.length, chat.loading, chat.id]);

  return (
    <div className="ai-messages" ref={ref} role="log" aria-live="polite" aria-busy={chat.loading}>
      {chat.messages.length === 0 && (
        <div className="ai-empty">
          <p>{assistant.intro}</p>
          {assistant.starters.map((group) => (
            <div key={group.label} className="ai-starters" role="group" aria-label={group.label}>
              <p className="ai-starters-label">{group.label}</p>
              <div className="ai-suggestions">
                {group.questions.map((s) => (
                  <button key={s} type="button" className="chip" onClick={() => onAsk(s)}>{s}</button>
                ))}
              </div>
            </div>
          ))}
        </div>
      )}
      {chat.messages.map((m) => <AIChatMessage key={m.id} message={m} onAsk={onAsk} canAsk={!chat.loading} />)}
      {chat.loading && (
        <div className="ai-msg assistant ai-typing">
          <span className="ai-dots" aria-hidden="true"><i /><i /><i /></span>
          {assistant.name} is working on it…
        </div>
      )}
    </div>
  );
}
