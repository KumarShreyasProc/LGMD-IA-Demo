import type { AssistantId } from './assistants';

/** Genie: a sparkle. Claude: a chat bubble with a chart. Plain icons in the dashboard's style. */
export function AssistantIcon({ id, small = false }: { id: AssistantId; small?: boolean }) {
  const size = small ? 14 : 20;
  return (
    <svg className="ai-icon" viewBox="0 0 20 20" width={size} height={size} aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinejoin="round" strokeLinecap="round">
      {id === 'genie'
        ? <><path d="M10 2.5l1.7 4.6 4.8 1.6-4.8 1.7L10 15l-1.7-4.6L3.5 8.7l4.8-1.6z" /><path d="M15.5 13.5l.6 1.6 1.6.6-1.6.6-.6 1.6-.6-1.6-1.6-.6 1.6-.6z" /></>
        : <><path d="M3 4.5h14v9H8l-4 3v-3H3z" /><path d="M7 11V9M10 11V7M13 11V8.5" /></>}
    </svg>
  );
}
