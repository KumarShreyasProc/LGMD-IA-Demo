// Data access layer: every visual reads from the FastAPI backend under /api.
// URLs are relative, so the same build works locally and on Databricks Apps.
import { useEffect, useState } from 'react';

export type Value = string | number | boolean | null;
export type Row = Record<string, Value>;

/** Backend filter object keyed by dimension name: a list means IN (null = Blank), objects are operators. */
export type ApiFilters = Record<string, unknown>;
/** Slicer selections: dimension name → selected values (empty = All). */
export type Selections = Record<string, Value[]>;
export interface DateRange { from: string; to: string }
/** Date filters: date dimension name → range. */
export type DateRanges = Record<string, DateRange>;

export interface FieldMeta {
  name: string;
  label: string;
  type: 'measure' | 'dimension' | 'other';
  format?: string; // measures: number | percentage | timestamp; dimensions: string | number | date | timestamp
  decimals?: number;
}
export interface QueryResult { columns: string[]; fields: FieldMeta[]; rows: Row[] }
export interface QuerySetsRequest {
  measures: string[];
  dimensions: string[];
  sets: { dimensions: string[]; order_by?: string[] }[];
  filters: ApiFilters;
  limit?: number;
}
export interface QuerySetsResult { fields: FieldMeta[]; sets: { dimensions: string[]; rows: Row[]; truncated: boolean }[] }
export interface KpiResult { values: Row; fields: FieldMeta[] }
export interface PatientsResult extends QueryResult { total: number; limit: number; offset: number }
export interface MeasureMeta { name: string; label: string; description: string; format: string; decimals: number; expression?: string }
export interface DimensionMeta { name: string; label: string; kind: string; derived: boolean }
export interface Meta { measures: MeasureMeta[]; dimensions: DimensionMeta[] }
export type DateBasis = 'enrollment' | 'first_fill' | 'first_not_ft' | 'first_paid' | 'status_change';

async function request<T>(path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  const res = await fetch(`/api/${path}`, body === undefined ? { signal } : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal,
  });
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    const detail = data?.detail;
    throw new Error(typeof detail === 'string' ? detail : detail ? JSON.stringify(detail) : `Request failed (HTTP ${res.status})`);
  }
  // A non-JSON 200 is usually a sign-in page after the Databricks session expired.
  if (data === null) throw new Error('Unexpected response from the server. Reload the page and try again.');
  return data as T;
}

export const api = {
  meta: () => request<Meta>('meta'),
  query: (body: { measures: string[]; dimensions: string[]; filters: ApiFilters; order_by?: string[]; limit?: number }) =>
    request<QueryResult>('query', body),
  /** Several groupings in one query (matrix levels, subtotals, grand total). */
  querySets: (body: QuerySetsRequest) => request<QuerySetsResult>('query-sets', body),
  kpis: (measures: string[], filters: ApiFilters = {}) => request<KpiResult>('kpis', { measures, filters }),
  trend: (body: { date_basis: DateBasis; grain: 'month'; measures: string[]; filters: ApiFilters }) =>
    request<QueryResult>('trend', body),
  patients: (body: { columns: string[]; filters: ApiFilters; limit: number; offset?: number; order_by?: string[] }) =>
    request<PatientsResult>('patients', body),
  /** CSV of the patient table (first 10,000 rows), built and escaped by the backend. */
  patientsExport: async (body: { columns: string[]; filters: ApiFilters; order_by?: string[]; labels: Record<string, string> }) => {
    const res = await fetch('/api/patients/export', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    if (!res.ok || !(res.headers.get('content-type') ?? '').startsWith('text/csv')) {
      throw new Error(`Export failed (HTTP ${res.status}). Reload the page and try again.`);
    }
    return res.blob();
  },
  patientsOnDrug: (filters: ApiFilters) =>
    request<QueryResult & { meta: { launch_month: string | null; launch_cohort_months: number } }>('patients-on-drug', { filters }),
  filterOptions: (dimensions: string[], filters: ApiFilters) =>
    request<{ options: Record<string, Value[]> }>('filter-options', { dimensions, filters }).then((r) => r.options),
};

/** Slicer selections + date ranges → backend filter object (empty selections are left out). */
export function toApiFilters(selections: Selections, dates: DateRanges = {}): ApiFilters {
  const out: ApiFilters = {};
  for (const [dim, values] of Object.entries(selections)) if (values.length) out[dim] = values;
  for (const [dim, r] of Object.entries(dates)) if (r.from || r.to) out[dim] = { between: [r.from || null, r.to || null] };
  return out;
}

export const byName = (fields: FieldMeta[] = []): Record<string, FieldMeta> =>
  Object.fromEntries(fields.map((f) => [f.name, f]));

/** Formats a value with the backend's field metadata (percentages arrive as fractions). */
export function formatValue(value: Value | undefined, field?: FieldMeta): string {
  if (value === null || value === undefined) return field?.type === 'measure' ? '' : '(Blank)';
  const decimals = field?.decimals ?? 0;
  const digits = { minimumFractionDigits: decimals, maximumFractionDigits: decimals };
  switch (field?.format) {
    case 'percentage':
      return new Intl.NumberFormat(undefined, { style: 'percent', ...digits }).format(Number(value));
    case 'number': // only measures get separators; number dimensions (e.g. year of birth) stay as-is
      return field.type === 'measure' ? new Intl.NumberFormat(undefined, digits).format(Number(value)) : String(value);
    case 'timestamp': {
      const d = new Date(String(value));
      return Number.isNaN(d.getTime()) ? String(value) : d.toLocaleString();
    }
    default:
      return String(value);
  }
}

export interface Loadable<T> { data?: T; error?: string; loading: boolean }

// Browser-side cache of successful responses, keyed like useApi (same 15 minutes as the backend's
// IA_CACHE_TTL_SECONDS). Going back to a selection seen recently shows its data at once instead of
// "Loading…". Concurrent requests for one key share a single fetch. Errors are never cached.
const CACHE_MS = 15 * 60 * 1000;
const CACHE_MAX = 300;
const cache = new Map<string, { at: number; data?: unknown; pending?: Promise<unknown> }>();

function cachedData<T>(key: string): T | undefined {
  const hit = cache.get(key);
  if (!hit || hit.pending || Date.now() - hit.at > CACHE_MS) return undefined;
  return hit.data as T;
}

function cachedLoad<T>(key: string, load: () => Promise<T>): Promise<T> {
  const hit = cache.get(key);
  if (hit?.pending) return hit.pending as Promise<T>;
  const pending = load().then(
    (data) => {
      cache.delete(key); // re-insert so the Map's order stays oldest-first
      cache.set(key, { at: Date.now(), data });
      if (cache.size > CACHE_MAX) cache.delete(cache.keys().next().value!);
      return data;
    },
    (err) => { cache.delete(key); throw err; },
  );
  cache.set(key, { at: Date.now(), pending });
  return pending;
}

/** Forget cached responses (e.g. after the data is refreshed). */
export const clearApiCache = () => cache.clear();

/**
 * Loads data whenever `key` changes (`null` = nothing to load). Responses for an
 * older key are ignored, so fast filter changes never show stale results.
 * `key` must identify the request completely: equal keys share one cached response.
 */
export function useApi<T>(key: string | null, load: () => Promise<T>): Loadable<T> {
  const [result, setResult] = useState<{ key: string; data?: T; error?: string }>();
  const fresh = key === null ? undefined : cachedData<T>(key);
  useEffect(() => {
    if (key === null || cachedData(key) !== undefined) return;
    let current = true;
    cachedLoad(key, load).then(
      (data) => { if (current) setResult({ key, data }); },
      (err: unknown) => { if (current) setResult({ key, error: err instanceof Error ? err.message : String(err) }); },
    );
    return () => { current = false; };
  }, [key]);
  if (key === null) return { loading: false };
  if (fresh !== undefined) return { data: fresh, loading: false };
  if (result?.key !== key) return { loading: true };
  return { data: result.data, error: result.error, loading: false };
}

const filterOptionsKey = (dimensions: string[], filters: ApiFilters) => JSON.stringify(['filter-options', dimensions, filters]);

/** Slicer values from /api/filter-options; each slicer respects the other active filters. */
export function useFilterOptions(dimensions: string[], filters: ApiFilters) {
  const key = dimensions.length ? filterOptionsKey(dimensions, filters) : null;
  return useApi(key, () => api.filterOptions(dimensions, filters));
}

/**
 * Loads the unfiltered values of every slicer group in one request and caches each group's share
 * under the key useFilterOptions(group, {}) uses, so opening a group needs no request.
 */
export function prefetchFilterOptions(groups: string[][]) {
  const pending = groups.filter((g) => g.length && cachedData(filterOptionsKey(g, {})) === undefined);
  if (!pending.length) return;
  const all = [...new Set(pending.flat())];
  cachedLoad(filterOptionsKey(all, {}), () => api.filterOptions(all, {})).then(
    (options) => {
      for (const group of pending) {
        const key = filterOptionsKey(group, {});
        if (cachedData(key) === undefined && !cache.get(key)?.pending) {
          cache.set(key, { at: Date.now(), data: Object.fromEntries(group.map((d) => [d, options[d] ?? []])) });
        }
      }
    },
    () => {}, // each group loads on its own when opened
  );
}

/**
 * Server-side slicer search: values of `dim` containing the typed text, under the other active
 * filters. Used for slicers with more values than /api/filter-options returns (e.g. patient IDs).
 */
export function slicerSearch(dim: string, filters: ApiFilters) {
  const others = Object.fromEntries(Object.entries(filters).filter(([k]) => k !== dim));
  return {
    key: JSON.stringify([dim, others]),
    load: (text: string) => api.query({ measures: [], dimensions: [dim], filters: { ...others, [dim]: { contains: text } }, order_by: [dim], limit: 200 })
      .then((r) => r.rows.map((row) => row[dim] ?? null)),
  };
}

let metaRequest: Promise<Meta> | null = null;
/** /api/meta never changes while the app runs: load it once and share it (retried after a failure). */
export function loadMeta(): Promise<Meta> {
  metaRequest ??= api.meta().catch((err) => { metaRequest = null; throw err; });
  return metaRequest;
}
export const useMeta = () => useApi('meta', loadMeta);

export function useDebounced<T>(value: T, ms = 300): T {
  const [debounced, setDebounced] = useState(value);
  useEffect(() => {
    const t = setTimeout(() => setDebounced(value), ms);
    return () => clearTimeout(t);
  }, [value, ms]);
  return debounced;
}
