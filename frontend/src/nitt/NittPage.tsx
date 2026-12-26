import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useMedia } from "../lib/hooks.ts";
import { navigate, useQuery } from "../lib/router.ts";
import { count } from "../lib/text.ts";
import { Icon } from "../ui/Icon.tsx";
import { Sheet } from "../ui/Sheet.tsx";
import { Shell } from "../ui/Shell.tsx";
import { Chat } from "./Chat.tsx";
import { Notices, NoticeSheet, useNotices } from "./Notices.tsx";
import { useChats } from "./useChats.ts";
import "../styles/nitt.css";

/** The notices stand beside the chat, not over it. */
const ROOMY = "(min-width: 1200px)";

export default function NittPage() {
  useEffect(() => {
    document.title = "Lynx: NIT Trichy";
  }, []);
  const chats = useChats();
  const notices = useNotices();
  const roomy = useMedia(ROOMY);
  const [beside, setBeside] = useState(false);
  const [find, setFind] = useState("");
  const [over, setOver] = useState(false);
  const [draft, setDraft] = useState("");
  const box = useRef<HTMLTextAreaElement>(null);
  const linked = new URLSearchParams(useQuery()).get("notice"); // as a notification leads here
  const asked = useRef(false); // a notice was asked about, so the focus goes to the question

  // The question box grows with its text.
  useLayoutEffect(() => {
    const area = box.current!;
    area.style.height = "auto";
    area.style.height = `${Math.min(area.scrollHeight, 160)}px`;
  }, [draft]);

  const words = find.trim().toLowerCase();
  const found = chats.chats.filter(({ turns }) =>
    turns.some((t) => `${t.question} ${t.reply?.answer ?? t.text}`.toLowerCase().includes(words)));

  const shown = roomy ? beside : over;
  const toggle = (
    <button
      type="button"
      className="ghost notices-toggle"
      aria-expanded={shown}
      aria-haspopup={roomy ? undefined : "dialog"}
      onClick={() => (roomy ? setBeside(!beside) : setOver(true))}
    >
      <Icon name="page" />
      Notices
      {notices.all && notices.all.length > 0 && <span className="badge">{count(notices.all.length)}</span>}
    </button>
  );

  function start() {
    chats.start();
    setDraft("");
    box.current?.focus();
  }

  const draftAbout = (title: string) => setDraft(`About the notice "${title.slice(0, 900)}": `);

  function askAbout(title: string) {
    draftAbout(title);
    asked.current = !roomy;
    setOver(false);
    if (roomy) box.current?.focus();
  }

  return (
    <Shell
      action={{ icon: "plus", label: "New chat", onClick: start }}
      bar={toggle}
      group={chats.chats.length > 0 && (
        <section className="history" aria-labelledby="history-title">
          <div className="history-head">
            <h2 id="history-title">Recent chats</h2>
            <button type="button" className="ghost icon-only" aria-label="Clear recent chats" title="Clear recent chats" onClick={chats.clear}>
              <Icon name="trash" />
            </button>
          </div>
          <div className="history-find">
            <Icon name="search" />
            <input
              type="search"
              aria-label="Search your chats"
              placeholder="Search your chats"
              autoComplete="off"
              value={find}
              onChange={(e) => setFind(e.target.value)}
            />
          </div>
          <ul>
            {found.map((chat) => (
              <li key={chat.id}>
                <button
                  type="button"
                  data-closes
                  aria-current={chat.id === chats.current || undefined}
                  onClick={() => chats.open(chat.id)}
                >
                  {chat.turns[0]!.question}
                </button>
              </li>
            ))}
          </ul>
          <p>{found.length ? "Kept in this tab only." : "No chat has these words."}</p>
        </section>
      )}
    >
      <main className="hub">
        <div className="chat-column">
          <Chat chats={chats} draft={draft} setDraft={setDraft} box={box} />
        </div>
        {roomy && beside && (
          <aside className="board" aria-labelledby="board-title">
            {/* The button above it names it for the eye. */}
            <h2 id="board-title" className="sr">Notices</h2>
            <Notices notices={notices} onAsk={askAbout} />
          </aside>
        )}
      </main>
      <Sheet
        open={!roomy && over}
        onClose={() => setOver(false)}
        title="Notices"
        onClosed={() => {
          if (!asked.current) return false;
          asked.current = false;
          box.current?.focus();
          return true;
        }}
      >
        <Notices notices={notices} onAsk={askAbout} />
      </Sheet>
      <NoticeSheet
        id={linked}
        known={notices.all?.find(({ id }) => String(id) === linked)}
        open={linked !== null}
        onClose={() => navigate("/nitt/", { replace: true })}
        onAsk={(title) => {
          draftAbout(title);
          box.current?.focus();
        }}
      />
    </Shell>
  );
}
