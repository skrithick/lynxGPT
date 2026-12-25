import { type RefObject, useEffect, useRef, useState } from "react";
import { showBusy } from "../lib/hooks.ts";
import { Markdown } from "../lib/markdown.tsx";
import { request } from "../lib/session.ts";
import { count, day, webUrl } from "../lib/text.ts";
import type { Notice, NoticeDetail } from "../lib/types.ts";
import { Icon } from "../ui/Icon.tsx";
import { Sheet } from "../ui/Sheet.tsx";
import { explain } from "./explain.ts";

const SHOWN = 40; // notices added to the list at a time

/** The notices whose title has every word of `text`. */
export function findNotices(notices: Notice[], text: string): Notice[] {
  const words = text.toLowerCase().split(/\s+/).filter(Boolean);
  return notices.filter(({ title }) => words.every((w) => title.toLowerCase().includes(w)));
}

const load = <T,>(path: string, signal: AbortSignal) =>
  showBusy(request<T>(path, { signal: AbortSignal.any([signal, AbortSignal.timeout(30_000)]) }));

export function Notices() {
  const [notices, setNotices] = useState<Notice[] | null>(null);
  const [problem, setProblem] = useState("");
  const [find, setFind] = useState("");
  const [shown, setShown] = useState(SHOWN);
  const [reading, setReading] = useState<Notice | null>(null);
  const [open, setOpen] = useState(false);
  const title = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    const ctl = new AbortController();
    load<Notice[]>("nitt/notices", ctl.signal).then(
      (all) => !ctl.signal.aborted && setNotices(all),
      (error: unknown) => !ctl.signal.aborted && setProblem(explain(error)),
    );
    return () => ctl.abort();
  }, []);

  const found = findNotices(notices ?? [], find);
  const none = problem || (notices && !found.length
    ? notices.length ? "No notice has these words in its title." : "No notices have been loaded yet." : "");

  return (
    <section className="board" aria-labelledby="board-title">
      <div className="board-head">
        <h2 id="board-title">Notices</h2>
        <p className="stats">{notices?.length ? count(notices.length) : ""}</p>
        <label className="sr" htmlFor="find">Find a notice by its title</label>
        <input
          id="find"
          type="search"
          placeholder="Find a notice"
          autoComplete="off"
          spellCheck={false}
          value={find}
          onChange={(e) => {
            setFind(e.target.value);
            setShown(SHOWN);
          }}
        />
      </div>
      <div className="board-body">
        <ul>
          {found.slice(0, shown).map((notice) => (
            <li key={notice.id}>
              <button
                type="button"
                className="item"
                aria-haspopup="dialog"
                onClick={() => {
                  setReading(notice);
                  setOpen(true);
                }}
              >
                <span>
                  <span className="name">{notice.title}</span>
                  <span className="stats">{day(notice.published_at) || "No date"}</span>
                </span>
                {/\.pdf$/i.test(notice.canonical_url) && <span className="tag">PDF</span>}
              </button>
            </li>
          ))}
        </ul>
        <p className={none ? "empty" : "sr"} role="status">{none}</p>
        {found.length > shown && (
          <button type="button" className="show-more" onClick={() => setShown(shown + SHOWN)}>Show more</button>
        )}
      </div>
      <Sheet open={open} onClose={() => setOpen(false)} title={reading?.title ?? "Notice"} quiet focus={title}>
        {reading && <Reader key={reading.id} notice={reading} title={title} />}
      </Sheet>
    </section>
  );
}

function Reader({ notice, title }: { notice: Notice; title: RefObject<HTMLHeadingElement | null> }) {
  const [text, setText] = useState<string | null>(null);
  const [problem, setProblem] = useState("");
  useEffect(() => {
    const ctl = new AbortController();
    load<NoticeDetail>(`nitt/notices/${notice.id}`, ctl.signal).then(
      ({ versions }) => !ctl.signal.aborted && setText(versions.at(-1)?.text ?? ""),
      (error: unknown) => !ctl.signal.aborted && setProblem(explain(error)),
    );
    return () => ctl.abort();
  }, [notice.id]);
  const href = webUrl(notice.canonical_url);
  return (
    <>
      <article className="sheet-body notice">
        <h2 ref={title} tabIndex={-1}>{notice.title}</h2>
        {notice.published_at && <p className="stats">Issued {day(notice.published_at)}</p>}
        <div className="prose">
          {problem ? <p>{problem}</p>
            : text === null ? <p>Loading…</p>
              : text ? <Markdown source={text} /> : <p>Its text was not stored. Open the original.</p>}
        </div>
      </article>
      {href && (
        <div className="sheet-foot">
          <a className="primary" href={href} target="_blank" rel="noopener noreferrer">
            Open on nitt.edu
            <Icon name="external" />
          </a>
        </div>
      )}
    </>
  );
}
