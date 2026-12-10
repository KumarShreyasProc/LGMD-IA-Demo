// One conversation per assistant, kept while the app is open (closing the drawer or switching
// assistants never clears them). "New conversation" replaces one assistant's chat and drops any
// answer still on its way for the old one.
import { useCallback, useRef, useState } from 'react';
import type { AIDashboardContext, AIQuery } from '../../data/api';
import { ASSISTANTS, type AssistantId } from './assistants';

export interface ChatMessage {
  id: string;
  role: 'user' | 'assistant';
  text: string;            // user: plain text; assistant: Markdown
  question?: string;       // assistant: the question it answers (e.g. whether a chart was asked for)
  queries?: AIQuery[];
  suggestions?: string[];
  error?: boolean;         // the request failed: `text` is the error
}

export interface Chat {
  id: string;                     // this browser's id for the conversation
  conversationId: string | null;  // the backend's id (Genie conversation), once it has one
  messages: ChatMessage[];
  loading: boolean;
}

let counter = 0;
const uid = () => `${Date.now().toString(36)}-${(counter++).toString(36)}`;
const newChat = (): Chat => ({ id: uid(), conversationId: null, messages: [], loading: false });

export function useAIChats() {
  const [chats, setChats] = useState<Record<AssistantId, Chat>>(() => ({ genie: newChat(), claude: newChat() }));
  const latest = useRef(chats);
  latest.current = chats;
  const inFlight = useRef<Partial<Record<AssistantId, AbortController>>>({});

  /** Updates an assistant's chat, unless it has since been replaced by a new conversation. */
  const update = (assistant: AssistantId, chatId: string, change: (chat: Chat) => Chat) =>
    setChats((all) => (all[assistant].id === chatId ? { ...all, [assistant]: change(all[assistant]) } : all));

  const send = useCallback(async (assistant: AssistantId, text: string, context: AIDashboardContext) => {
    const question = text.trim();
    const chat = latest.current[assistant];
    if (!question || inFlight.current[assistant]) return; // one question at a time per assistant
    const asked: ChatMessage = { id: uid(), role: 'user', text: question };
    update(assistant, chat.id, (c) => ({ ...c, loading: true, messages: [...c.messages, asked] }));

    const controller = new AbortController();
    inFlight.current[assistant] = controller;
    let reply: ChatMessage;
    let conversationId: string | null | undefined;
    try {
      const res = await ASSISTANTS[assistant].send(question, chat, controller.signal, context);
      conversationId = res.conversation_id;
      reply = {
        id: uid(), role: 'assistant', text: res.answer || '_No answer was returned._', question,
        queries: res.queries ?? [], suggestions: res.suggested_questions,
      };
    } catch (err) {
      if (controller.signal.aborted) return; // the conversation was reset
      reply = { id: uid(), role: 'assistant', error: true, text: err instanceof Error ? err.message : String(err) };
    } finally {
      if (inFlight.current[assistant] === controller) delete inFlight.current[assistant];
    }
    update(assistant, chat.id, (c) => ({
      ...c, loading: false, conversationId: conversationId ?? c.conversationId, messages: [...c.messages, reply],
    }));
  }, []);

  const reset = useCallback((assistant: AssistantId) => {
    inFlight.current[assistant]?.abort();
    setChats((all) => ({ ...all, [assistant]: newChat() }));
  }, []);

  return { chats, send, reset };
}
