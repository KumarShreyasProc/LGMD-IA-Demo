// The two assistants in the AI drawer: how each one is presented and how a question reaches its backend.
import { api, type AIDashboardContext, type AIHistoryTurn, type AIReply } from '../../data/api';
import type { Chat, ChatMessage } from './useAIChats';

export type AssistantId = 'genie' | 'claude';

export interface Assistant {
  id: AssistantId;
  name: string;
  intro: string;
  starters: string[];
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
  genie: {
    id: 'genie',
    name: 'Genie',
    intro: 'Ask questions about the underlying datasets. Genie writes and runs the SQL in your Databricks Genie Space and shows the query and its results.',
    starters: [
      'How many new patients were written each month this year?',
      'Which territories have the most patients filled?',
      'What is the payer type mix of enrolled patients?',
    ],
    send: (question, chat, signal) => api.ai.genie({ question, conversation_id: chat.conversationId }, signal),
  },
  claude: {
    id: 'claude',
    name: 'Claude',
    intro: 'An analytics assistant for this dashboard. Claude reads the current filters and KPIs, and can query the warehouse to explain trends, compare segments and summarize results.',
    starters: [
      'Summarize the KPIs for the current filters.',
      'Why did new patients written change last month?',
      'Compare therapy initiation rates across regions.',
    ],
    send: (question, chat, signal, context) => api.ai.claude({ question, history: claudeHistory(chat.messages), context }, signal),
  },
};

export const ASSISTANT_IDS = Object.keys(ASSISTANTS) as AssistantId[];
