// The admin routes take the operator's token, which is kept for this tab only.

const TOKEN = "jobs-admin-token";

/** The server refused the token, or it cannot be one. */
export class Refused extends Error {}

export const adminToken = () => sessionStorage.getItem(TOKEN);
export const keepToken = (token: string) => sessionStorage.setItem(TOKEN, token);
export const forgetToken = () => sessionStorage.removeItem(TOKEN);

export async function admin<T>(path: string, { body, signal }: { body?: unknown; signal?: AbortSignal } = {}): Promise<T> {
  const token = adminToken() ?? "";
  // Header values must be plain ASCII; anything else cannot be a real token.
  if (!/^[\x20-\x7e]+$/.test(token)) throw new Refused();
  const res = await fetch(`/api/jobs/admin/${path}`, {
    method: body === undefined ? "GET" : "POST",
    headers: { "X-Admin-Token": token, ...(body !== undefined && { "Content-Type": "application/json" }) },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal: signal ?? AbortSignal.timeout(30_000),
  });
  if (res.status === 401 || res.status === 403) throw new Refused();
  const data = await res.json().catch(() => null);
  if (!res.ok || !data) {
    throw new Error(data?.error?.message || `The server could not answer (${res.status}).`);
  }
  return data as T;
}
