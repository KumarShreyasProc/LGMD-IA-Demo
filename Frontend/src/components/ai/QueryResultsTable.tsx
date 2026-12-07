import type { AIQuery, Value } from '../../data/api';
import { DataTable } from '../DataTable';

const isNumeric = (v: Value) => v === null || typeof v === 'number';

/** Rows an assistant's query returned, in the dashboard's sortable, paged table. */
export function QueryResultsTable({ query }: { query: AIQuery }) {
  const columns = query.columns ?? Object.keys(query.rows?.[0] ?? {});
  const rows = (query.rows ?? []).map((r) => columns.map((c) => r[c] ?? null));
  if (!columns.length) return null;
  if (!rows.length) return <p className="muted">The query returned no rows.</p>;

  // Right-align the trailing run of numeric columns (DataTable aligns from one index onwards).
  let numericFrom = columns.length;
  while (numericFrom > 1 && rows.every((r) => isNumeric(r[numericFrom - 1]))) numericFrom--;

  const total = query.row_count ?? rows.length;
  return (
    <div className="ai-results">
      <DataTable columns={columns} rows={rows} pageSize={10} numericFrom={numericFrom} />
      {total > rows.length ? (
        <p className="muted">Showing the first {rows.length.toLocaleString()} of {total.toLocaleString()} rows.</p>
      ) : query.truncated && (
        <p className="muted">Showing the first {rows.length.toLocaleString()} rows; the query returned more.</p>
      )}
    </div>
  );
}
