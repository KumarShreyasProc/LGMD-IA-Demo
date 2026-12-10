// The assistants in the AI drawer: how each one is presented and how a question reaches its backend.
import { api, type AIDashboardContext, type AIHistoryTurn, type AIReply } from '../../data/api';
import type { Chat, ChatMessage } from './useAIChats';

export type AssistantId = 'genie' | 'claude';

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
  genie: {
    id: 'genie',
    name: 'Genie',
    intro: 'Ask questions about the underlying datasets. Genie writes and runs the SQL in your Databricks Genie Space and shows the results as a table. Ask for a chart (e.g. "as a line chart") to see it plotted.',
    starters: [
      { label: 'Demand & trends', questions: [
        'Show a line chart of new patients written and new patients filled by enrollment month for the last 12 months.',
        'How many new patients were written each quarter, and how did that change versus the prior quarter?',
        'How many patients are currently on drug, and how many have discontinued?',
      ] },
      { label: 'Conversion', questions: [
        'What is the therapy initiation rate (initiated therapy / new patients written) by enrolling HCP region? Show it as a bar chart.',
        'What share of new patients written initiated paid therapy, excluding Free Trial programs, by enrollment quarter?',
        'What is the median number of days from enrollment to first fill, by enrollment quarter?',
      ] },
      { label: 'Access & payers', questions: [
        'What is the payer type mix of enrolled patients? Show it as a pie chart.',
        'Which 10 payers have the most enrolled patients, and what is the paid initiation rate for each?',
        'Which specialty pharmacies dispensed the most first paid fills?',
      ] },
      { label: 'Prescribers & geography', questions: [
        'Who are the top 10 enrolling HCPs by new patients written, with their specialty and territory?',
        'Which territories have the most patients filled? Show the top 15 as a bar chart.',
        'How are new patients written split across enrolling HCP segments and target status?',
      ] },
      { label: 'Persistence', questions: [
        'What is the breakdown of patients by current status and sub-status?',
        'What are the most common sub-statuses for discontinued patients?',
        'What are the average days between fills and total shipments per patient, by enrolling HCP region?',
      ] },
    ],
    send: (question, chat, signal) => api.ai.genie({ question, conversation_id: chat.conversationId }, signal),
  },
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
 * Assistants offered in the header and drawer. Claude is hidden for now: its backend
 * (/api/ai/claude), API client and settings above stay in place; add 'claude' here to bring it back.
 */
export const SHOWN_ASSISTANTS: AssistantId[] = ['genie'];
