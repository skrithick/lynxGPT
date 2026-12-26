import { type MouseEvent, type RefObject, useEffect, useMemo, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { useLatest, useMedia, WIDE } from "../lib/hooks.ts";
import { navigate, useQuery } from "../lib/router.ts";
import { signOut, useToken } from "../lib/session.ts";
import { ago, count } from "../lib/text.ts";
import type { Job, JobPage, Suggestion } from "../lib/types.ts";
import { Icon } from "../ui/Icon.tsx";
import { Select } from "../ui/Select.tsx";
import { Sheet } from "../ui/Sheet.tsx";
import { Shell, Tool } from "../ui/Shell.tsx";
import { useJob, useJobSearch, useStats } from "./data.ts";
import { Filters } from "./Filters.tsx";
import { experience, places, posted, salary, workMode } from "./format.ts";
import { Initials, JobFoot, JobLink, JobView } from "./JobView.tsx";
import { apiQuery, type Change, clearFilters, href, isFiltered, jobHref, LIMIT, set, toggle } from "./search.ts";
import { SearchBox } from "./SearchBox.tsx";
import { SignIn } from "./SignIn.tsx";
import { Trackers } from "./Trackers.tsx";
import "../styles/jobs.css";

const HOME_TITLE = "Lynx Jobs: openings in India";
const SORTS = [["newest", "Newest"], ["salary", "Highest pay"]] as const;

export default function JobsPage() {
  const token = useToken();
  useEffect(() => {
    document.title = HOME_TITLE;
  }, []);
  // Keyed by the session, so that nothing of one person is left for the next.
  return token ? <Board key={token} /> : (
    <Shell>
      <SignIn />
    </Shell>
  );
}

const params = () => new URLSearchParams(location.search);
const isWide = () => matchMedia(WIDE).matches;

interface GoOptions {
  replace?: boolean;
  keepOffset?: boolean;
  fromInput?: boolean;
}

function Board() {
  const search = useQuery();
  const p = useMemo(() => new URLSearchParams(search), [search]);
  const wide = useMedia(WIDE);
  const query = apiQuery(p);
  const { page, settled, problem, facets, retry } = useJobSearch(query);
  const stats = useStats();
  const [trackers, setTrackers] = useState<"open" | "saving" | null>(null);
  const [said, setSaid] = useState("");

  const heading = useRef<HTMLHeadingElement>(null);
  const list = useRef<HTMLElement>(null);
  const typing = useRef(false); // one history entry per spell of typing, not per keystroke
  const closing = useRef(false);
  const ran = useRef(false); // a tracker was run, so the focus goes to its results
  const focusTitle = useRef(false); // the next job was asked for from inside the open one

  /* ---------- The open job ---------- */

  const chosen = p.get("job");
  // Beside the list there is always one: the first, until one is chosen. While a search runs, the
  // results on screen are about to go, so the job on screen stays.
  const [last, setLast] = useState<string | null>(null);
  const openId = chosen ?? (wide ? (settled ? (page?.items[0]?.id ?? null) : last) : null);
  if (openId && openId !== last) setLast(openId);
  const { shown, retry: retryJob } = useJob(openId);
  const current = shown?.id === openId && "job" in shown ? shown.job : null;

  const docTitle = chosen && current ? `${current.title} at ${current.company} | Lynx Jobs` : HOME_TITLE;
  useEffect(() => {
    document.title = docTitle;
    return () => {
      document.title = HOME_TITLE;
    };
  }, [docTitle]);

  /* ---------- Changing the address ---------- */

  function go(change: Change, { replace = false, keepOffset = false, fromInput = false }: GoOptions = {}) {
    const next = params();
    change(next);
    if (!keepOffset) next.delete("offset");
    if (isWide()) next.delete("job"); // the first of the new results takes its place
    if (!fromInput) typing.current = false;
    if (String(next) !== String(params())) {
      navigate(href(next), { replace, state: replace ? history.state : null });
    }
  }

  /** `depth` counts the history entries the sheet added, so closing can step back over all. */
  function openJob(id: string, replace = false) {
    // Beside the list a job adds no history, so that Back still leaves the search.
    const over = !isWide() && !replace;
    const depth = Number(history.state?.depth ?? 0) + (over ? 1 : 0);
    typing.current = false;
    navigate(jobHref(params(), id), { replace: !over, state: { depth } });
  }

  function closeJob() {
    if (closing.current || isWide() || !params().has("job")) return;
    const depth = Number(history.state?.depth ?? 0);
    if (depth) {
      closing.current = true;
      history.go(-depth);
    } else {
      const next = params();
      next.delete("job");
      navigate(href(next), { replace: true });
    }
  }

  useEffect(() => {
    const moved = () => {
      closing.current = false;
      typing.current = false;
    };
    addEventListener("popstate", moved);
    return () => removeEventListener("popstate", moved);
  }, []);

  function commitSearch(q: string) {
    if (q === (params().get("q") ?? "")) {
      if (problem) retry();
      return;
    }
    go((next) => set(next, "q", q), { replace: typing.current, fromInput: true });
    typing.current = true;
  }

  /** A company, skill or city becomes a filter; a title becomes the search. */
  function choose({ kind, text }: Suggestion) {
    const key = { company: "company", skill: "skills_all", city: "city" }[kind];
    go((next) => {
      if (key) {
        next.delete("q");
        toggle(next, key, text, true);
      } else {
        next.set("q", text);
      }
    });
  }

  /** From the open job to a new search: the sheet's history entry becomes that search. */
  function searchFrom(change: Change, replace = true) {
    history.replaceState(null, "", location.href);
    flushSync(() =>
      go((next) => {
        next.delete("job");
        change(next);
      }, { replace }));
    heading.current?.focus();
  }

  function runTracker(wanted: URLSearchParams) {
    ran.current = true;
    setTrackers(null);
    go((next) => {
      for (const key of Array.from(next.keys())) if (key !== "sort") next.delete(key);
      for (const [key, value] of wanted) next.append(key, value);
    });
  }

  /** Every job again: no words, no filters, the usual order. */
  function newSearch() {
    typing.current = false;
    if (location.search) navigate("/jobs/");
    scrollTo({ top: 0 });
    if (list.current) list.current.scrollTop = 0;
    document.getElementById("q")?.focus();
  }

  function turnTo(to: number) {
    flushSync(() =>
      go((next) => set(next, "offset", to > 1 && String((to - 1) * LIMIT)), { keepOffset: true }));
    scrollTo({ top: 0 });
    if (list.current) list.current.scrollTop = 0;
    heading.current?.focus({ preventScroll: true });
  }

  /* ---------- Keys ---------- */

  const links = () => [...(list.current?.querySelectorAll<HTMLAnchorElement>(".job a[data-job]") ?? [])];
  const linkFor = (id: string | null) => links().find((a) => a.dataset.job === id);

  const onKey = useLatest((e: KeyboardEvent) => {
    if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey || trackers) return;
    const target = e.target as Element;
    if (target.closest("input, textarea, [role=combobox], .menu, .sheet.bottom, .drawer")) return;
    const letter = e.key === "j" ? 1 : e.key === "k" ? -1 : 0;
    const arrow = e.key === "ArrowDown" ? 1 : e.key === "ArrowUp" ? -1 : 0;
    const all = links();
    if (!isWide() && openId) {
      // Arrows scroll the description; j and k walk the result list.
      const next = all[all.findIndex((a) => a.dataset.job === openId) + letter]?.dataset.job;
      if (!letter || !next || !linkFor(openId)) return;
      e.preventDefault();
      focusTitle.current = true;
      openJob(next, true);
      return;
    }
    const step = letter || arrow;
    if (!step || !all.length || (arrow && target.closest(".detail"))) return; // there the arrows scroll
    e.preventDefault();
    const at = all.findIndex((a) => a === document.activeElement || (isWide() && a.dataset.job === openId));
    const next = all[at < 0 ? 0 : Math.min(all.length - 1, Math.max(0, at + step))]!;
    next.focus({ preventScroll: true });
    next.closest("li")?.scrollIntoView({ block: "nearest" });
    if (isWide()) openJob(next.dataset.job!);
  });
  useEffect(() => {
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onKey]);

  /* ---------- The page ---------- */

  const total = page?.total ?? 0;
  const totalText = page ? `${count(total)} ${total === 1 ? "job" : "jobs"}` : "Jobs";
  const status = page && settled
    ? totalText + (page.corrected ? `, showing results for ${page.corrected}` : "") : "";
  const none = page !== null && !page.items.length;

  const pane = (
    <JobPane
      shown={shown && (wide || shown.id === openId) ? shown : null}
      p={p}
      focusTitleRef={focusTitle}
      onRetry={retryJob}
      onSay={setSaid}
      onSkill={(skill) => searchFrom((next) => toggle(next, "skills_all", skill, true))}
      onCompany={(company) =>
        searchFrom((next) => {
          clearFilters(next);
          next.delete("q");
          next.set("company", company);
        }, !wide)}
      onOpen={(id) => {
        focusTitle.current = true;
        openJob(id);
      }}
    />
  );

  return (
    <>
      <button type="button" className="skip" onClick={() => heading.current?.focus()}>Skip to results</button>
      <Shell
        action={{ icon: "plus", label: "New search", onClick: () => newSearch() }}
        tools={<Tool icon="bell" onClick={() => setTrackers("open")}>Trackers</Tool>}
        foot={<Tool icon="leave" onClick={signOut}>Sign out</Tool>}
      >
      <main className="jobs">
        <div className="toolbar">
          <SearchBox
            q={p.get("q") ?? ""}
            onSearch={commitSearch}
            onChoose={choose}
            onLeave={() => {
              typing.current = false;
            }}
            onDown={() => links()[0]?.focus()}
          />
          <Filters p={p} facets={facets} go={go} total={totalText} onTrack={() => setTrackers("saving")} />
        </div>
        <div className={`split ${none ? "none" : ""}`}>
          <section ref={list} className="list" aria-labelledby="results-heading" aria-busy={!settled && !problem}>
            <div className="heading">
              <h1 id="results-heading" ref={heading} tabIndex={-1}>{totalText}</h1>
              <Select
                className="sort"
                name="Sort by"
                unset="Most relevant"
                options={SORTS}
                value={p.get("sort") ?? ""}
                onChange={(sort) => go((next) => set(next, "sort", sort))}
              />
            </div>
            {page?.corrected && (
              <p className="stats corrected">
                Showing results for <strong>{page.corrected}</strong>
                {p.get("q") ? ` instead of “${p.get("q")}”.` : "."}
              </p>
            )}
            {problem && (
              <div className="alert" role="alert">
                <span>{problem}</span>
                <button type="button" onClick={retry}>Try again</button>
              </div>
            )}
            {!page && !problem && <Placeholder />}
            {page && page.items.length > 0 && (
              <ul className="results">
                {page.items.map((job) => (
                  <Row key={job.id} job={job} p={p} open={wide && job.id === openId} onOpen={openJob} />
                ))}
              </ul>
            )}
            {none && <Empty total={total} p={p} go={go} />}
            {page && <Pager page={page} onTurn={turnTo} />}
            {stats && (
              <p className="stats total">
                {[
                  `${count(stats.jobs)} jobs at ${count(stats.companies)} companies`,
                  stats.added_today ? `${count(stats.added_today)} new today` : "",
                  ago(stats.synced_at) ? `updated ${ago(stats.synced_at)}` : "",
                ].filter(Boolean).join(", ")}
              </p>
            )}
          </section>
          {wide && !none && <section className="detail" aria-label="Job">{openId && pane}</section>}
        </div>
      </main>
      </Shell>
      <p className="sr" role="status">{status}</p>
      <p className="sr" role="status">{said}</p>
      {!wide && (
        <Sheet
          open={Boolean(openId)}
          onClose={closeJob}
          title={current?.title || "Job"}
          quiet
          onClosed={() => {
            (linkFor(last) ?? heading.current)?.focus();
            return true;
          }}
        >
          {pane}
        </Sheet>
      )}
      <Trackers
        open={trackers !== null}
        saving={trackers === "saving"}
        p={p}
        onRun={runTracker}
        onClose={() => setTrackers(null)}
        onClosed={() => {
          if (!ran.current) return false;
          ran.current = false;
          heading.current?.focus();
          return true;
        }}
      />
    </>
  );
}

/* ---------- The list ---------- */

function Row({ job, p, open, onOpen }: {
  job: Job; p: URLSearchParams; open: boolean; onOpen: (id: string) => void;
}) {
  const pay = salary(job);
  const level = job.fresher ? "Fresher" : experience(job);
  const mode = workMode(job);
  // A click anywhere else on a row opens it too, unless it selected text. The link is for keys.
  const click = (e: MouseEvent) => {
    if ((e.target as Element).closest("a") || String(getSelection())) return;
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    onOpen(job.id);
  };
  return (
    // oxlint-disable-next-line jsx-a11y/click-events-have-key-events, jsx-a11y/no-noninteractive-element-interactions
    <li className={open ? "job open" : "job"} onClick={click}>
      <Initials company={job.company} />
      <div className="job-text">
        <JobLink job={job} p={p} onOpen={onOpen} current={open} />
        <p className="company">{job.company}</p>
        <p className="where">
          <span>{places(job)}</span>
          <span className="when">{posted(job)}</span>
        </p>
        {(pay || level || mode) && (
          <p className="meta">
            {pay && <span className="pay">{pay}</span>}
            {level && <span className="badge">{level}</span>}
            {mode && <span className="badge">{mode}</span>}
          </p>
        )}
      </div>
    </li>
  );
}

/** Rows without words, while the first results are on their way. */
function Placeholder() {
  return (
    <ul className="results waiting-rows" aria-hidden="true">
      {[0, 1, 2, 3, 4, 5].map((n) => (
        <li key={n} className="job">
          <span className="initials" />
          <div><i /><i /><i /></div>
        </li>
      ))}
    </ul>
  );
}

function Empty({ total, p, go }: { total: number; p: URLSearchParams; go: (change: Change) => void }) {
  const filtered = isFiltered(p);
  const q = p.get("q");
  return (
    <div className="empty">
      <h2>{total ? "No jobs on this page" : "No matching jobs"}</h2>
      <p>
        {total ? "The list is shorter than this link expects."
          : filtered ? "Try removing a filter or two."
            : q ? "Check the spelling or try a broader word." : "Nothing has been collected yet."}
      </p>
      {(total > 0 || filtered || q) && (
        <button
          type="button"
          onClick={() =>
            go((next) => {
              if (total) return; // `go` leaves out the page number
              if (filtered) clearFilters(next);
              else next.delete("q");
            })}
        >
          {total ? "Go to the first page" : filtered ? "Clear all filters" : "Show all jobs"}
        </button>
      )}
    </div>
  );
}

function Pager({ page, onTurn }: { page: JobPage; onTurn: (to: number) => void }) {
  const at = Math.floor(page.offset / page.limit) + 1;
  const pages = Math.max(1, Math.ceil(page.total / page.limit));
  if (pages < 2 || !page.items.length) return null;
  return (
    <nav className="pager" aria-label="Pages">
      <button type="button" disabled={at <= 1} onClick={() => onTurn(at - 1)}>
        <Icon name="left" />
        Previous
      </button>
      <span>Page {count(at)} of {count(pages)}</span>
      <button type="button" disabled={at >= pages} onClick={() => onTurn(at + 1)}>
        Next
        <Icon name="right" />
      </button>
    </nav>
  );
}

/* ---------- The open job ---------- */

function JobPane({ shown, p, focusTitleRef, onRetry, onSay, onSkill, onCompany, onOpen }: {
  shown: ReturnType<typeof useJob>["shown"];
  p: URLSearchParams;
  focusTitleRef: RefObject<boolean>;
  onRetry: () => void;
  onSay: (text: string) => void;
  onSkill: (skill: string) => void;
  onCompany: (company: string) => void;
  onOpen: (id: string) => void;
}) {
  const title = useRef<HTMLHeadingElement>(null);
  const id = shown?.id;
  useEffect(() => {
    if (!id || !focusTitleRef.current) return;
    focusTitleRef.current = false;
    title.current?.focus();
  }, [id, focusTitleRef]);
  if (!shown || !("job" in shown)) {
    return (
      <div className="sheet-body note">
        <h2 ref={title} tabIndex={-1}>
          {!shown ? "Loading job…" : shown.gone ? "This job is no longer listed" : "Could not load this job"}
        </h2>
        {shown && <p>{shown.gone ? "It may have been filled or taken down." : shown.why}</p>}
        {shown && !shown.gone && <button type="button" onClick={onRetry}>Try again</button>}
      </div>
    );
  }
  return (
    <>
      {/* A new job starts at its top: the key makes it a new box. */}
      <article key={shown.id} className="sheet-body job-body">
        <JobView job={shown.job} p={p} title={title} onSkill={onSkill} onOpen={onOpen} />
      </article>
      <JobFoot key={`foot ${shown.id}`} job={shown.job} onCompany={onCompany} onSay={onSay} />
    </>
  );
}
