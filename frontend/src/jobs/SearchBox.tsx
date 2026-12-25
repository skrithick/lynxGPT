import { type KeyboardEvent, useEffect, useRef, useState } from "react";
import { get, PHONE, useLatest } from "../lib/hooks.ts";
import type { Suggestion } from "../lib/types.ts";
import { Icon } from "../ui/Icon.tsx";

const DEBOUNCE_MS = 150;

interface Props {
  q: string;
  onSearch: (q: string) => void;
  onChoose: (suggestion: Suggestion) => void;
  /** The spell of typing is over: the next search is a new entry in the history. */
  onLeave: () => void;
  /** Arrow down with nothing to suggest. */
  onDown: () => void;
}

export function SearchBox({ q, onSearch, onChoose, onLeave, onDown }: Props) {
  const [text, setText] = useState(q);
  const [seen, setSeen] = useState(q);
  const [suggestions, setSuggestions] = useState<Suggestion[]>([]);
  const [cursor, setCursor] = useState(-1);
  const input = useRef<HTMLInputElement>(null);
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined);
  const asking = useRef<AbortController>(null);
  const open = suggestions.length > 0;

  // The address changed: by Back, a filter or a tracker, unless it only caught up with the box.
  if (q !== seen) {
    setSeen(q);
    if (q !== text.trim()) setText(q);
  }

  function close() {
    asking.current?.abort();
    setSuggestions([]);
    setCursor(-1);
  }

  async function suggest(words: string) {
    asking.current?.abort();
    if (words.length < 2) return close();
    const ctl = (asking.current = new AbortController());
    try {
      const reply = await get<{ suggestions: Suggestion[] }>(
        `jobs/suggest?${new URLSearchParams({ q: words })}`, ctl.signal);
      if (ctl.signal.aborted || document.activeElement !== input.current) return;
      setSuggestions(reply.suggestions);
      setCursor(-1);
    } catch {
      // Suggestions are a nicety: the search reports failures.
    }
  }

  const settle = useLatest(() => {
    onSearch(text.trim());
    void suggest(text.trim());
  });

  useEffect(
    () => () => {
      clearTimeout(timer.current);
      asking.current?.abort();
    },
    [],
  );

  function choose(suggestion: Suggestion) {
    clearTimeout(timer.current);
    close();
    setText(suggestion.kind === "title" ? suggestion.text : "");
    onChoose(suggestion);
  }

  function onKeyDown(e: KeyboardEvent) {
    if (e.nativeEvent.isComposing) return;
    if ((e.key === "ArrowDown" || e.key === "ArrowUp") && open) {
      e.preventDefault();
      const slots = suggestions.length + 1; // one extra for "back in the text box"
      const next = ((cursor + 1 + (e.key === "ArrowDown" ? 1 : slots - 1)) % slots) - 1;
      setCursor(next);
      document.getElementById(`suggestion-${next}`)?.scrollIntoView({ block: "nearest" });
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      if (text.trim().length >= 2) void suggest(text.trim());
      else onDown();
    } else if (e.key === "Escape" && open) {
      e.preventDefault(); // keeps the text: Escape on a search box would clear it
      close();
    }
  }

  return (
    <form
      className="search"
      role="search"
      autoComplete="off"
      onSubmit={(e) => {
        e.preventDefault();
        clearTimeout(timer.current);
        const chosen = suggestions[cursor];
        if (chosen) return choose(chosen);
        close();
        onSearch(text.trim());
        if (matchMedia(PHONE).matches) input.current?.blur(); // puts the keyboard away
      }}
    >
      <label className="sr" htmlFor="q">Search jobs by title, company, skill or city</label>
      <Icon name="search" />
      <input
        ref={input}
        id="q"
        type="search"
        role="combobox"
        aria-autocomplete="list"
        aria-expanded={open}
        aria-controls="suggestions"
        aria-activedescendant={cursor >= 0 ? `suggestion-${cursor}` : undefined}
        placeholder="Search by role, company, skill or city"
        maxLength={200}
        spellCheck={false}
        enterKeyHint="search"
        value={text}
        onChange={(e) => {
          setText(e.target.value);
          close(); // the list on screen belongs to the previous text
          clearTimeout(timer.current);
          timer.current = setTimeout(settle, DEBOUNCE_MS);
        }}
        onKeyDown={onKeyDown}
        onBlur={() => {
          onLeave();
          close();
        }}
      />
      {open && (
        <Suggestions list={suggestions} cursor={cursor} onChoose={choose} />
      )}
      <button type="submit">Search</button>
    </form>
  );
}

function Suggestions({ list, cursor, onChoose }: { list: Suggestion[]; cursor: number; onChoose: (s: Suggestion) => void }) {
  return (
    <div
      id="suggestions"
      className="menu"
      role="listbox"
      aria-label="Suggestions"
      tabIndex={-1}
      onPointerDown={(e) => e.preventDefault()} // the focus stays in the box
    >
      {list.map((s, i) => (
        // The keyboard works through the box, by aria-activedescendant.
        // oxlint-disable-next-line jsx-a11y/click-events-have-key-events, jsx-a11y/interactive-supports-focus
        <div
          key={`${s.kind} ${s.text}`}
          id={`suggestion-${i}`}
          className="menu-item"
          role="option"
          aria-selected={i === cursor}
          onClick={() => onChoose(s)}
        >
          <span>{s.text}</span>
          <span className="kind">{s.kind}</span>
        </div>
      ))}
    </div>
  );
}

