import { ApiError } from "../lib/session.ts";
import { isTimeout } from "../lib/hooks.ts";

export function explain(error: unknown): string {
  if (error instanceof ApiError) return `${error.message.replace(/\.$/, "")}.`;
  return isTimeout(error) ? "The answer took too long. Try again." : "Could not reach the server.";
}
