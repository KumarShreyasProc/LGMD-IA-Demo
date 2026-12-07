// A small Markdown renderer for assistant answers: headings, paragraphs, bullet/numbered lists,
// block quotes, tables, fenced code (SQL gets a Copy button), **bold**, *italic*, `code` and links.
// It builds React elements only (never raw HTML), so model output cannot inject markup or scripts.
import type { ReactNode } from 'react';
import { SQLCodeBlock } from './SQLCodeBlock';

type Block =
  | { kind: 'heading'; level: number; text: string }
  | { kind: 'paragraph'; text: string }
  | { kind: 'list'; ordered: boolean; items: { text: string; depth: number }[] }
  | { kind: 'quote'; text: string }
  | { kind: 'code'; language: string; code: string }
  | { kind: 'table'; header: string[]; rows: string[][] }
  | { kind: 'rule' };

const FENCE = /^\s*(```|~~~)\s*([\w+-]*)/;
const HEADING = /^(#{1,6})\s+(.*)$/;
const LIST_ITEM = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/;
const RULE = /^\s*([-*_])(\s*\1){2,}\s*$/;
const TABLE_SEPARATOR = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;

const cells = (line: string) => line.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map((c) => c.trim());

function parseBlocks(source: string): Block[] {
  const lines = source.replace(/\r\n?/g, '\n').split('\n');
  const blocks: Block[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    const fence = line.match(FENCE);
    if (fence) {
      const code: string[] = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith(fence[1])) code.push(lines[i++]);
      i++; // closing fence (or end of text)
      blocks.push({ kind: 'code', language: fence[2] || '', code: code.join('\n') });
      continue;
    }
    if (!line.trim()) { i++; continue; }
    const heading = line.match(HEADING);
    if (heading) { blocks.push({ kind: 'heading', level: heading[1].length, text: heading[2] }); i++; continue; }
    if (line.includes('|') && i + 1 < lines.length && TABLE_SEPARATOR.test(lines[i + 1])) {
      const header = cells(line);
      const rows: string[][] = [];
      i += 2;
      while (i < lines.length && lines[i].includes('|') && lines[i].trim()) rows.push(cells(lines[i++]));
      blocks.push({ kind: 'table', header, rows });
      continue;
    }
    if (RULE.test(line)) { blocks.push({ kind: 'rule' }); i++; continue; }
    if (LIST_ITEM.test(line)) {
      const ordered = /\d/.test(line.match(LIST_ITEM)![2]);
      const items: { text: string; depth: number }[] = [];
      while (i < lines.length) {
        const item = lines[i].match(LIST_ITEM);
        if (item) {
          items.push({ text: item[3], depth: Math.min(3, Math.floor(item[1].replace(/\t/g, '  ').length / 2)) });
        } else if (lines[i].trim() && /^\s+/.test(lines[i]) && items.length) {
          items[items.length - 1].text += ` ${lines[i].trim()}`; // wrapped item text
        } else break;
        i++;
      }
      blocks.push({ kind: 'list', ordered, items });
      continue;
    }
    if (line.trimStart().startsWith('>')) {
      const quote: string[] = [];
      while (i < lines.length && lines[i].trimStart().startsWith('>')) quote.push(lines[i++].trimStart().replace(/^>\s?/, ''));
      blocks.push({ kind: 'quote', text: quote.join(' ') });
      continue;
    }
    const paragraph: string[] = [lines[i++].trim()];
    while (i < lines.length && lines[i].trim() && !FENCE.test(lines[i]) && !HEADING.test(lines[i])
      && !LIST_ITEM.test(lines[i]) && !RULE.test(lines[i]) && !lines[i].trimStart().startsWith('>')
      && !(lines[i].includes('|') && i + 1 < lines.length && TABLE_SEPARATOR.test(lines[i + 1]))) {
      paragraph.push(lines[i++].trim());
    }
    blocks.push({ kind: 'paragraph', text: paragraph.join(' ') });
  }
  return blocks;
}

// `code` | **bold** | __bold__ | [text](http...) | *italic* | _italic_
const INLINE = /(`+)([^`]+?)\1|\*\*(.+?)\*\*|__(.+?)__|\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)|\*([^*\s][^*]*?)\*|\b_([^_\s][^_]*?)_\b/g;

function inline(text: string): ReactNode[] {
  const out: ReactNode[] = [];
  let last = 0;
  let key = 0;
  for (const m of text.matchAll(INLINE)) {
    if (m.index! > last) out.push(text.slice(last, m.index));
    if (m[2] !== undefined) out.push(<code key={key++}>{m[2]}</code>);
    else if (m[3] !== undefined || m[4] !== undefined) out.push(<strong key={key++}>{inline(m[3] ?? m[4])}</strong>);
    else if (m[5] !== undefined) out.push(<a key={key++} href={m[6]} target="_blank" rel="noopener noreferrer">{inline(m[5])}</a>);
    else out.push(<em key={key++}>{inline(m[7] ?? m[8])}</em>);
    last = m.index! + m[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

function renderBlock(block: Block, key: number): ReactNode {
  switch (block.kind) {
    case 'heading': {
      const Tag = (['h3', 'h4', 'h5'] as const)[Math.min(block.level, 3) - 1];
      return <Tag key={key}>{inline(block.text)}</Tag>;
    }
    case 'paragraph': return <p key={key}>{inline(block.text)}</p>;
    case 'quote': return <blockquote key={key}>{inline(block.text)}</blockquote>;
    case 'rule': return <hr key={key} />;
    case 'code': return <SQLCodeBlock key={key} code={block.code} language={(block.language || 'code').toUpperCase()} />;
    case 'list': {
      const List = block.ordered ? 'ol' : 'ul';
      return (
        <List key={key}>
          {block.items.map((item, i) => <li key={i} style={item.depth ? { marginLeft: item.depth * 16 } : undefined}>{inline(item.text)}</li>)}
        </List>
      );
    }
    case 'table':
      return (
        <div key={key} className="table-scroll">
          <table className="data-table ai-md-table">
            <thead><tr>{block.header.map((h, i) => <th key={i}>{inline(h)}</th>)}</tr></thead>
            <tbody>{block.rows.map((r, ri) => <tr key={ri}>{block.header.map((_, ci) => <td key={ci}>{inline(r[ci] ?? '')}</td>)}</tr>)}</tbody>
          </table>
        </div>
      );
  }
}

export function Markdown({ text }: { text: string }) {
  return <div className="ai-markdown">{parseBlocks(text).map(renderBlock)}</div>;
}
