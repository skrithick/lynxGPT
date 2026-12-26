import { type SubmitEvent, useEffect, useReducer, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { Tabs } from "radix-ui";
import { isTimeout, showBusy } from "../lib/hooks.ts";
import { ago, count, webUrl } from "../lib/text.ts";
import type { FailedSite, FailedSites, SiteState } from "../lib/types.ts";
import { Check } from "../ui/Check.tsx";
import { Shell, Tool } from "../ui/Shell.tsx";
import { admin, adminToken, forgetToken, keepToken, Refused } from "./api.ts";
import "../styles/admin.css";

const REFRESH_MS = 10_000;
const REFUSED = "That token was not accepted.";
const STATES: Record<SiteState, [title: string, empty: string]> = {
  waiting: ["Waiting", "Nothing is waiting for a decision."],
  approved: ["Sent", "Nothing is with Claude or waiting for a merge."],
  failed: ["Claude failed", "Claude has not failed on any site."],
  done: ["Done", "No site runs on a Claude scraper yet."],
};

const sitesWord = (n: number) => `${count(n)} ${n === 1 ? "site" : "sites"}`;
const unreachable = (error: unknown) => error instanceof TypeError || isTimeout(error);

export default function AdminPage() {
  const [token, setToken] = useState(adminToken);
  const [why, setWhy] = useState("");
  useEffect(() => {
    document.title = "Lynx Jobs: sites needing a scraper";
  }, []);

  function leave(reason: string) {
    forgetToken();
    setToken(null);
    setWhy(reason);
  }

  return (
    <Shell foot={token && <Tool icon="leave" onClick={() => leave("")}>Forget token</Tool>}>
      <main className="admin">
        <h1>Sites needing a scraper</h1>
        <p className="lead">
          The normal scraper and the browser scraper both failed on these. Claude writes a scraper for the ones that are sent.
        </p>
        {token ? <Board onRefused={() => leave(REFUSED)} /> : (
          <>
            {why && <p className="alert" role="alert">{why}</p>}
            <Login
              onToken={(given) => {
                keepToken(given);
                setWhy("");
                setToken(given);
              }}
            />
          </>
        )}
      </main>
    </Shell>
  );
}

function Login({ onToken }: { onToken: (token: string) => void }) {
  const field = useRef<HTMLInputElement>(null);
  const submit = (e: SubmitEvent) => {
    e.preventDefault();
    const given = field.current!.value.trim();
    if (given) onToken(given);
  };
  return (
    <form className="framed token login" onSubmit={submit}>
      <h2>Admin sign-in</h2>
      <label htmlFor="token">Admin token</label>
      {/* oxlint-disable-next-line jsx-a11y/no-autofocus */}
      <input ref={field} id="token" type="password" required autoComplete="off" spellCheck={false} aria-describedby="token-hint" autoFocus />
      <p id="token-hint" className="stats">The ADMIN_TOKEN of the server's .env file.</p>
      <button type="submit" className="primary">Continue</button>
    </form>
  );
}

interface Question {
  text: string;
  yes: string;
  act: () => void;
}

function Board({ onRefused }: { onRefused: () => void }) {
  const [state, setState] = useState<SiteState>("waiting");
  const [found, setFound] = useState<{ state: SiteState; page: FailedSites } | null>(null);
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [problem, setProblem] = useState("");
  const [message, setMessage] = useState("");
  const [question, setQuestion] = useState<Question | null>(null);
  const [sending, setSending] = useState(false);
  const [version, reload] = useReducer((n: number) => n + 1, 0);
  const tabs = useRef<HTMLDivElement>(null);
  const yes = useRef<HTMLButtonElement>(null);
  const refused = useRef(onRefused);
  useEffect(() => {
    refused.current = onRefused;
  });

  const loaded = found?.state === state ? found.page : null;
  const sites = loaded?.items ?? [];
  const counts = found?.page.counts ?? {};
  const actionable = state === "waiting" || state === "failed";
  const chosen = sites.filter((site) => selected.has(site.slug)).map((site) => site.slug);

  useEffect(() => {
    const ctl = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const load = () =>
      showBusy(admin<FailedSites>(`sites?state=${state}`, {
        signal: AbortSignal.any([ctl.signal, AbortSignal.timeout(15_000)]),
      })).then(
        (page) => {
          if (ctl.signal.aborted) return;
          setFound({ state, page });
          setProblem("");
          // What was sent moves on by itself, so the counts are asked for again.
          if ((page.counts.approved ?? 0) > 0) timer = setTimeout(load, REFRESH_MS);
        },
        (error: unknown) => {
          if (ctl.signal.aborted) return;
          if (error instanceof Refused) return refused.current();
          setProblem(unreachable(error) ? "Could not reach the server." : (error as Error).message);
        },
      );
    void load();
    return () => {
      ctl.abort();
      clearTimeout(timer);
    };
  }, [state, version]);

  function show(next: SiteState) {
    setState(next);
    setSelected(new Set());
    setQuestion(null);
    setMessage("");
  }

  async function post<T>(path: string, body: unknown, done: (reply: T) => string) {
    setSending(true);
    setQuestion(null);
    try {
      const reply = await admin<T>(path, { body });
      setSelected(new Set());
      setMessage(done(reply));
      setProblem("");
      reload();
    } catch (error) {
      if (error instanceof Refused) return onRefused();
      setProblem(unreachable(error)
        ? "No answer from the server. Check the list before trying again." : (error as Error).message);
    }
    setSending(false);
    focusTab();
  }

  const focusTab = () => tabs.current?.querySelector<HTMLElement>("[data-state=active]")?.focus();

  function ask(next: Question) {
    flushSync(() => setQuestion(next));
    yes.current?.focus();
  }

  const send = (body: { slugs: string[] } | { all: true }) =>
    post<{ approved: number }>("sites/claude", body, (r) => `Sent ${sitesWord(r.approved)} to Claude.`);

  const askDismiss = (slugs: string[], name: string) =>
    ask({
      text: `Stop trying ${name}? It will not be scraped again.`,
      yes: "Dismiss",
      act: () => void post<{ dismissed: number }>("sites/dismiss", { slugs }, (r) => `Dismissed ${sitesWord(r.dismissed)}.`),
    });

  const waiting = counts.waiting ?? 0;
  const n = chosen.length ? ` (${count(chosen.length)})` : "";

  return (
    <Tabs.Root value={state} onValueChange={(next) => show(next as SiteState)} activationMode="manual">
      {problem && (
        <div className="alert" role="alert">
          <span>{problem}</span>
          <button type="button" onClick={reload}>Try again</button>
        </div>
      )}
      <Tabs.List ref={tabs} className="tabs" aria-label="Show sites by state">
        {(Object.keys(STATES) as SiteState[]).map((key) => (
          <Tabs.Trigger key={key} value={key} className="tab" disabled={sending}>
            {STATES[key][0]}
            <span className="badge">{count(counts[key])}</span>
          </Tabs.Trigger>
        ))}
      </Tabs.List>
      <Tabs.Content value={state} tabIndex={-1}>
        {actionable && sites.length > 0 && (
          <div className="actions">
            <Check
              checked={chosen.length === 0 ? false : chosen.length === sites.length || "indeterminate"}
              onChange={(on) => setSelected(new Set(on ? sites.map((site) => site.slug) : []))}
            >
              <span>Select all</span>
            </Check>
            <button type="button" disabled={sending || !chosen.length} onClick={() => send({ slugs: chosen })}>
              Send to Claude{n}
            </button>
            <button
              type="button"
              className="danger"
              disabled={sending || !chosen.length}
              onClick={() => askDismiss(chosen, sitesWord(chosen.length))}
            >
              Dismiss{n}
            </button>
            {state === "waiting" && (
              <button
                type="button"
                className="primary"
                disabled={sending}
                onClick={() =>
                  ask({
                    text: `Send all ${sitesWord(waiting)} to Claude? This uses the account's Claude limits.`,
                    yes: `Yes, send ${count(waiting)}`,
                    act: () => void send({ all: true }),
                  })}
              >
                Send all ({count(waiting)})
              </button>
            )}
          </div>
        )}
        {question && (
          <div className="alert question" role="group" aria-label="Confirm">
            <span>{question.text}</span>
            <span className="row-actions">
              <button ref={yes} type="button" className="primary" onClick={question.act}>{question.yes}</button>
              <button
                type="button"
                onClick={() => {
                  setQuestion(null);
                  focusTab();
                }}
              >
                Cancel
              </button>
            </span>
          </div>
        )}
        <p className="message" role="status">{message}</p>
        {sites.length > 0 && (
          <ul className="framed sites">
            {sites.map((site) => (
              <Row
                key={site.slug}
                site={site}
                actionable={actionable}
                disabled={sending}
                again={state === "failed"}
                selected={selected.has(site.slug)}
                onSelect={(on) => {
                  const next = new Set(selected);
                  if (on) next.add(site.slug);
                  else next.delete(site.slug);
                  setSelected(next);
                }}
                onSend={() => send({ slugs: [site.slug] })}
                onDismiss={() => askDismiss([site.slug], site.company || site.slug)}
              />
            ))}
          </ul>
        )}
        {loaded && !sites.length && <p className="empty framed">{STATES[state][1]}</p>}
        {loaded && sites.length > 0 && loaded.total > sites.length && (
          <p className="stats rest">Showing {count(sites.length)} of {count(loaded.total)}.</p>
        )}
      </Tabs.Content>
    </Tabs.Root>
  );
}

function Row({ site, actionable, disabled, again, selected, onSelect, onSend, onDismiss }: {
  site: FailedSite;
  actionable: boolean;
  disabled: boolean;
  again: boolean;
  selected: boolean;
  onSelect: (on: boolean) => void;
  onSend: () => void;
  onDismiss: () => void;
}) {
  const url = webUrl(site.url);
  const when = ago(site.last_run_at);
  const send = again ? "Send again" : "Send to Claude";
  const history = [
    site.fail_streak ? `${count(site.fail_streak)} ${site.fail_streak === 1 ? "failure" : "failures"} in a row` : "",
    when ? `last run ${when}` : "",
  ].filter(Boolean).join(", ");
  return (
    <li className={actionable ? "site" : "site plain"}>
      {actionable && <Check checked={selected} onChange={onSelect} name={`Select ${site.company}`} />}
      <div>
        <h2>{site.company || site.slug}</h2>
        <p>{url ? <a href={url} target="_blank" rel="noopener noreferrer nofollow">{url}</a> : site.url}</p>
        {site.reason && <p className="reason">{site.reason}</p>}
        {site.note && <p>{site.note}</p>}
        {history && <p>{history}</p>}
      </div>
      {actionable && (
        <div className="row-actions">
          <button type="button" disabled={disabled} aria-label={`${send}: ${site.company}`} onClick={onSend}>{send}</button>
          <button type="button" className="danger" disabled={disabled} aria-label={`Dismiss: ${site.company}`} onClick={onDismiss}>
            Dismiss
          </button>
        </div>
      )}
    </li>
  );
}
