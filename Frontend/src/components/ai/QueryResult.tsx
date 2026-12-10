import { useMemo, useState } from 'react';
import type { AIQuery } from '../../data/api';
import { DataTable, downloadCsv } from '../DataTable';
import { SQLCodeBlock } from './SQLCodeBlock';
import { QueryChart } from './QueryChart';
import { useCopyStatus } from './useCopyStatus';
import { chartSpec, copyTable, csvName, csvRows, display, isNumericKind, resultTable, wantsChart } from './resultTable';

const CopyIcon = () => (
  <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinejoin="round">
    <rect x="5.5" y="5.5" width="8" height="8.5" rx="1.2" /><path d="M10.5 5.5V3.2c0-.66-.54-1.2-1.2-1.2H3.2C2.54 2 2 2.54 2 3.2v6.6c0 .66.54 1.2 1.2 1.2h2.3" />
  </svg>
);
const CheckIcon = () => (
  <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
    <path d="M3 8.5l3.2 3L13 4.5" />
  </svg>
);
const DownloadIcon = () => (
  <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round">
    <path d="M8 2v8.5M4.5 7.2L8 10.7l3.5-3.5M2.5 13.5h11" />
  </svg>
);

/**
 * One query an assistant ran: its rows as a table (or a chart, shown first when the question asked
 * for one), with copy-to-clipboard and CSV download, and the SQL folded away below.
 */
export function QueryResult({ query, title, question }: { query: AIQuery; title: string; question?: string }) {
  const table = useMemo(() => resultTable(query), [query]);
  const chart = useMemo(() => (table ? chartSpec(table, question) : null), [table, question]);
  const [view, setView] = useState<'table' | 'chart'>(() => (chart && wantsChart(question) ? 'chart' : 'table'));
  const [copyStatus, runCopy] = useCopyStatus();
  const hasRows = !!table?.rows.length;

  let body = null;
  if (query.error) body = <p className="error">The query failed: {query.error}</p>;
  else if (table && !hasRows) body = <p className="muted">The query returned no rows.</p>;
  else if (table) {
    // Right-align the trailing run of numeric columns (DataTable aligns from one index onwards).
    let numericFrom = table.columns.length;
    while (numericFrom > 1 && isNumericKind(table.kinds[numericFrom - 1])) numericFrom--;
    const total = query.row_count ?? table.rows.length;
    body = (
      <div className="ai-results">
        {view === 'chart' && chart ? <QueryChart spec={chart} /> : (
          <DataTable columns={table.columns} rows={table.rows} pageSize={10} numericFrom={numericFrom}
            format={(v, i) => display(v, table.kinds[i], isNumericKind(table.kinds[i]) ? '' : '(Blank)')} />
        )}
        {total > table.rows.length ? (
          <p className="muted">Showing the first {table.rows.length.toLocaleString()} of {total.toLocaleString()} rows.</p>
        ) : query.truncated && (
          <p className="muted">Showing the first {table.rows.length.toLocaleString()} rows; the query returned more.</p>
        )}
      </div>
    );
  }

  const copyLabel = copyStatus === 'copied' ? 'Copied' : copyStatus === 'failed' ? 'Copy failed' : 'Copy table';
  return (
    <section className="ai-query">
      <div className="ai-query-head">
        <h4>{title}</h4>
        {hasRows && table && (
          <div className="ai-query-tools">
            {chart && (
              <div className="segmented ai-view" role="group" aria-label="Show results as">
                <button type="button" className={view === 'table' ? 'on' : ''} aria-pressed={view === 'table'} onClick={() => setView('table')}>Table</button>
                <button type="button" className={view === 'chart' ? 'on' : ''} aria-pressed={view === 'chart'} onClick={() => setView('chart')}>Chart</button>
              </div>
            )}
            <button type="button" className={`ai-tool ${copyStatus}`} onClick={() => runCopy(() => copyTable(table))}
              aria-label={copyLabel} title={copyStatus === 'idle' ? 'Copy table (pastes into Excel with borders)' : copyLabel}>
              {copyStatus === 'copied' ? <CheckIcon /> : <CopyIcon />}
            </button>
            <button type="button" className="ai-tool" onClick={() => downloadCsv(csvName(title), table.columns, csvRows(table))}
              aria-label="Download CSV" title="Download CSV">
              <DownloadIcon /><span>CSV</span>
            </button>
          </div>
        )}
      </div>
      {body}
      {query.sql && (
        <details className="ai-sql">
          <summary>View SQL</summary>
          <SQLCodeBlock code={query.sql} />
        </details>
      )}
    </section>
  );
}
