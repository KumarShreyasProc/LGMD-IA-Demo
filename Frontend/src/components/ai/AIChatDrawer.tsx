// Right-hand drawer for the AI assistants (SHOWN_ASSISTANTS). It stays mounted while the app is open, so
// conversations and unsent drafts survive closing it and switching assistants. It is not modal: the
// dashboard behind it keeps working.
import { useEffect, useId, useRef, useState } from 'react';
import type { PageId } from '../../config/model';
import type { AIDashboardContext } from '../../data/api';
import { pageFilters, useFilters } from '../../state/filters';
import { ASSISTANTS, SHOWN_ASSISTANTS, type AssistantId } from './assistants';
import { useAIChats } from './useAIChats';
import { AIChatMessages } from './AIChatMessages';
import { AIChatInput } from './AIChatInput';
import { AssistantIcon } from './AssistantIcon';

// Dashboard page name -> the page id its filters are kept under (About has no filters).
const PAGE_IDS: Record<string, PageId | undefined> = { Summary: 'summary', 'Detailed Table View': 'detail', Charts: 'charts' };

/**
 * What the dashboard shows right now, read from the shared filter store when a question is sent, so
 * Claude always gets the current page, its applied filters and (on Summary) the selected fields/measures.
 */
function useDashboardContext(page: string): () => AIDashboardContext {
  const { state } = useFilters();
  return () => {
    const id = PAGE_IDS[page];
    const { filters, applied, notApplied } = id ? pageFilters(state, id) : { filters: {}, applied: [], notApplied: [] };
    const summary = id === 'summary';
    return {
      page, filters, applied, not_applied: notApplied,
      fields: summary ? state.fields : [], measures: summary ? state.measures : [],
    };
  };
}

export function AIChatDrawer({ open, page, active, onSwitch, onClose }: {
  open: boolean; page: string; active: AssistantId; onSwitch: (id: AssistantId) => void; onClose: () => void;
}) {
  const { chats, send, reset } = useAIChats();
  const dashboardContext = useDashboardContext(page);
  const [drafts, setDrafts] = useState<Record<AssistantId, string>>({ genie: '', claude: '' });
  const input = useRef<HTMLTextAreaElement>(null);
  const opener = useRef<Element | null>(null);
  const headingId = useId();
  const close = useRef(onClose);
  close.current = onClose;

  // Escape closes; focus moves to the question box on open/switch and back to the opener on close.
  useEffect(() => {
    if (!open) return;
    opener.current = document.activeElement;
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') close.current(); };
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('keydown', onKey);
      if (opener.current instanceof HTMLElement) opener.current.focus();
    };
  }, [open]);
  useEffect(() => { if (open) input.current?.focus(); }, [open, active]);

  const assistant = ASSISTANTS[active];
  const chat = chats[active];
  const ask = (question: string) => {
    send(active, question, dashboardContext());
    setDrafts((d) => ({ ...d, [active]: '' }));
  };

  return (
    <aside id="ai-drawer" className={`ai-drawer ${open ? 'open' : ''}`} role="dialog" aria-modal="false" aria-labelledby={headingId} aria-hidden={!open}>
      <header className="ai-head">
        <AssistantIcon id={active} />
        <h2 id={headingId}>Ask {assistant.name}</h2>
        <button type="button" className="ai-new" onClick={() => { reset(active); input.current?.focus(); }}
          disabled={!chat.messages.length && !chat.loading} title={`Start a new ${assistant.name} conversation`}>
          New conversation
        </button>
        <button type="button" className="ai-close" aria-label="Close assistant" onClick={onClose}>✕</button>
      </header>
      {SHOWN_ASSISTANTS.length > 1 && (
        <div className="ai-tabs segmented" role="tablist" aria-label="Assistant">
          {SHOWN_ASSISTANTS.map((id) => (
            <button key={id} type="button" role="tab" aria-selected={id === active} className={id === active ? 'on' : ''} onClick={() => onSwitch(id)}>
              <AssistantIcon id={id} small /> {ASSISTANTS[id].name}
              {chats[id].loading && id !== active && <span className="ai-tab-busy" title="Working on an answer" />}
            </button>
          ))}
        </div>
      )}
      <AIChatMessages assistant={assistant} chat={chat} onAsk={ask} />
      <AIChatInput ref={input} name={assistant.name} value={drafts[active]} busy={chat.loading}
        onChange={(v) => setDrafts((d) => ({ ...d, [active]: v }))} onSend={() => ask(drafts[active])} />
    </aside>
  );
}
