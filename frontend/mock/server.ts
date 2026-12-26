// A stand-in for the backend, for `npm run mock`. It is part of the dev server only: no page imports
// it, so nothing of it is in a build. What it keeps is gone when it stops.
//
// To see the less happy states:
//   password "wrong"               signing in is refused; so is an email that is not @nitt.edu
//   search for "error" / "slow"    the list fails / takes 3 seconds
//   a question with "fail"         the answer breaks off; "refuse": 429; "nothing": no sources
//   admin token "wrong"            the token is refused; any other is accepted

import type { IncomingMessage, ServerResponse } from "node:http";
import { setTimeout as sleep } from "node:timers/promises";
import type { Connect, Plugin } from "vite";
import type { Facets, JobDetail, Notification, Tracker, TrackerFields, User } from "../src/lib/types.ts";
import { card, failedSites, JOBS } from "./jobs.ts";
import { answerTo, NOTICES, noticeText } from "./nitt.ts";

type Reply = [status: number, body?: unknown];

const refuse = (status: number, code: string, message: string): Reply => [status, { error: { code, message } }];

const sessions = new Map<string, string>(); // the token, and whose it is
const sites = failedSites();
const person = (email: string): User => ({ id: 1, email, profile: {}, is_admin: false });
let trackers: Tracker[] = [];
let ids = 0;

function track(fields: TrackerFields): Tracker {
  const made: Tracker = {
    id: ++ids, company: null, role_keywords: [], location: null, job_type: null, experience_level: null,
    skills: [], min_salary: null, remote: null, active: true, email_enabled: true, inapp_enabled: true,
    created_at: new Date().toISOString(), ...fields,
  };
  trackers.push(made);
  return made;
}
track({ role_keywords: ["software engineer", "backend"], location: "Bengaluru", min_salary: 1_000_000 });
track({ role_keywords: ["graduate engineer trainee"], job_type: "full_time", active: false });

/* ---------- Jobs ---------- */

/** What a job has for each list filter. */
const has = (job: JobDetail): Record<string, string[]> => ({
  city: job.cities, company: [job.company], category: [job.category ?? ""], skills_all: job.skills,
  job_type: [job.job_type ?? ""], work_mode: [job.work_mode ?? ""], level: [job.experience_level ?? ""],
  industry: [job.industry ?? ""], degree: [job.degree ?? ""], branch: job.branches,
  grad_year: job.grad_years.map(String), shift: [job.shift ?? ""], benefits: job.benefits,
  salary_shown: [String(job.salary_min !== null)], relocation: [String(job.relocation ?? "")],
  travel: [String(job.travel ?? "")], walk_in: [String(job.walk_in ?? "")], women: [String(job.women ?? "")],
});
const NEEDS_ALL = ["skills_all", "benefits"];

function matches(job: JobDetail, p: URLSearchParams): boolean {
  const q = (p.get("q") ?? "").toLowerCase().replace("enginer", "engineer").replace(/error|slow/, "");
  const words = [job.title, job.company, ...job.cities, ...job.skills].join(" ").toLowerCase();
  if (!q.split(/\s+/).every((w) => words.includes(w))) return false;
  const lists = Object.entries(has(job)).every(([key, own]) => {
    const asked = p.getAll(key).flatMap((v) => (key === "skills_all" ? v.split(",") : [v]));
    if (!asked.length) return true;
    return NEEDS_ALL.includes(key) ? asked.every((v) => own.includes(v)) : asked.some((v) => own.includes(v));
  });
  const within = (key: string, days: number) => !p.has(key) || days <= Number(p.get(key));
  return lists
    && (p.get("fresher") !== "true" || job.fresher)
    && (!p.has("exp") || (job.experience_min ?? 0) <= Number(p.get("exp")))
    && (!p.has("min_salary") || (job.salary_max ?? 0) >= Number(p.get("min_salary")))
    && (!p.has("cgpa") || (job.cgpa_min ?? 0) <= Number(p.get("cgpa")))
    && within("posted_days", (Date.now() - Date.parse(job.first_seen_at)) / 86_400_000)
    && within("closing_days", job.closes_on ? (Date.parse(job.closes_on) - Date.now()) / 86_400_000 : Infinity);
}

function countFacets(jobs: JobDetail[]): Facets {
  const facets: Record<string, Map<string, number>> = {};
  for (const job of jobs) {
    for (const [key, own] of Object.entries(has(job))) {
      const counts = (facets[key] ??= new Map());
      for (const value of own.filter(Boolean)) counts.set(value, (counts.get(value) ?? 0) + 1);
    }
  }
  delete facets.skills_all;
  return Object.fromEntries(
    Object.entries(facets).map(([key, counts]) => [key, [...counts].sort((a, b) => b[1] - a[1])]));
}

async function search(p: URLSearchParams): Promise<Reply> {
  const q = p.get("q") ?? "";
  if (q.includes("error")) return refuse(503, "unavailable", "the search index is still being built");
  if (q.includes("slow")) await sleep(3000);
  const limit = Number(p.get("limit") ?? 20);
  const offset = Number(p.get("offset") ?? 0);
  const found = JOBS.filter((job) => matches(job, p));
  if (p.get("sort") === "salary") found.sort((a, b) => (b.salary_max ?? 0) - (a.salary_max ?? 0));
  return [200, {
    items: found.slice(offset, offset + limit).map(card), total: found.length, limit, offset, took_ms: 2.1,
    corrected: q.includes("enginer") ? q.replace("enginer", "engineer") : null,
    facets: offset ? null : countFacets(found),
  }];
}

function suggest(q: string): Reply {
  const all = [
    ...JOBS.map((job) => ["title", job.title]), ...JOBS.map((job) => ["company", job.company]),
    ...JOBS.flatMap((job) => job.skills.map((skill) => ["skill", skill])),
    ...JOBS.flatMap((job) => job.cities.map((city) => ["city", city])),
  ].filter(([, text]) => q && text!.toLowerCase().includes(q.toLowerCase()));
  const once = new Map(all.map(([kind, text]) => [`${kind} ${text}`, { kind, text }]));
  return [200, { suggestions: [...once.values()].slice(0, 8) }];
}

function oneJob(id: string): Reply {
  const job = JOBS.find((j) => j.id === id);
  if (!job) return refuse(404, "not_found", "job not found");
  const similar = JOBS.filter((j) => j.category === job.category && j.id !== id).slice(0, 4).map(card);
  return [200, { ...job, similar }];
}

function trackerRoutes(method: string, id: string | undefined, body: TrackerFields): Reply {
  if (!id) return method === "POST" ? [201, track(body)] : [200, trackers];
  const found = trackers.find((t) => String(t.id) === id);
  if (!found) return refuse(404, "not_found", "tracker not found");
  if (method === "DELETE") {
    trackers = trackers.filter((t) => t !== found);
    return [204];
  }
  return [200, Object.assign(found, body)];
}

function admin(method: string, path: string, p: URLSearchParams, body: { slugs?: string[]; all?: boolean }): Reply {
  if (method === "GET") {
    const items = sites[p.get("state") ?? "waiting"] ?? [];
    const counts = Object.fromEntries(Object.entries(sites).map(([state, list]) => [state, list.length]));
    return [200, { items, total: items.length, counts }];
  }
  let moved = 0;
  for (const state of ["waiting", "failed"]) {
    const going = sites[state]!.filter((s) => (body.all ? state === "waiting" : body.slugs?.includes(s.slug)));
    sites[state] = sites[state]!.filter((s) => !going.includes(s));
    if (path.endsWith("claude")) sites.approved!.push(...going);
    moved += going.length;
  }
  return [200, path.endsWith("claude") ? { approved: moved } : { dismissed: moved }];
}

/* ---------- Notifications ---------- */

let told: Notification[] = [
  ...NOTICES.slice(0, 6).map((n, i) => ({ source: "nitt", id: String(n.id), title: n.title, detail: "Issued this week", at: `${n.first_seen_at}Z`, read: i > 3 })),
  ...JOBS.slice(0, 8).map((job, i) => ({
    source: "jobs", id: job.id, title: job.title, at: new Date(Date.now() - (i * 9 + 1) * 3_600_000).toISOString(), read: i > 4,
    detail: [job.company, job.location, job.salary_text].filter(Boolean).join(", "),
  })),
].sort((a, b) => b.at.localeCompare(a.at));

function notifications(path: string, body: Record<string, unknown>): Reply {
  if (path === "/notifications") return [200, { items: told, unread: told.filter((n) => !n.read).length, missing: [] }];
  const upTo = (body.up_to ?? {}) as Record<string, string>;
  told = told.map((n) => ({
    ...n, read: n.read || (n.source === body.source && n.id === body.id) || n.at <= (upTo[n.source] ?? ""),
  }));
  return [204];
}

/* ---------- Answers, piece by piece ---------- */

async function stream(question: string, res: ServerResponse): Promise<Reply | null> {
  if (/refuse/i.test(question)) return refuse(429, "rate_limited", "Too many requests. Try again in 40 seconds.");
  await sleep(900);
  const send = (name: string, data: unknown) => res.write(`event: ${name}\ndata: ${JSON.stringify(data)}\n\n`);
  res.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-store" });
  const reply = answerTo(question);
  const pieces = reply.answer.match(/[\s\S]{1,12}/g) ?? [];
  for (const [i, text] of pieces.entries()) {
    if (res.destroyed) return null;
    if (/fail/i.test(question) && i === 8) {
      send("error", { code: "llm_error", message: "The model could not finish the answer" });
      res.end();
      return null;
    }
    send("text", { text });
    await sleep(40);
  }
  send("answer", reply);
  res.end();
  return null;
}

/* ---------- The server ---------- */

async function read(req: IncomingMessage): Promise<Record<string, unknown>> {
  let text = "";
  for await (const piece of req) text += piece;
  return text ? JSON.parse(text) : {};
}

async function route(req: IncomingMessage, res: ServerResponse): Promise<Reply | null> {
  const url = new URL(req.url ?? "", "http://mock");
  const method = req.method ?? "GET";
  const path = url.pathname;
  const p = url.searchParams;
  const body = await read(req);
  const token = (req.headers.authorization ?? "").replace("Bearer ", "");

  if (path === "/nitt/query/stream") return stream(String(body.question), res);
  if (path === "/nitt/query/summary") return [200, { summary: "The student asked about several things." }];
  if (path === "/nitt/notices") return [200, NOTICES];
  const notice = NOTICES.find((n) => path === `/nitt/notices/${n.id}`);
  if (notice) {
    const version = { id: 1, notice_id: notice.id, version_no: 1, content_hash: "", raw_snapshot_key: "", text: noticeText(notice.title), created_at: notice.first_seen_at };
    return [200, { notice, versions: [version] }];
  }
  if (path === "/auth/login" || path === "/auth/register") {
    const email = String(body.email).trim().toLowerCase();
    if (!email.endsWith("@nitt.edu")) return refuse(422, "validation_failed", "use your @nitt.edu email");
    if (body.password === "wrong") return refuse(401, "unauthorized", "invalid email or password");
    const made = `mock-session-${++ids}`;
    sessions.set(made, email);
    return [path.endsWith("login") ? 200 : 201, { token: made, user: person(email) }];
  }
  if (path.startsWith("/jobs/admin/")) {
    if (req.headers["x-admin-token"] === "wrong") return refuse(401, "unauthorized", "admin token required");
    return admin(method, path, p, body);
  }
  if (!sessions.has(token)) return refuse(401, "unauthorized", "invalid or expired session");
  if (path === "/auth/me") return [200, person(sessions.get(token)!)];
  if (path === "/auth/logout") {
    sessions.delete(token);
    return [204];
  }
  if (path.startsWith("/notifications")) return notifications(path, body);
  if (path === "/jobs") return search(p);
  if (path === "/jobs/suggest") return suggest(p.get("q") ?? "");
  if (path === "/jobs/stats") return [200, { jobs: JOBS.length, companies: 9, added_today: 2, synced_at: new Date(Date.now() - 1_500_000).toISOString() }];
  if (path === "/jobs/notifications/status") {
    return [200, { enrolled: true, watermark: null, next_digest_at: new Date(Date.now() + 40_000_000).toISOString(), last_digest: { status: "sent", job_count: 14, created_at: new Date(Date.now() - 46_000_000).toISOString() }, email_enabled: true }];
  }
  if (path.startsWith("/jobs/trackers")) return trackerRoutes(method, path.split("/")[3], body);
  return path.startsWith("/jobs/") ? oneJob(decodeURIComponent(path.slice(6))) : refuse(404, "not_found", "Not Found");
}

const handle: Connect.NextHandleFunction = (req, res) => {
  route(req, res).then(
    async (reply) => {
      if (!reply) return;
      await sleep(120); // about as long as the real one takes
      const [status, body] = reply;
      res.writeHead(status, { "Content-Type": "application/json" }).end(body === undefined ? undefined : JSON.stringify(body));
    },
    (error: unknown) => {
      console.error(error);
      res.writeHead(500).end();
    },
  );
};

export function mockApi(): Plugin {
  return {
    name: "lynx-mock-api",
    configureServer: (server) => void server.middlewares.use("/api", handle),
    configurePreviewServer: (server) => void server.middlewares.use("/api", handle),
  };
}
