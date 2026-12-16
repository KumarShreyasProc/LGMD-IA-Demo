import type { AssistantId } from './assistants';

/** Claude: a chat bubble with a chart. A plain icon in the dashboard's style. */
export function AssistantIcon({ small = false }: { id: AssistantId; small?: boolean }) {
  const size = small ? 14 : 20;
  return (
    <svg className="ai-icon" viewBox="0 0 20 20" width={size} height={size} aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinejoin="round" strokeLinecap="round">
      <path d="M3 4.5h14v9H8l-4 3v-3H3z" /><path d="M7 11V9M10 11V7M13 11V8.5" />
    </svg>
  );
}
