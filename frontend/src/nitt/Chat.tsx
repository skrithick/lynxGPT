import { type KeyboardEvent, type RefObject, useEffect, useRef, useState } from "react";
import { copy } from "../lib/clipboard.ts";
import { Markdown } from "../lib/markdown.tsx";
import { address, webUrl } from "../lib/text.ts";
import type { Answer, Source } from "../lib/types.ts";
import { Icon, type IconName } from "../ui/Icon.tsx";
import { Tip } from "../ui/Tip.tsx";
import { type Asked, STOPPED } from "./history.ts";
import type { useChats } from "./useChats.ts";

const STARTERS: [name: string, icon: IconName, questions: string[]][] = [
  ["Latest", "bell", [
    "What are the latest notices?",
    "When do the next exams start?",
    "When does the January session begin?",
    "Which scholarships can I apply for?",
  ]],
  ["Academics", "book", [
    "How much attendance do I need to write the exams?",
    "What happens if I miss an assessment because I was ill?",
    "How many backlog credits can I have before the fifth semester?",
    "What do I need for a B.Tech. Honours degree?",
  ]],
  ["Fees", "wallet", [
    "What are the hostel fees?",
    "What is the B.Tech. fee for this year?",
    "Who gets part of the tuition fee waived?",
    "How do I pay the mess fee?",
  ]],
  ["Campus", "home", [
    "How many books can I borrow from the library?",
    "By what time must first years be back in the hostel?",
    "Who can stand in the students' council election?",
    "How do I reach the institute hospital?",
  ]],
];

interface Props {
  chats: ReturnType<typeof useChats>;
  draft: string;
  setDraft: (draft: string) => void;
  box: RefObject<HTMLTextAreaElement | null>;
}

export function Chat({ chats, draft, setDraft, box }: Props) {
  const { turns, asking, submit, stop } = chats;
  const [topic, setTopic] = useState(0);

  function send(question: string) {
    if (!question || asking) return;
    setDraft("");
    void submit(question);
  }

  const onKeyDown = (e: KeyboardEvent) => {
    if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing) return;
    e.preventDefault();
    send(draft.trim());
  };

  const last = turns.at(-1);
  return (
    <section className="chat" aria-label="Ask a question">
      <div className="thread">
        {turns.length === 0 ? (
          <div className="hello">
            <h1>What do you want to know about NITT?</h1>
            <div className="topics" role="group" aria-label="Topics">
              {STARTERS.map(([name, icon], i) => (
                <button key={name} type="button" aria-pressed={i === topic} onClick={() => setTopic(i)}>
                  <Icon name={icon} />
                  {name}
                </button>
              ))}
            </div>
            <ul className="starters" aria-label="Questions to start with">
              {STARTERS[topic]![2].map((text) => (
                <li key={text}>
                  <button type="button" onClick={() => send(text)}>{text}</button>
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
        <div className="dock">
          <form
            className="composer"
            onSubmit={(e) => {
              e.preventDefault();
              send(draft.trim());
            }}
          >
            <div className="composer-box">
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
            <div className="composer-row">
              <p className="stats">Answers can be wrong: check the source before you rely on one.</p>
              {asking ? (
                <button
                  type="button"
                  className="primary round"
                  aria-label="Stop"
                  title="Stop"
                  onClick={(e) => {
                    e.preventDefault(); // the button becomes "Ask", which must not send by this click
                    stop();
                    box.current?.focus();
                  }}
                >
                  <Icon name="stop" />
                </button>
              ) : (
                <button type="submit" className="primary round" aria-label="Ask" title="Ask">
                  <Icon name="send" />
                </button>
              )}
            </div>
            </div>
          </form>
        </div>
      </div>
      <p className="sr" role="status">{last?.reply ? "The answer is there." : ""}</p>
    </section>
  );
}

function Exchange({ turn, onRetry }: { turn: Asked; onRetry: () => void }) {
  const item = useRef<HTMLLIElement>(null);
  useEffect(() => {
    item.current?.scrollIntoView({ block: "start" }); // newer browsers give a promise: not to be returned
  }, []);
  const { reply, problem, text } = turn;
  const stopped = problem === STOPPED;
  return (
    <li ref={item} className="turn">
      <h2 className="question">{turn.question}</h2>
      <div className="answer">
        {reply ? <Finished reply={reply} />
          : (
            <>
              {text && (!problem || stopped) && <div className="prose"><Markdown source={text} /></div>}
              {problem ? (
                <div className={stopped ? "alert quiet" : "alert"} role="alert">
                  <span>{problem}</span>
                  <button type="button" onClick={onRetry}>Try again</button>
                </div>
              ) : !text && <p className="waiting">Looking through the notices and pages…</p>}
            </>
          )}
      </div>
    </li>
  );
}

function Finished({ reply: { answer, sources } }: { reply: Answer }) {
  const [copied, setCopied] = useState("Copy answer");
  const cite = (n: number) => {
    const source = sources[n - 1];
    return source ? <Citation n={n} source={source} /> : null;
  };
  return (
    <>
      <div className="prose"><Markdown source={answer} cite={cite} /></div>
      {sources.length > 0 && (
        <div className="cited">
          <div className="cited-head">
            <h3>Sources</h3>
          </div>
          <ol className="sources" aria-label="Sources">
            {sources.map((source, i) => <li key={i}><SourceRow n={i + 1} source={source} /></li>)}
          </ol>
        </div>
      )}
      <button
        type="button"
        className="ghost copy"
        onClick={async (e) => {
          const button = e.currentTarget;
          setCopied((await copy(answer)) ? "Copied" : "Could not copy");
          button.focus();
        }}
      >
        <Icon name="copy" />
        <span aria-live="polite">{copied}</span>
      </button>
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

function SourceRow({ n, source }: { n: number; source: Source }) {
  const href = webUrl(source.url);
  const inside = (
    <>
      <span className="cite">{n}</span>
      <span className="text">
        <span className="name">{source.title || href || "Untitled"}</span>
        {href && <span className="stats">{address(href)}</span>}
      </span>
      <span className="badge">{source.type === "notice" ? "Notice" : "Website"}</span>
    </>
  );
  return href ? <a href={href} target="_blank" rel="noopener noreferrer">{inside}<Icon name="external" /></a>
    : <span>{inside}</span>;
}
