// Numbers, dates and links in words. What an API sends is somebody else's text.

const calendar = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", year: "numeric" });

/** "19 Dec 2026", or "" for a missing or broken date. */
export function day(iso: string | null | undefined): string {
  const then = Date.parse(iso ?? "");
  return Number.isNaN(then) ? "" : calendar.format(then);
}

export const count = (n: number | null | undefined) => Number(n || 0).toLocaleString("en-IN");

const relative = new Intl.RelativeTimeFormat("en", { numeric: "auto" });

export function ago(iso: string | null | undefined, now = Date.now()): string {
  const then = Date.parse(iso ?? "");
  if (Number.isNaN(then)) return "";
  const minutes = Math.max(0, (now - then) / 60_000);
  if (minutes < 60) return relative.format(-Math.floor(minutes), "minute");
  if (minutes < 1440) return relative.format(-Math.floor(minutes / 60), "hour");
  const days = Math.floor(minutes / 1440);
  if (days < 14) return relative.format(-days, "day");
  if (days < 60) return relative.format(-Math.floor(days / 7), "week");
  if (days < 365) return relative.format(-Math.floor(days / 30), "month");
  return relative.format(-Math.floor(days / 365), "year");
}

/** The address if it is an ordinary web link, else null: `javascript:` and the like never pass. */
export function webUrl(value: string | null | undefined): string | null {
  try {
    const url = new URL(value ?? "");
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
  } catch {
    return null;
  }
}

/** "nitt.edu/home/library": where a link leads, without the parts that say nothing. */
export const address = (href: string) => href.replace(/^https?:\/\/(www\.)?/, "").replace(/\/$/, "");
