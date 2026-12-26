import { type RefObject, type SubmitEvent, useEffect, useReducer, useRef, useState } from "react";
import { isTimeout } from "../lib/hooks.ts";
import { ApiError, request } from "../lib/session.ts";
import { ago, count, day } from "../lib/text.ts";
import type { NotificationStatus, Tracker, TrackerFields } from "../lib/types.ts";
import { Toggle } from "../ui/Check.tsx";
import { Select } from "../ui/Select.tsx";
import { Sheet } from "../ui/Sheet.tsx";
import { PAY, TRACKER_TYPES } from "./search.ts";
import { StepSlider } from "./StepSlider.tsx";
import { blankForm, describe, formFrom, toFields, toSearch } from "./tracker.ts";

function explain(error: unknown): string {
  if (error instanceof ApiError) return `The server could not do this: ${error.message}.`;
  return isTimeout(error) ? "The server took too long to answer." : "Could not reach the server.";
}

const call = <T,>(path: string, options: { method?: string; body?: TrackerFields } = {}) =>
  request<T>(`jobs/${path}`, { ...options, signal: AbortSignal.timeout(15_000) });

function digests(status: NotificationStatus): string {
  const last = status.last_digest;
  return [
    !status.email_enabled ? "This server sends no email yet; trackers are kept."
      : status.next_digest_at ? `Next email: ${day(status.next_digest_at)}, if there is something new.`
        : "No tracker sends email.",
    last?.status === "sent" ? `Last email ${ago(last.created_at)}, with ${count(last.job_count)} jobs.` : "",
    last?.status === "failed" ? "The last email could not be sent; it is tried again." : "",
  ].filter(Boolean).join(" ");
}

interface Props {
  open: boolean;
  /** Opened to save the search on screen: the focus starts on the button that does. */
  saving: boolean;
  /** The search on screen, which fills the form. */
  p: URLSearchParams;
  onRun: (search: URLSearchParams) => void;
  onClose: () => void;
  onClosed: () => boolean;
}

export function Trackers({ open, saving, p, onRun, onClose, onClosed }: Props) {
  const top = useRef<HTMLParagraphElement>(null);
  const save = useRef<HTMLButtonElement>(null);
  return (
    <Sheet open={open} onClose={onClose} title="Trackers" focus={saving ? save : top} onClosed={onClosed}>
      <Panel p={p} onRun={onRun} top={top} save={save} />
    </Sheet>
  );
}

function Panel({ p, onRun, top, save }: Pick<Props, "p" | "onRun"> & {
  top: RefObject<HTMLParagraphElement | null>;
  save: RefObject<HTMLButtonElement | null>;
}) {
  const [trackers, setTrackers] = useState<Tracker[] | null>(null);
  const [status, setStatus] = useState<NotificationStatus | null>(null);
  const [form, setForm] = useState(() => formFrom(p));
  const [problem, setProblem] = useState("");
  const [message, setMessage] = useState("");
  const [sending, setSending] = useState(false);
  const [version, reload] = useReducer((n: number) => n + 1, 0);
  const words = useRef<HTMLInputElement>(null);

  useEffect(() => {
    let left = false;
    const fail = (error: unknown) => !left && setProblem(explain(error));
    call<Tracker[]>("trackers").then((found) => !left && setTrackers(found), fail);
    call<NotificationStatus>("notifications/status").then((found) => !left && setStatus(found), fail);
    return () => {
      left = true;
    };
  }, [version]);

  /** Runs one change; a failure is shown, and gives false. */
  async function change(path: string, options: { method: string; body?: TrackerFields }): Promise<boolean> {
    setProblem("");
    try {
      await call(path, options);
      return true;
    } catch (error) {
      setProblem(explain(error));
      return false;
    }
  }

  function done(text: string) {
    setMessage(text);
    reload();
    top.current?.focus(); // scrolls to the message and the list
  }

  async function submit(e: SubmitEvent) {
    e.preventDefault();
    const body = toFields(form);
    if (!Object.keys(body).length) {
      setProblem("Fill in at least one field.");
      words.current?.focus();
      return;
    }
    setSending(true);
    const made = await change("trackers", { method: "POST", body });
    setSending(false);
    if (!made) return;
    setForm(blankForm);
    done("Tracker saved.");
  }

  const text = (name: "role_keywords" | "skills" | "company" | "location") => ({
    value: form[name],
    onChange: (e: { target: { value: string } }) => setForm({ ...form, [name]: e.target.value }),
  });

  return (
    <div className="sheet-body trackers">
      <p ref={top} className="lead" tabIndex={-1}>
        A tracker finds new jobs that match all of its fields. They show under the bell, and come by email once a day.
      </p>
      {problem && <p className="alert" role="alert">{problem}</p>}
      <p className="message" role="status">{message}</p>
      {trackers && trackers.length > 0 && (
        <ul className="framed tracker-list">
          {trackers.map((tracker) => (
            <Row
              key={tracker.id}
              tracker={tracker}
              change={change}
              onRun={() => onRun(toSearch(tracker))}
              onMails={reload}
              onDeleted={() => done("Tracker deleted.")}
            />
          ))}
        </ul>
      )}
      {trackers?.length === 0 && <p className="stats">You have no trackers.</p>}
      {status && <p className="stats digests">{digests(status)}</p>}
      <form className="fields" autoComplete="off" onSubmit={submit}>
        <h3>New tracker</h3>
        <div className="field wide">
          <label htmlFor="t-words">Words in the title</label>
          <input ref={words} id="t-words" type="text" placeholder="java developer, backend" aria-describedby="t-hint" {...text("role_keywords")} />
          <p id="t-hint" className="stats">Separate with commas; any one of them will do.</p>
        </div>
        <div className="field wide">
          <label htmlFor="t-skills">Skills</label>
          <input id="t-skills" type="text" placeholder="Java, SQL" aria-describedby="t-skills-hint" {...text("skills")} />
          <p id="t-skills-hint" className="stats">Separate with commas; all of them are needed.</p>
        </div>
        <div className="field">
          <label htmlFor="t-company">Company</label>
          <input id="t-company" type="text" maxLength={200} {...text("company")} />
        </div>
        <div className="field">
          <label htmlFor="t-location">Location</label>
          <input id="t-location" type="text" maxLength={120} {...text("location")} />
        </div>
        <div className="field">
          <label htmlFor="t-type">Job type</label>
          <Select id="t-type" unset="Any" options={TRACKER_TYPES} value={form.job_type} onChange={(job_type) => setForm({ ...form, job_type })} />
        </div>
        <div className="field">
          <span className="label">Minimum pay</span>
          <StepSlider of={PAY} value={form.min_salary} onChange={(min_salary) => setForm({ ...form, min_salary })} />
        </div>
        <div className="wide submit">
          <Toggle checked={form.remote} onChange={(remote) => setForm({ ...form, remote })}>
            <span>Remote only</span>
          </Toggle>
          <button ref={save} type="submit" className="primary" disabled={sending}>Save tracker</button>
        </div>
      </form>
    </div>
  );
}

/** Both at once, so that waking a paused tracker for one does not switch on the other. */
const tell = (email_enabled: boolean, inapp_enabled: boolean): TrackerFields => ({ active: true, email_enabled, inapp_enabled });

function Row({ tracker, change, onRun, onMails, onDeleted }: {
  tracker: Tracker;
  change: (path: string, options: { method: string; body?: TrackerFields }) => Promise<boolean>;
  onRun: () => void;
  onMails: () => void;
  onDeleted: () => void;
}) {
  const [mails, setMails] = useState(tracker.active && tracker.email_enabled);
  const [bell, setBell] = useState(tracker.active && tracker.inapp_enabled);
  const [leaving, setLeaving] = useState(false);
  const name = describe(tracker);
  return (
    <li className="tracker">
      <p>{name}</p>
      <div className="row-actions">
        <Toggle
          checked={mails}
          name={`Email me: ${name}`}
          onChange={async (on) => {
            setMails(on);
            if (await change(`trackers/${tracker.id}`, { method: "PATCH", body: tell(on, bell) })) onMails();
            else setMails(!on);
          }}
        >
          <span>Email me</span>
        </Toggle>
        <Toggle
          checked={bell}
          name={`Notify me here: ${name}`}
          onChange={async (on) => {
            setBell(on);
            if (!await change(`trackers/${tracker.id}`, { method: "PATCH", body: tell(mails, on) })) setBell(!on);
          }}
        >
          <span>Notify me here</span>
        </Toggle>
        <button type="button" aria-label={`Run: ${name}`} onClick={onRun}>Run</button>
        <button
          type="button"
          className="danger"
          aria-label={`Delete: ${name}`}
          disabled={leaving}
          onClick={async () => {
            setLeaving(true);
            if (await change(`trackers/${tracker.id}`, { method: "DELETE" })) onDeleted();
            else setLeaving(false);
          }}
        >
          Delete
        </button>
      </div>
    </li>
  );
}
