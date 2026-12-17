import { useState } from 'react';
import { About } from './pages/About';
import { Summary } from './pages/Summary';
import { DetailedTable } from './pages/DetailedTable';
import { Charts } from './pages/Charts';
import { api, byName, formatValue, useApi } from './data/api';
import { forgetSavedState, useFilters } from './state/filters';
import { ErrorBoundary } from './components/ErrorBoundary';
import { AIChatDrawer } from './components/ai/AIChatDrawer';
import { AssistantIcon } from './components/ai/AssistantIcon';
import { ASSISTANTS, SHOWN_ASSISTANTS, type AssistantId } from './components/ai/assistants';

const PAGES = { About, Summary, 'Detailed Table View': DetailedTable, Charts } as const;
type PageName = keyof typeof PAGES;

/** When sample_data_attruby was last loaded (MAX(refresh_date)). */
function RefreshDate() {
  const refresh = useApi('refresh-date', () => api.kpis(['data_refresh_date']));
  const text = refresh.loading ? '…'
    : refresh.error ? 'unavailable'
    : formatValue(refresh.data?.values.data_refresh_date, byName(refresh.data?.fields).data_refresh_date) || '–';
  return <p className="refresh" title={refresh.error}>Refresh Date: <span>{text}</span></p>;
}

/** Resets the shared filters, source, fields and measures on every page to their defaults. */
function ClearAllFilters() {
  const { clearAll, isDefault } = useFilters();
  return (
    <button type="button" className="clear-all" disabled={isDefault} onClick={clearAll}
      title="Reset filters, source, fields and measures on every page">
      Clear all filters
    </button>
  );
}

export default function App() {
  const [page, setPage] = useState<PageName>('Summary');
  const [ai, setAi] = useState<{ open: boolean; active: AssistantId }>({ open: false, active: 'claude' });
  const Current = PAGES[page];
  // A header button opens the drawer on its assistant; clicking it again while showing closes it.
  const launch = (id: AssistantId) => setAi((s) => ({ open: !(s.open && s.active === id), active: id }));
  return (
    <div className="shell">
      <header className="top">
        <img className="brand" src="/bridgebio-logo.png" alt="BridgeBio" />
        <h1>Welgemda Insights Accelerator</h1>
        {SHOWN_ASSISTANTS.length > 0 && (
          <div className="ai-launch">
            {SHOWN_ASSISTANTS.map((id) => (
              <button key={id} type="button" aria-expanded={ai.open && ai.active === id} aria-controls="ai-drawer" onClick={() => launch(id)}>
                <AssistantIcon id={id} small /> <span className="ask">Ask </span>{ASSISTANTS[id].name}
              </button>
            ))}
          </div>
        )}
      </header>
      <div className="body">
        <aside className="side">
          <nav aria-label="Pages">
            {(Object.keys(PAGES) as PageName[]).map((p) => (
              <button key={p} type="button" className={`nav-btn ${page === p ? 'on' : ''}`} aria-current={page === p ? 'page' : undefined} onClick={() => setPage(p)}>
                {p}
              </button>
            ))}
          </nav>
          <ClearAllFilters />
          <RefreshDate />
        </aside>
        <main className="main">
          <ErrorBoundary what={`the ${page} page`} resetKey={page}
            actions={[{ label: 'Reset saved settings and reload', run: () => { forgetSavedState(); window.location.reload(); } }]}>
            <Current />
          </ErrorBoundary>
        </main>
      </div>
      <ErrorBoundary what="the AI assistant">
        <AIChatDrawer open={ai.open} page={page} active={ai.active}
          onSwitch={(id) => setAi({ open: true, active: id })} onClose={() => setAi((s) => ({ ...s, open: false }))} />
      </ErrorBoundary>
    </div>
  );
}
