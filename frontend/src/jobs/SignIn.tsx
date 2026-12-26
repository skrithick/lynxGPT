import { type SubmitEvent, useRef, useState } from "react";
import { ApiError, signIn, useEnded } from "../lib/session.ts";
import { Icon } from "../ui/Icon.tsx";

function say(error: unknown): string {
  const text = error instanceof ApiError ? error.message : "Could not reach the server";
  return `${text.charAt(0).toUpperCase()}${text.slice(1).replace(/\.$/, "")}.`;
}

export function SignIn() {
  const ended = useEnded();
  const [creating, setCreating] = useState(false);
  const [problem, setProblem] = useState<string | null>(null); // null: nothing tried yet
  const [sending, setSending] = useState(false);
  const email = useRef<HTMLInputElement>(null);
  const password = useRef<HTMLInputElement>(null);
  const shown = problem ?? ended;

  async function submit(e: SubmitEvent) {
    e.preventDefault();
    setSending(true);
    setProblem("");
    try {
      await signIn(email.current!.value.trim(), password.current!.value, creating);
    } catch (error) {
      setProblem(say(error));
      setSending(false);
    }
  }

  return (
    <main className="welcome">
      <div className="pitch">
        <h1>Jobs in India, straight from company career pages.</h1>
        <p className="lead">One search over the openings companies publish on their own sites. You apply there, not here.</p>
      </div>
      <div className="signin">
        <h2>{creating ? "Create an account" : "Sign in"}</h2>
        {shown && <p className="alert" role="alert">{shown}</p>}
        <form className="login" onSubmit={submit}>
          <label htmlFor="email">Email</label>
          {/* The page is this form, so the focus starts in it. */}
          {/* oxlint-disable-next-line jsx-a11y/no-autofocus */}
          <input ref={email} id="email" type="email" required maxLength={254} autoComplete="email" spellCheck={false} autoFocus />
          <label htmlFor="password">Password</label>
          <input
            ref={password}
            id="password"
            type="password"
            required
            minLength={creating ? 8 : undefined}
            maxLength={256}
            autoComplete={creating ? "new-password" : "current-password"}
            aria-describedby={creating ? "password-hint" : undefined}
          />
          {creating && <p id="password-hint" className="stats">At least 8 characters.</p>}
          <button type="submit" className="primary" disabled={sending}>{creating ? "Create account" : "Sign in"}</button>
          <button
            type="button"
            className="link"
            onClick={() => {
              setProblem("");
              setCreating(!creating);
              email.current?.focus();
            }}
          >
            {creating ? "I have an account" : "Create an account"}
          </button>
        </form>
      </div>
      <ul className="points">
        <li><Icon name="search" />Search by title, company, skill or city</li>
        <li><Icon name="filter" />Narrow it down by experience, pay and date</li>
        <li><Icon name="bell" />Save a search as a tracker to hear about new jobs</li>
      </ul>
    </main>
  );
}
