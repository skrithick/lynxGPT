// The signed-in person: the token, requests that carry it, and the form that gets one.

const TOKEN = "lynx-token";
const $ = (selector) => document.querySelector(selector);

let ended = () => {};
let creating = false; // the form makes an account instead of signing in

export const signedIn = () => Boolean(localStorage.getItem(TOKEN));

const failure = (message, status) => Object.assign(new Error(message), { status });

async function send(path, { method = "GET", body, signal } = {}) {
  const token = localStorage.getItem(TOKEN);
  const res = await fetch(`/api/${path}`, {
    method,
    headers: {
      ...(token && { Authorization: `Bearer ${token}` }),
      ...(body && { "Content-Type": "application/json" }),
    },
    body: body && JSON.stringify(body),
    signal,
  });
  // Compared, because an answer to the last session may arrive after a new one has begun.
  if (res.status === 401 && token && token === localStorage.getItem(TOKEN)) {
    end("Your session has ended. Sign in again.");
  }
  if (!res.ok) {
    const problem = await res.json().catch(() => null);
    throw failure(problem?.error?.message || `HTTP ${res.status}`, res.status);
  }
  return res;
}

/** Calls the API; gives the JSON, or null for an empty answer. A refused token ends the session. */
export async function request(path, options) {
  const res = await send(path, options);
  return res.status === 204 ? null : res.json();
}

/** Calls a route that answers with server-sent events, and yields each as `[name, data]`. */
export async function* events(path, options) {
  const res = await send(path, options);
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let rest = "";
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) return;
      const whole = (rest + value).split("\n\n");
      rest = whole.pop();
      for (const event of whole) {
        const [, name, data] = event.match(/^event: ([^\n]*)\ndata: ([^\n]*)$/) ?? [];
        if (name === "error") throw failure(JSON.parse(data).message, res.status);
        if (name) yield [name, JSON.parse(data)];
      }
    }
  } finally {
    reader.cancel().catch(() => {});
  }
}

function report(text) {
  $("#account-problem").textContent = text;
  $("#account-problem").hidden = !text;
}

function showForm(create, { focus = true } = {}) {
  creating = create;
  $("#account-title").textContent = create ? "Create an account" : "Sign in";
  $("#account-submit").textContent = create ? "Create account" : "Sign in";
  $("#account-switch").textContent = create ? "I have an account" : "Create an account";
  $("#password-hint").hidden = !create;
  const password = $("#password");
  password.autocomplete = create ? "new-password" : "current-password";
  password.minLength = create ? 8 : 0;
  if (focus) $("#email").focus();
}

function show(inside) {
  $("#account").hidden = inside;
  $("#app").hidden = $("#signed-in").hidden = !inside;
}

function end(why) {
  localStorage.removeItem(TOKEN);
  ended();
  show(false);
  showForm(false);
  report(why);
}

async function submit(began) {
  const button = $("#account-submit");
  button.disabled = true;
  report("");
  try {
    const { token } = await request(`auth/${creating ? "register" : "login"}`, {
      method: "POST",
      body: { email: $("#email").value.trim(), password: $("#password").value },
      signal: AbortSignal.timeout(15000),
    });
    localStorage.setItem(TOKEN, token);
    $("#password").value = "";
    show(true);
    began();
  } catch (error) {
    const text = error.status ? error.message : "Could not reach the server";
    report(`${text[0].toUpperCase()}${text.slice(1).replace(/\.$/, "")}.`);
  } finally {
    button.disabled = false;
  }
}

/** Runs `began` once somebody is signed in, now or later, and `onEnd` whenever that ends. */
export function startSession(began, onEnd) {
  ended = onEnd;
  $("#account-form").addEventListener("submit", (e) => {
    e.preventDefault();
    submit(began);
  });
  $("#account-switch").addEventListener("click", () => {
    report("");
    showForm(!creating);
  });
  $("#sign-out").addEventListener("click", () => {
    // The page forgets the token either way; the server is told so that it stops working.
    request("auth/logout", { method: "POST" }).catch(() => {});
    end("");
  });
  show(signedIn());
  if (signedIn()) began();
  else showForm(false);
}
