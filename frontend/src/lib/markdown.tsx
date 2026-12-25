import type { ReactNode } from "react";
import { webUrl } from "./text.ts";

const INLINE =
  /(\*\*[^*]+\*\*|\[[^\]]+\]\(https?:[^)\s]+\)|\[\d+\]|https?:\/\/[^\s<>"']*[^\s<>"'.,;:!?)\]*])/;

export type Cite = (n: number) => ReactNode;

interface Text { kind: "heading" | "paragraph"; text: string }
interface List { kind: "ul" | "ol"; start: number; items: string[] }

/** Headings, lists and paragraphs: the part of Markdown that the texts use. */
export function blocks(source: string): (Text | List)[] {
  const out: (Text | List)[] = [];
  let list = null as List | null;
  let para = null as Text | null;
  for (const raw of source.split("\n")) {
    const line = raw.trim();
    const heading = /^#{1,6} (.+)/.exec(line)?.[1];
    const [, mark, item] = /^([-*•]|\d{1,3}[.)]) (.+)/.exec(line) ?? [];
    if (heading) {
      out.push({ kind: "heading", text: heading });
      list = para = null;
    } else if (mark && item) {
      const kind = /\d/.test(mark) ? "ol" : "ul";
      if (list?.kind !== kind) {
        list = { kind, start: Number.parseInt(mark, 10) || 1, items: [] };
        out.push(list);
      }
      list.items.push(item);
      para = null;
    } else if (!line) {
      para = null; // a list may have blank lines between its items
    } else if (para) {
      para.text += ` ${line}`;
    } else {
      para = { kind: "paragraph", text: line };
      out.push(para);
      list = null;
    }
  }
  return out;
}

function inline(text: string, cite?: Cite): ReactNode[] {
  return text.split(INLINE).map((part, i) => {
    if (i % 2 === 0) return part;
    if (part.startsWith("**")) return <strong key={i}>{part.slice(2, -2)}</strong>;
    if (/^\[\d+\]$/.test(part)) return <span key={i}>{cite?.(Number(part.slice(1, -1))) ?? part}</span>;
    const [, words, target] = /^\[([^\]]+)\]\((.+)\)$/.exec(part) ?? [null, part, part];
    const href = webUrl(target);
    if (!href) return part;
    return (
      <a key={i} href={href} target="_blank" rel="noopener noreferrer nofollow">
        {words}
      </a>
    );
  });
}

/** Text from an API as elements, never as HTML. `cite(n)` may give what stands for a "[n]". */
export function Markdown({ source, cite }: { source: string; cite?: Cite }) {
  return blocks(source).map((block, i) => {
    if ("text" in block) {
      const Tag = block.kind === "heading" ? "h3" : "p";
      return <Tag key={i}>{inline(block.text, cite)}</Tag>;
    }
    const items = block.items.map((item, j) => <li key={j}>{inline(item, cite)}</li>);
    return block.kind === "ol" ? (
      <ol key={i} start={block.start}>
        {items}
      </ol>
    ) : (
      <ul key={i}>{items}</ul>
    );
  });
}
