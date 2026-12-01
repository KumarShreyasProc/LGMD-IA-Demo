// One ordering for every table, matrix and chart: blanks first, calendar values in calendar order
// (so "Jan 2025" comes after "Dec 2024", not after "Aug 2025"), numbers numerically, text naturally.
import type { Row, Value } from './api';

const MONTHS = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'];

/** A sortable number for calendar-like text: "2025-03-01", "Mar 2025", "March 2025", "Q1'25", "2025Q1"; else null. */
export function calendarKey(value: Value): number | null {
  if (typeof value !== 'string') return null;
  const s = value.trim();
  let m = /^(\d{4})-(\d{2})(?:-(\d{2}))?/.exec(s);
  if (m) return Number(m[1]) * 10000 + Number(m[2]) * 100 + Number(m[3] ?? 1);
  m = /^([A-Za-z]{3})[A-Za-z]*\.?\s+(\d{4})$/.exec(s);
  if (m) {
    const month = MONTHS.indexOf(m[1].toLowerCase());
    if (month >= 0) return Number(m[2]) * 10000 + (month + 1) * 100 + 1;
  }
  m = /^Q([1-4])'(\d{2})$/i.exec(s);
  if (m) return (2000 + Number(m[2])) * 10000 + (Number(m[1]) * 3 - 2) * 100 + 1;
  m = /^(\d{4})\s*Q([1-4])$/i.exec(s);
  if (m) return Number(m[1]) * 10000 + (Number(m[2]) * 3 - 2) * 100 + 1;
  return null;
}

/** Ascending; blanks first (Power BI's order for row labels) unless `blanksFirst` is false. */
export function compareValues(a: Value, b: Value, blanksFirst = true): number {
  if (a === null || b === null) return a === b ? 0 : (a === null) === blanksFirst ? -1 : 1;
  const ca = calendarKey(a);
  const cb = calendarKey(b);
  if (ca !== null && cb !== null) return ca - cb;
  if (typeof a === 'number' && typeof b === 'number') return a - b;
  return String(a).localeCompare(String(b), undefined, { numeric: true });
}

/** True when the field holds calendar values (every non-blank value parses as one). */
export function isCalendar(rows: Row[], name: string): boolean {
  let seen = false;
  for (const r of rows) {
    const v = r[name] ?? null;
    if (v === null) continue;
    if (calendarKey(v) === null) return false;
    seen = true;
  }
  return seen;
}

/** Rows in calendar order when the first field is a calendar field (Summary: "month-wise ascending"); otherwise unchanged. */
export function calendarOrder(rows: Row[], names: string[]): Row[] {
  if (!names.length || !isCalendar(rows, names[0])) return rows;
  return [...rows].sort((a, b) => {
    for (const n of names) {
      const c = compareValues(a[n] ?? null, b[n] ?? null);
      if (c) return c;
    }
    return 0;
  });
}
