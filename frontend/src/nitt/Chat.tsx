import { type KeyboardEvent, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Markdown } from "../lib/markdown.tsx";
import { address, count, webUrl } from "../lib/text.ts";
import type { Answer, Source } from "../lib/types.ts";
import { Icon } from "../ui/Icon.tsx";
import { Tip } from "../ui/Tip.tsx";
import { ask } from "./ask.ts";
import { explain } from "./explain.ts";

const STARTERS = [
  "What are the latest notices?",
  "When do the next exams start?",
  "What are the hostel fees?",
  "Which scholarships can I apply for?",
];

interface Asked {
  id: number;
  question: string;
  /** The answer so far. Its numbers are not links yet: the finished answer has them anew. */
  text: string;
  reply?: Answer;
  problem?: string;
}

let ids = 0;

export function Chat() {
  const [turns, setTurns] = useState<Asked[]>([]);
  const [asking, setAsking] = useState(false);
  const [draft, setDraft] = useState("");
  const running = useRef<AbortController>(null);
  const box = useRef<HTMLTextAreaElement>(null);

  useEffect(() => () => running.current?.abort(), []);

  // The box grows with its text.
  useLayoutEffect(() => {
    const area = box.current!;
    area.style.height = "auto";
    area.style.height = `${Math.min(area.scrollHeight, 160)}px`;
  }, [draft]);

  async function submit(question: string, instead?: number) {
    if (running.current || !question) return;
    const mine = (running.current = new AbortController());
    const id = ++ids;
    const earlier = turns.flatMap((t) => (t.reply ? [{ question: t.question, answer: t.reply.answer }] : []));
    const change = (part: Partial<Asked>) => {
      if (!mine.signal.aborted) setTurns((all) => all.map((t) => (t.id === id ? { ...t, ...part } : t)));
    };
    setTurns((all) => [...all.filter((t) => t.id !== instead), { id, question, text: "" }]);
    setAsking(true);
    if (instead === undefined) setDraft("");
    let drawn = 0; // pieces may come faster than frames
    try {
      const reply = await ask(question, earlier, mine.signal, (text) => {
        cancelAnimationFrame(drawn);
        drawn = requestAnimationFrame(() => change({ text }));
      });
      cancelAnimationFrame(drawn);
      change({ reply });
    } catch (error) {
      cancelAnimationFrame(drawn);
      change({ problem: explain(error) });
    }
    if (running.current === mine) {
      running.current = null;
      setAsking(false);
    }
  }

  function restart() {
    running.current?.abort();
    running.current = null;
    setTurns([]);
    setAsking(false);
    box.current?.focus();
  }

  const onKeyDown = (e: KeyboardEvent) => {
    if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing) return;
    e.preventDefault();
    void submit(draft.trim());
  };

  return (
    <section className="chat" aria-label="Ask a question">
      <div className="thread">
        {turns.length === 0 ? (
          <div className="hello">
            <h1>Ask about NIT Trichy</h1>
            <p className="lead">Answers come from the institute's notices and website, and link to where they were found.</p>
            <ul className="starters">
              {STARTERS.map((text) => (
                <li key={text}>
                  <button type="button" onClick={() => submit(text)}>{text}</button>
                </li>
              ))}
            </ul>
          </div>
        ) : (
          <ol className="turns">
            {turns.map((turn) => (
              <Exchange key={turn.id} turn={turn} onRetry={() => submit(turn.question, turn.id)} />
            ))}
          </ol>
        )}
      </div>
      <div className="dock">
        <form
          className="composer"
          onSubmit={(e) => {
            e.preventDefault();
            void submit(draft.trim());
          }}
        >
          <label className="sr" htmlFor="question">Your question</label>
          <textarea
            ref={box}
            id="question"
            rows={1}
            maxLength={1000}
            required
            placeholder="Ask a question about NITT"
            enterKeyHint="send"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={onKeyDown}
          />
          <button type="submit" className="primary" aria-label="Ask" disabled={asking}>
            <Icon name="send" />
          </button>
        </form>
        <p className="stats fine">
          Answers can be wrong: check the source before you rely on one.{" "}
          {turns.length > 0 && <button type="button" className="link" onClick={restart}>Start again</button>}
        </p>
      </div>
      <p className="sr" role="status">{turns.at(-1)?.reply ? "The answer is there." : ""}</p>
    </section>
  );
}

function Exchange({ turn, onRetry }: { turn: Asked; onRetry: () => void }) {
  const item = useRef<HTMLLIElement>(null);
  useEffect(() => {
    item.current?.scrollIntoView({ block: "start" }); // newer browsers give a promise: not to be returned
  }, []);
  const cited = turn.reply?.sources.length ?? 0;
  return (
    <li ref={item} className="answer card">
      <div className="answer-head">
        <h2>{turn.question}</h2>
        {cited > 0 && <p className="stats">{count(cited)} cited {cited === 1 ? "source" : "sources"}</p>}
      </div>
      {turn.reply ? <Finished reply={turn.reply} />
        : turn.problem ? (
          <div className="alert" role="alert">
            <span>{turn.problem}</span>
            <button type="button" onClick={onRetry}>Try again</button>
          </div>
        )
          : turn.text ? <div className="prose"><Markdown source={turn.text} /></div>
            : <p className="waiting">Looking through the notices and pages…</p>}
    </li>
  );
}

function Finished({ reply: { answer, sources } }: { reply: Answer }) {
  const cite = (n: number) => {
    const source = sources[n - 1];
    return source ? <Citation n={n} source={source} /> : null;
  };
  return (
    <>
      <div className="prose"><Markdown source={answer} cite={cite} /></div>
      {sources.length > 0 && (
        <>
          <h3 className="sources-title">Sources</h3>
          <ol className="sources" aria-label="Sources">
            {sources.map((source, i) => <li key={i}><SourceCard n={i + 1} source={source} /></li>)}
          </ol>
        </>
      )}
    </>
  );
}

function Citation({ n, source }: { n: number; source: Source }) {
  const href = webUrl(source.url);
  const name = `Source ${n}: ${source.title}`;
  if (!href) return <span className="cite" title={name}>{n}</span>;
  return (
    <Tip text={source.title}>
      <a className="cite" href={href} target="_blank" rel="noopener noreferrer" aria-label={name}>{n}</a>
    </Tip>
  );
}

function SourceCard({ n, source }: { n: number; source: Source }) {
  const href = webUrl(source.url);
  const inside = (
    <>
      <span className="cite">{n}</span>
      <span className="text">
        <span className="name">{source.title || href || "Untitled"}</span>
        {href && <span className="stats">{address(href)}</span>}
      </span>
      <span className="tag">{source.type === "notice" ? "Notice" : "Website"}</span>
    </>
  );
  return href ? <a href={href} target="_blank" rel="noopener noreferrer">{inside}<Icon name="external" /></a>
    : <span>{inside}</span>;
}
