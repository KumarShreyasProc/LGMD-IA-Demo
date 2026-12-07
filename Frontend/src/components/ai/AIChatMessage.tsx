import type { ChatMessage } from './useAIChats';
import { Markdown } from './Markdown';
import { SQLCodeBlock } from './SQLCodeBlock';
import { QueryResultsTable } from './QueryResultsTable';

/** One message: the user's question, an answer (with any SQL and results), or an error. */
export function AIChatMessage({ message, onAsk, canAsk }: {
  message: ChatMessage; onAsk: (question: string) => void; canAsk: boolean;
}) {
  if (message.role === 'user') return <div className="ai-msg user">{message.text}</div>;
  if (message.error) {
    return (
      <div className="ai-msg error" role="alert">
        <strong>Something went wrong.</strong> {message.text}
      </div>
    );
  }
  return (
    <div className="ai-msg assistant">
      <Markdown text={message.text} />
      {message.queries?.map((q, i) => (
        <section key={i} className="ai-query">
          <h4>{q.title ?? (message.queries!.length > 1 ? `Query ${i + 1}` : 'Query')}</h4>
          {q.sql && <SQLCodeBlock code={q.sql} />}
          {q.error ? <p className="error">The query failed: {q.error}</p> : <QueryResultsTable query={q} />}
        </section>
      ))}
      {!!message.suggestions?.length && (
        <div className="ai-suggestions" aria-label="Suggested follow-up questions">
          {message.suggestions.map((s) => (
            <button key={s} type="button" className="chip" disabled={!canAsk} onClick={() => onAsk(s)}>{s}</button>
          ))}
        </div>
      )}
    </div>
  );
}
