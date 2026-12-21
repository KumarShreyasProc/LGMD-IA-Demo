import { useRef, useState } from 'react';
import { DATE_FILTERS, DETAIL_FILTER_GROUPS } from '../config/model';
import { api, byName, formatValue, slicerSearch, useApi, useDebounced, useFilterOptions, type Value } from '../data/api';
import { useFilters, pageFilters } from '../state/filters';
import { AppliedFilters } from '../components/AppliedFilters';
import { MultiSelect } from '../components/MultiSelect';
import { DateRange } from '../components/DateRange';
import { DataTable, type Sort } from '../components/DataTable';
import { Panel } from '../components/Panel';

// Patient-level columns (backend dimension → header shown in the Power BI page).
const COLUMNS: { id: string; label: string }[] = [
  { id: 'src_table', label: 'Source' },
  { id: 'new_ptnt_written', label: 'New Patients Written' },
  { id: 'new_ptnt_filled', label: 'New Patients Filled' },
  { id: 'crx_ptnt_id', label: 'crx_ptnt_id' },
  { id: 'ptnt_gndr', label: 'Patient Gender' },
  { id: 'ptnt_yob', label: 'Patient Year of Birth' },
  { id: 'ptnt_st', label: 'Patient State' },
  { id: 'ltst_sp_ptnt_id', label: 'Latest_SP_ptnt_id' },
  { id: 'previous_targeted_therapy', label: 'previous_targeted_therapy' },
  { id: 'current_status', label: 'current_status' },
  { id: 'initiated_therapy', label: 'initiated_therapy' },
  { id: 'initiated_paid_therapy', label: 'initiated_paid_therapy' },
  { id: 'first_fill_shipment_type', label: 'first_fill_shipment_type' },
  { id: 'enrolling_hcp_territory', label: 'enrolling_hcp_territory' },
];
const COLUMN_IDS = COLUMNS.map((c) => c.id);
const DEFAULT_COLUMNS = COLUMN_IDS.slice(0, 10);
const columnLabel = (id: string) => COLUMNS.find((c) => c.id === id)?.label ?? id;

const SLICERS = DETAIL_FILTER_GROUPS.flatMap((g) => g.filters);

// Total row: backend measure for each summable column.
const TOTALS: Record<string, string> = { new_ptnt_written: 'new_patients_written', new_ptnt_filled: 'new_patients_filled' };
const TIEBREAK = 'crx_ptnt_id'; // keeps rows in a stable order across pages

export function DetailedTable() {
  const [showFilters, setShowFilters] = useState(true);
  const [showColumns, setShowColumns] = useState(false);
  const [columns, setColumns] = useState<string[]>(DEFAULT_COLUMNS);
  const { state, update, setSelection, setDate } = useFilters();
  const { selections, dates, patientId } = state;

  // Shared filters this page has slicers for; the ID search is debounced so typing doesn't query per key.
  const idSearch = useDebounced(patientId);
  const { filters, applied, notApplied } = pageFilters({ ...state, patientId: idSearch }, 'detail');
  const key = JSON.stringify(filters);

  // The server sorts and pages: one page of rows per request, sorted by column id (not position,
  // since columns can be hidden). A change of filters, sort or page size goes back to the first page.
  const pageSize = showFilters ? 8 : 18;
  const [sort, setSort] = useState<{ id: string; dir: 1 | -1 } | null>(null);
  const [page, setPage] = useState({ key: '', index: 0 });
  const pageKey = JSON.stringify([key, sort, pageSize]);
  const pageIndex = page.key === pageKey ? page.index : 0;
  const orderBy = sort ? [`${sort.dir < 0 ? '-' : ''}${sort.id}`, ...(sort.id === TIEBREAK ? [] : [TIEBREAK])] : undefined;
  const request = { columns: COLUMN_IDS, filters, limit: pageSize, offset: pageIndex * pageSize, order_by: orderBy };
  const patients = useApi(`patients:${JSON.stringify(request)}`, () => api.patients(request));
  const totals = useApi(`patient-totals:${key}`, () => api.kpis(Object.values(TOTALS), filters));
  const options = useFilterOptions(SLICERS, filters);
  const [exporting, setExporting] = useState<{ busy: boolean; error?: string }>({ busy: false });

  // Keep the last page on screen while the next one loads, so the pager doesn't jump.
  const shown = useRef(patients.data);
  if (patients.data) shown.current = patients.data;
  const data = patients.data ?? (patients.loading ? shown.current : undefined);

  const meta = byName(data?.fields);
  const rows = data?.rows ?? [];
  const tableRows = rows.map((r) => columns.map((c) => r[c] ?? null));
  const format = (v: Value, i: number) => formatValue(v, meta[columns[i]]);
  const totalMeta = byName(totals.data?.fields);
  const total = columns.map((c, i) =>
    i === 0 ? 'Total' : TOTALS[c] && totals.data ? formatValue(totals.data.values[TOTALS[c]], totalMeta[TOTALS[c]]) : '');
  const headers = columns.map(columnLabel);
  const activeCount = applied.length;
  const tableSort: Sort = sort && columns.includes(sort.id) ? { col: columns.indexOf(sort.id), dir: sort.dir } : null;

  const exportCsv = async () => {
    setExporting({ busy: true });
    try {
      const blob = await api.patientsExport({ columns, filters, order_by: orderBy, labels: Object.fromEntries(columns.map((c) => [c, columnLabel(c)])) });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url; a.download = 'patient-detail.csv'; a.click();
      URL.revokeObjectURL(url);
      setExporting({ busy: false });
    } catch (err) {
      setExporting({ busy: false, error: err instanceof Error ? err.message : String(err) });
    }
  };

  return (
    <div className="page detail">
      <div className="toolbar">
        <button type="button" className="filter-btn" aria-expanded={showFilters} onClick={() => setShowFilters(!showFilters)}>
          {showFilters ? 'Hide filters' : `Show filters${activeCount ? ` (${activeCount} applied)` : ''}`}
        </button>
        <button type="button" className="filter-btn" aria-expanded={showColumns} onClick={() => setShowColumns(!showColumns)}>
          Choose columns
        </button>
        <span className="spacer" />
        <button type="button" className="export" disabled={!rows.length || !columns.length || exporting.busy}
          title="Downloads up to the first 10,000 patients for these filters" onClick={exportCsv}>
          {exporting.busy ? 'Exporting…' : 'Export CSV'}
        </button>
      </div>

      {showColumns && (
        <Panel title="Columns" className="columns-panel">
          <div className="column-grid">
            {COLUMNS.map((c) => (
              <label key={c.id} className="check">
                <input type="checkbox" checked={columns.includes(c.id)}
                  onChange={() => setColumns(columns.includes(c.id) ? columns.filter((x) => x !== c.id) : COLUMN_IDS.filter((x) => x === c.id || columns.includes(x)))} />
                {c.label}
              </label>
            ))}
          </div>
        </Panel>
      )}

      {showFilters && (
        <div className="detail-filters">
          <Panel title="Dates" className="span-2">
            <div className="filter-grid">
              {DATE_FILTERS.map((d) => (
                <DateRange key={d.id} label={d.label} value={dates[d.id] ?? { from: '', to: '' }} onChange={(r) => setDate(d.id, r)} />
              ))}
            </div>
          </Panel>
          {DETAIL_FILTER_GROUPS.map((g) => (
            <Panel key={g.title} title={g.title}>
              <div className="filter-grid">
                {g.filters.map((id) => (
                  <MultiSelect key={id} label={id} options={options.data?.[id] ?? []} loading={options.loading}
                    value={selections[id] ?? []} onChange={(v) => setSelection(id, v)} search={slicerSearch(id, filters)} />
                ))}
              </div>
            </Panel>
          ))}
          <Panel title="IDs">
            <label className="slicer">
              <span className="slicer-label">crx_ptnt_id</span>
              <input className="search" type="search" placeholder="Search patient ID" value={patientId} onChange={(e) => update({ patientId: e.target.value })} />
            </label>
          </Panel>
          {options.error && <p className="error span-2">Couldn't load filter values: {options.error}</p>}
        </div>
      )}

      <AppliedFilters applied={applied} notApplied={notApplied} />

      {columns.length === 0 ? (
        <section className="empty"><p><strong>No columns selected.</strong> Use “Choose columns” to add some.</p></section>
      ) : !data && patients.loading ? (
        <p className="muted pad">Loading patients…</p>
      ) : patients.error ? (
        <p className="error pad">Couldn't load patients: {patients.error}</p>
      ) : rows.length === 0 ? (
        <section className="empty"><p><strong>No patients match these filters.</strong> Remove a filter to see results.</p></section>
      ) : (
        <>
          <DataTable columns={headers} rows={tableRows} format={format} total={total} numericFrom={99} pageSize={pageSize}
            server={{
              total: data!.total, page: pageIndex, onPage: (index) => setPage({ key: pageKey, index }), sort: tableSort,
              onSort: (s) => setSort(s ? { id: columns[s.col], dir: s.dir } : null),
            }} />
          {data!.total > 10_000 && (
            <p className="muted">Export CSV includes the first 10,000 of {data!.total.toLocaleString()} patients. Add filters to narrow the list.</p>
          )}
          {exporting.error && <p className="error">{exporting.error}</p>}
          {totals.error && <p className="error">Couldn't load totals: {totals.error}</p>}
        </>
      )}
    </div>
  );
}
