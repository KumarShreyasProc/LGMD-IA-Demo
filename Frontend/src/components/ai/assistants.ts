// The assistants in the AI drawer: how each one is presented and how a question reaches its backend.
import { api, type AIDashboardContext, type AIHistoryTurn, type AIReply } from '../../data/api';
import type { Chat, ChatMessage } from './useAIChats';

export type AssistantId = 'claude';

export interface StarterGroup { label: string; questions: string[] }

export interface Assistant {
  id: AssistantId;
  name: string;
  intro: string;
  starters: StarterGroup[];
  send: (question: string, chat: Chat, signal: AbortSignal, context: AIDashboardContext) => Promise<AIReply>;
}

const HISTORY_MESSAGES = 20;   // the last 10 question/answer pairs go back to Claude
const HISTORY_SQL_CHARS = 1500;

/**
 * Earlier turns of a Claude conversation as plain text. Each answer notes the queries it ran, so a
 * follow-up ("break that down by region") knows what was already looked at without resending results.
 */
function claudeHistory(messages: ChatMessage[]): AIHistoryTurn[] {
  return messages
    .filter((m) => !m.error)
    .slice(-HISTORY_MESSAGES)
    .map((m) => {
      if (m.role === 'user' || !m.queries?.length) return { role: m.role, content: m.text };
      const notes = m.queries.map((q) => {
        const sql = q.sql ? `\n${q.sql.slice(0, HISTORY_SQL_CHARS)}` : '';
        const outcome = q.error ? `failed: ${q.error}` : `${q.row_count ?? q.rows?.length ?? 0} rows`;
        return `- ${q.title ?? 'Query'} (${outcome})${sql}`;
      });
      return { role: 'assistant', content: `${m.text}\n\n[Queries run for this answer]\n${notes.join('\n')}` };
    });
}

export const ASSISTANTS: Record<AssistantId, Assistant> = {
  claude: {
    id: 'claude',
    name: 'Claude',
    intro: 'An analytics assistant for this dashboard. Claude reads the current filters and KPIs, and can query the warehouse to explain trends, compare segments and summarize results.',
    starters: [{ label: 'Try asking', questions: [
      'Summarize the KPIs for the current filters.',
      'Why did new patients written change last month?',
      'Compare therapy initiation rates across regions.',
    ] }],
    send: (question, chat, signal, context) => api.ai.claude({ question, history: claudeHistory(chat.messages), context }, signal),
  },
};

/**
 * Assistants offered in the header and drawer. None is shown for now: Claude's backend
 * (/api/ai/claude), API client and settings above stay in place; add 'claude' here to bring it back.
 */
export const SHOWN_ASSISTANTS: AssistantId[] = [];
