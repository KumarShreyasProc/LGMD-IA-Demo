// An assistant query's rows as a typed table: how each column is shown, copied (Excel-ready HTML +
// tab-separated text), downloaded (CSV) and, when it fits, charted.
import type { AIQuery, Value } from '../../data/api';

export type ColumnKind = 'text' | 'code' | 'date' | 'integer' | 'decimal' | 'percent';
export interface ResultTable { columns: string[]; kinds: ColumnKind[]; rows: Value[][] }

const NUMERIC_KINDS: ColumnKind[] = ['integer', 'decimal', 'percent'];
export const isNumericKind = (k: ColumnKind) => NUMERIC_KINDS.includes(k);

// Numbers that are labels, not amounts: shown without thousands separators and never charted as values.
const CODE_NAME = /(?:^|[_\s])(?:id|npi|zip|code|pcn|yob|year)$/i;
// Ratios Genie returns as fractions (0.42), shown as percentages.
const PERCENT_NAME = /pct|percent|rate|share|ratio|%/i;
const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;
const MIDNIGHT = /^(\d{4}-\d{2}-\d{2})T00:00:00(?:\.0+)?(?:Z|[+-]00:?00)?$/;

function columnKind(name: string, values: Value[]): ColumnKind {
  const present = values.filter((v) => v !== null);
  if (!present.length) return 'text';
  if (present.every((v) => typeof v === 'number')) {
    const nums = present as number[];
    if (CODE_NAME.test(name)) return 'code';
    if (PERCENT_NAME.test(name) && nums.every((n) => n >= -1 && n <= 1)) return 'percent';
    return nums.every(Number.isInteger) ? 'integer' : 'decimal';
  }
  if (present.every((v) => typeof v === 'string' && (ISO_DATE.test(v) || MIDNIGHT.test(v)))) return 'date';
  return 'text';
}

export function resultTable(query: AIQuery): ResultTable | null {
  const columns = query.columns ?? Object.keys(query.rows?.[0] ?? {});
  if (!columns.length) return null;
  const rows = (query.rows ?? []).map((r) => columns.map((c) => r[c] ?? null));
  return { columns, kinds: columns.map((c, i) => columnKind(c, rows.map((r) => r[i]))), rows };
}

const integer = new Intl.NumberFormat(undefined, { maximumFractionDigits: 0 });
const decimal = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const percent = new Intl.NumberFormat(undefined, { style: 'percent', maximumFractionDigits: 1 });

/** How a value is shown in the table, and copied. Blank is '' (copy/export) unless `blank` is given. */
export function display(value: Value, kind: ColumnKind, blank = ''): string {
  if (value === null) return blank;
  switch (kind) {
    case 'integer': return integer.format(Number(value));
    case 'decimal': return decimal.format(Number(value));
    case 'percent': return percent.format(Number(value));
    case 'date': return String(value).replace(MIDNIGHT, '$1');
    default: return String(value);
  }
}

// ---- copy / export ----------------------------------------------------------------------- //
const escapeHtml = (s: string) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
// Excel reads mso-number-format when pasting HTML: keeps IDs/zips as text (leading zeros) and numbers as numbers.
const EXCEL_FORMAT: Record<ColumnKind, string> = {
  text: '\\@', code: '\\@', date: 'yyyy\\-mm\\-dd', integer: '\\#\\,\\#\\#0', decimal: '\\#\\,\\#\\#0\\.00', percent: '0\\.0%',
};
const CELL = 'border:1px solid #bfbfbf;padding:4px 8px;font-family:Segoe UI,Arial,sans-serif;font-size:11pt;';

/** A bordered table with the dashboard's blue header: pastes into Excel, Word or Outlook as a table. */
export function toHtml({ columns, kinds, rows }: ResultTable): string {
  const head = columns.map((c) => `<th style="${CELL}background:#2350b5;color:#ffffff;font-weight:bold;text-align:left">${escapeHtml(c)}</th>`).join('');
  const body = rows.map((r, ri) => `<tr>${r.map((v, i) => {
    const align = isNumericKind(kinds[i]) ? 'text-align:right;' : '';
    const zebra = ri % 2 ? 'background:#f7f7f7;' : '';
    return `<td style="${CELL}${align}${zebra}mso-number-format:'${EXCEL_FORMAT[kinds[i]]}'">${escapeHtml(display(v, kinds[i]))}</td>`;
  }).join('')}</tr>`).join('');
  return `<table style="border-collapse:collapse"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
}

/** Tab-separated text: what plain-text targets (and Excel, without HTML) paste into cells. */
export function toTsv({ columns, kinds, rows }: ResultTable): string {
  const clean = (s: string) => s.replace(/[\t\r\n]+/g, ' ');
  return [columns.map(clean).join('\t'), ...rows.map((r) => r.map((v, i) => clean(display(v, kinds[i]))).join('\t'))].join('\r\n');
}

/** Copies the table as HTML (with borders) and as tab-separated text, so it pastes well anywhere. */
export async function copyTable(table: ResultTable): Promise<void> {
  if (!navigator.clipboard) throw new Error('Clipboard unavailable');
  const text = toTsv(table);
  if (typeof ClipboardItem === 'undefined') return navigator.clipboard.writeText(text);
  await navigator.clipboard.write([new ClipboardItem({
    'text/html': new Blob([toHtml(table)], { type: 'text/html' }),
    'text/plain': new Blob([text], { type: 'text/plain' }),
  })]);
}

/** CSV cells: raw numbers (locale-independent), dates without a midnight time, blanks empty. */
export const csvRows = ({ kinds, rows }: ResultTable): string[][] =>
  rows.map((r) => r.map((v, i) => (v === null ? '' : kinds[i] === 'date' ? display(v, 'date') : String(v))));

export const csvName = (title: string) =>
  `genie-${title.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 60) || 'results'}.csv`;

// ---- charts ------------------------------------------------------------------------------- //
export type ChartKind = 'line' | 'column' | 'bar' | 'pie';
export interface ChartSpec {
  kind: ChartKind;
  data: Record<string, Value>[];        // { label, s0, s1, ... }
  series: { key: string; name: string }[];
  valueKind: ColumnKind;                // how values are formatted (axis, tooltip)
  shown: number;                        // categories charted
  total: number;                        // categories in the result
}

const CHART_WORDS = /\b(?:chart|graph|plot|visuali[sz]e|visuali[sz]ation|pie|donut|bar|bars|column|line|trend|trends|trending)\b/i;
/** The question asks to see the result as a chart. */
export const wantsChart = (question?: string) => !!question && CHART_WORDS.test(question);

function requestedKind(question = ''): ChartKind | undefined {
  if (/\b(?:pie|donut)\b/i.test(question)) return 'pie';
  if (/\b(?:line|trend|trends|trending|over time)\b/i.test(question)) return 'line';
  if (/\bbars?\b/i.test(question)) return 'bar';
  if (/\bcolumns?\b/i.test(question)) return 'column';
  return undefined;
}

const TEMPORAL_NAME = /date|month|quarter|year|week|period|day/i;
const TEMPORAL_VALUE = /^(?:\d{4}(?:-\d{2}){0,2}|\d{4}[-\s]?Q[1-4]|Q[1-4][-\s]?\d{4})$/i;
const MAX_SERIES = 8;   // the palette's length: colors are never reused
const MAX_BARS = 25;
const MAX_PIE = 8;

/**
 * Chart for a result: label columns (text, dates, codes such as year) on one axis, numeric columns
 * as series. Two label columns with one value pivot the second into series. Null when it can't chart.
 */
export function chartSpec(table: ResultTable, question?: string): ChartSpec | null {
  const { columns, kinds, rows } = table;
  if (!rows.length) return null;
  const labelCols = kinds.flatMap((k, i) => (isNumericKind(k) ? [] : [i]));
  let valueCols = kinds.flatMap((k, i) => (isNumericKind(k) ? [i] : []));
  if (!labelCols.length || !valueCols.length) return null;
  // One scale per chart: keep the values that are (or aren't) percentages like the first one.
  const valueKind = kinds[valueCols[0]];
  valueCols = valueCols.filter((i) => (kinds[i] === 'percent') === (valueKind === 'percent')).slice(0, MAX_SERIES);

  const labelOf = (r: Value[], cols: number[]) => cols.map((i) => display(r[i], kinds[i], '(Blank)')).join(' · ');
  // Axis labels: the fewest label columns that tell rows apart, names before codes (NPI, zip, year).
  const byPreference = [...labelCols.filter((i) => kinds[i] !== 'code'), ...labelCols.filter((i) => kinds[i] === 'code')];
  let labelSet = byPreference.slice(0, 1);
  while (labelSet.length < byPreference.length && new Set(rows.map((r) => labelOf(r, labelSet))).size < rows.length) {
    labelSet = byPreference.slice(0, labelSet.length + 1);
  }
  labelSet = [...labelSet].sort((a, b) => a - b); // shown in the result's column order
  const pivotValues = labelCols.length === 2 && valueCols.length === 1
    ? [...new Set(rows.map((r) => labelOf(r, [labelCols[1]])))] : [];
  const pivot = pivotValues.length > 1 && pivotValues.length <= MAX_SERIES;
  // The axis column: the first label column when pivoting (the second becomes series), else the main label.
  const first = pivot ? labelCols[0] : byPreference[0];
  const temporal = kinds[first] === 'date' || TEMPORAL_NAME.test(columns[first])
    || rows.every((r) => r[first] === null || TEMPORAL_VALUE.test(String(r[first])));

  let data: Record<string, Value>[];
  let series: ChartSpec['series'];
  if (pivot) {
    const byLabel = new Map<string, Record<string, Value>>();
    for (const r of rows) {
      const label = labelOf(r, [first]);
      const row = byLabel.get(label) ?? { label };
      row[`s${pivotValues.indexOf(labelOf(r, [labelCols[1]]))}`] = r[valueCols[0]];
      byLabel.set(label, row);
    }
    data = [...byLabel.values()];
    series = pivotValues.map((name, i) => ({ key: `s${i}`, name }));
  } else {
    data = rows.map((r) => Object.fromEntries([['label', labelOf(r, labelSet)], ...valueCols.map((c, i) => [`s${i}`, r[c]])]));
    series = valueCols.map((c, i) => ({ key: `s${i}`, name: columns[c] }));
  }
  if (temporal && data.every((d) => TEMPORAL_VALUE.test(String(d.label)))) {
    data.sort((a, b) => String(a.label).localeCompare(String(b.label))); // ISO-like labels: oldest first
  }

  const pieOk = series.length === 1 && data.length <= MAX_PIE && data.every((d) => typeof d.s0 !== 'number' || d.s0 >= 0);
  const shortLabels = data.length <= 12 && data.every((d) => String(d.label).length <= 14);
  let kind = requestedKind(question) ?? (temporal ? 'line' : shortLabels ? 'column' : 'bar');
  if (kind === 'pie' && !pieOk) kind = temporal ? 'line' : 'bar';
  if (kind === 'line' && data.length < 2) kind = 'column';

  const total = data.length;
  if (kind === 'bar' || kind === 'column') data = data.slice(0, MAX_BARS);
  return { kind, data, series, valueKind, shown: data.length, total };
}
