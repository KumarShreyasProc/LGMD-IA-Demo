import type { ReactElement } from 'react';
import {
  Bar, BarChart, CartesianGrid, Cell, Legend, Line, LineChart, Pie, PieChart, ResponsiveContainer, Tooltip, XAxis, YAxis,
} from 'recharts';
import type { Value } from '../../data/api';
import { CARD_BG, INK, SERIES } from '../../config/palette';
import { display, type ChartSpec } from './resultTable';

const axis = { fontSize: 11, fill: '#605E5C' };
const compact = new Intl.NumberFormat(undefined, { notation: 'compact', maximumFractionDigits: 1 });
const legendText = (value: string) => <span style={{ color: INK }}>{value}</span>;
const clip = (s: string, n: number) => (s.length > n ? `${s.slice(0, n - 1)}…` : s);

/** A query result drawn with the dashboard's chart palette and axis style. */
export function QueryChart({ spec }: { spec: ChartSpec }) {
  const value = (v: unknown) => display(v as Value, spec.valueKind);
  const tick = (v: number) => (spec.valueKind === 'percent' ? `${Math.round(v * 1000) / 10}%` : compact.format(v));
  const tooltip = <Tooltip formatter={value} />;
  const legend = spec.series.length > 1 ? <Legend wrapperStyle={{ fontSize: 11 }} formatter={legendText} /> : undefined;
  const grid = <CartesianGrid vertical={false} stroke="#EDEDED" />;
  const labelWidth = Math.min(160, 12 + 6.5 * Math.max(...spec.data.map((d) => Math.min(24, String(d.label).length))));

  let chart: ReactElement;
  let height = 260;
  switch (spec.kind) {
    case 'line':
      chart = (
        <LineChart data={spec.data} margin={{ top: 8, right: 12 }}>{grid}
          <XAxis dataKey="label" tick={axis} tickFormatter={(s: string) => clip(s, 12)} minTickGap={8} />
          <YAxis tick={axis} tickFormatter={tick} width={48} />{tooltip}{legend}
          {spec.series.map((s, i) => (
            <Line key={s.key} dataKey={s.key} name={s.name} stroke={SERIES[i]} strokeWidth={2} dot={spec.data.length <= 24 ? { r: 3 } : false} connectNulls />
          ))}
        </LineChart>
      );
      break;
    case 'column':
      chart = (
        <BarChart data={spec.data} margin={{ top: 8, right: 12 }}>{grid}
          <XAxis dataKey="label" tick={axis} interval={0} tickFormatter={(s: string) => clip(s, 14)} />
          <YAxis tick={axis} tickFormatter={tick} width={48} />{tooltip}{legend}
          {spec.series.map((s, i) => <Bar key={s.key} dataKey={s.key} name={s.name} fill={SERIES[i]} stroke={CARD_BG} radius={[4, 4, 0, 0]} />)}
        </BarChart>
      );
      break;
    case 'bar':
      height = Math.max(200, spec.data.length * (14 + 8 * spec.series.length) + 60);
      chart = (
        <BarChart data={spec.data} layout="vertical" margin={{ top: 4, right: 16 }}>
          <CartesianGrid horizontal={false} stroke="#EDEDED" />
          <XAxis type="number" tick={axis} tickFormatter={tick} />
          <YAxis type="category" dataKey="label" tick={axis} width={labelWidth} interval={0} tickFormatter={(s: string) => clip(s, 24)} />
          {tooltip}{legend}
          {spec.series.map((s, i) => <Bar key={s.key} dataKey={s.key} name={s.name} fill={SERIES[i]} stroke={CARD_BG} radius={[0, 4, 4, 0]} />)}
        </BarChart>
      );
      break;
    default: {
      const total = spec.data.reduce((sum, d) => sum + (typeof d.s0 === 'number' ? d.s0 : 0), 0);
      const share = (v: unknown) => (total && typeof v === 'number' ? ` (${((v / total) * 100).toFixed(1)}%)` : '');
      chart = (
        <PieChart margin={{ top: 8, bottom: 4 }}>
          <Tooltip formatter={(v: unknown) => `${value(v)}${share(v)}`} />
          <Legend wrapperStyle={{ fontSize: 11 }} formatter={legendText} />
          <Pie data={spec.data} dataKey="s0" nameKey="label" outerRadius="75%" stroke={CARD_BG} strokeWidth={2} isAnimationActive={false}>
            {spec.data.map((d, i) => <Cell key={String(d.label)} fill={SERIES[i]} />)}
          </Pie>
        </PieChart>
      );
    }
  }

  const name = spec.series.map((s) => s.name).join(', ');
  return (
    <figure className="ai-chart" aria-label={`${spec.kind} chart of ${name}`}>
      <div style={{ height }}><ResponsiveContainer width="100%" height="100%">{chart}</ResponsiveContainer></div>
      {spec.shown < spec.total && (
        <figcaption className="muted">Charting the first {spec.shown} of {spec.total} rows; the table has them all.</figcaption>
      )}
    </figure>
  );
}
