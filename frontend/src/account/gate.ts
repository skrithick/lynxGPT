// Nothing of Lynx opens without a session: a section's address leads here first, and back afterwards.

export const SIGN_IN = "/sign-in/";

/** The sign-in page that leads back to `address`, a path with its query. */
export const signInFor = (address: string) => `${SIGN_IN}?${new URLSearchParams({ next: address })}`;

/** Where the sign-in page's query leads: only ever to a section of Lynx. */
export function nextFrom(search: string): string {
  const next = new URLSearchParams(search).get("next") ?? "";
  return /^\/(jobs|nitt)\/(\?|$)/.test(next) ? next : "/jobs/";
}
